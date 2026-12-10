import logging
from hashlib import sha256
from pathlib import PurePosixPath
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .models import ImprovementSuggestion, ImprovementSuggestionReply, SuggestionAttachment


FILTERS = (('all', '全部'), ('pending', '未处理'), ('handled', '已处理'))
PAGE_SIZE = 20
DELETE_SALT = 'factory.suggestions.delete'
ATTACHMENT_LIMIT = 5
ATTACHMENT_MB = 20
ATTACHMENT_TYPES = (
    'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'heic', 'heif', 'tif', 'tiff',
    'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'csv', 'odt', 'ods',
    'zip', 'rar', '7z', 'dwg', 'dxf', 'step', 'stp',
)
logger = logging.getLogger(__name__)


class SuggestionFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class SuggestionFilesField(forms.FileField):
    def clean(self, data, initial=None):
        if not data:
            return []
        if len(data) > ATTACHMENT_LIMIT:
            raise forms.ValidationError(f'每条留言最多上传 {ATTACHMENT_LIMIT} 个附件。')
        files = []
        for upload in data:
            upload = super().clean(upload, initial)
            extension = PurePosixPath(upload.name).suffix[1:].lower()
            if extension not in ATTACHMENT_TYPES:
                raise forms.ValidationError(f'「{upload.name}」的文件格式不支持。')
            if upload.size > ATTACHMENT_MB * 1024 * 1024:
                raise forms.ValidationError(f'「{upload.name}」超过 {ATTACHMENT_MB} MB。')
            files.append(upload)
        return files


class SuggestionContentField(forms.CharField):
    def to_python(self, value):
        if isinstance(value, str):
            value = value.replace('\r\n', '\n').replace('\r', '\n')
        return super().to_python(value)

    def widget_attrs(self, widget):
        attrs = super().widget_attrs(widget)
        # Browsers count UTF-16 units, so enforce the character limit on the server.
        attrs.pop('maxlength', None)
        return attrs


class SuggestionForm(forms.ModelForm):
    attachments = SuggestionFilesField(
        required=False, max_length=255,
        widget=SuggestionFileInput(attrs={
            'accept': ','.join(f'.{extension}' for extension in ATTACHMENT_TYPES),
            'aria-describedby': 'suggestion-attachment-limit',
        }),
        error_messages={'empty': '不能上传空文件。', 'max_length': '附件文件名过长。'},
    )

    class Meta:
        model = ImprovementSuggestion
        fields = ('content',)
        field_classes = {'content': SuggestionContentField}
        widgets = {'content': forms.Textarea(attrs={'rows': 4, 'aria-describedby': 'suggestion-limit'})}
        error_messages = {'content': {'required': '请填写问题留言。', 'max_length': '问题留言最多 50000 字。'}}


class ResolutionForm(forms.Form):
    action = forms.ChoiceField(choices=(('handle', '标记已处理'), ('reopen', '重新打开')))
    resolution = forms.CharField(max_length=1000, required=False,
                                 error_messages={'max_length': '处理说明最多 1000 字。'})


class SuggestionReplyForm(forms.Form):
    content = SuggestionContentField(
        max_length=50000, strip=True,
        error_messages={'required': '请填写回复内容。', 'max_length': '回复内容最多 50000 字。'},
        widget=forms.Textarea(attrs={'rows': 3}),
    )


def selection(request):
    value = request.GET.get('status')
    return value if value in dict(FILTERS) else 'all'


def list_url(request, status):
    query = urlencode({'status': status, 'page': request.GET.get('page', '1')})
    return f'{reverse("suggestions")}?{query}'


def listing(request, form=None, **context):
    status = selection(request)
    pages = Paginator(suggestions_for(request.user, status).prefetch_related('attachments', 'replies'), PAGE_SIZE)
    return render(request, 'accounts/suggestions.html', {
        'form': form if form is not None else SuggestionForm(),
        'page': pages.get_page(request.GET.get('page')),
        'filters': FILTERS, 'status': status, 'attachment_limit': ATTACHMENT_LIMIT,
        'attachment_mb': ATTACHMENT_MB, **context,
    })


def suggestions_for(user, status):
    rows = ImprovementSuggestion.objects.all()
    if not user.is_admin_role:
        rows = rows.filter(author=user)
    if status != 'all':
        rows = rows.filter(handled_at__isnull=status == 'pending')
    return rows


@login_required
@require_http_methods(['GET', 'POST'])
def suggestions(request):
    if request.method == 'POST':
        form = SuggestionForm(request.POST, request.FILES)
        if form.is_valid():
            suggestion = form.save(commit=False)
            suggestion.author = request.user
            suggestion.author_name = request.user.get_username()
            saved_files = []
            try:
                with transaction.atomic():
                    suggestion.save()
                    for upload in form.cleaned_data['attachments']:
                        attachment = SuggestionAttachment(
                            suggestion=suggestion, original_name=upload.name, size=upload.size,
                        )
                        attachment.file.save(upload.name, upload, save=False)
                        saved_files.append((attachment.file.storage, attachment.file.name))
                        attachment.save()
            except (OSError, DatabaseError):
                logger.exception('Could not save improvement suggestion')
                for storage, name in saved_files:
                    try:
                        storage.delete(name)
                    except OSError:
                        logger.exception('Could not clean up improvement suggestion attachment')
                form.add_error(None, '留言未保存，请重新选择附件后重试。')
                return listing(request, form)
            messages.success(request, '留言已提交。')
            return redirect('suggestions')
        return listing(request, form)
    return listing(request)


@login_required
@require_POST
def suggestion_reply(request, pk):
    form = SuggestionReplyForm(request.POST)
    with transaction.atomic():
        rows = suggestions_for(request.user, 'all').select_for_update()
        suggestion = get_object_or_404(rows, pk=pk)
        if form.is_valid():
            ImprovementSuggestionReply.objects.create(
                suggestion=suggestion,
                author=request.user,
                author_name=request.user.get_username(),
                content=form.cleaned_data['content'],
            )
    if not form.errors:
        messages.success(request, '回复已提交。')
        return redirect(f'{list_url(request, selection(request))}#suggestion-{pk}')
    return listing(request, reply_form=form, reply_failed_pk=pk, failed_row=suggestion)


@never_cache
@login_required
@require_safe
def suggestion_attachment_download(request, pk):
    rows = SuggestionAttachment.objects.all()
    if not request.user.is_admin_role:
        rows = rows.filter(suggestion__author=request.user)
    attachment = get_object_or_404(rows, pk=pk)
    try:
        file_handle = attachment.file.open('rb')
    except (OSError, ValueError):
        raise Http404('附件不存在或已丢失')
    response = FileResponse(file_handle, as_attachment=True, filename=attachment.original_name,
                            content_type='application/octet-stream')
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required
@require_POST
def suggestion_resolve(request, pk):
    if not request.user.is_admin_role:
        raise PermissionDenied
    form = ResolutionForm(request.POST)
    with transaction.atomic():
        suggestion = get_object_or_404(ImprovementSuggestion.objects.select_for_update(), pk=pk)
        if form.is_valid():
            handled = form.cleaned_data['action'] == 'handle'
            if handled != bool(suggestion.handled_at):
                suggestion.handled_at = timezone.now() if handled else None
                suggestion.handler_name = request.user.get_username() if handled else ''
                suggestion.resolution = form.cleaned_data['resolution'] if handled else ''
                suggestion.save(update_fields=['handled_at', 'handler_name', 'resolution'])
                messages.success(request, '已标记为已处理。' if handled else '已重新打开，状态为未处理。')
    if form.errors:
        return listing(request, failed_pk=pk, resolution_form=form, failed_row=suggestion)
    return redirect(list_url(request, selection(request)))


def deletion_targets(user, status, ids):
    rows = suggestions_for(user, status).order_by('pk')
    return rows if ids is None else rows.filter(pk__in=ids)


def target_digest(ids):
    return sha256(','.join(map(str, ids)).encode('ascii')).hexdigest()


@login_required
@require_POST
def suggestion_delete(request):
    if not request.user.is_admin_role:
        raise PermissionDenied

    status = selection(request)
    if 'confirmation_token' in request.POST:
        try:
            intent = signing.loads(request.POST['confirmation_token'], salt=DELETE_SALT, max_age=600)
        except signing.BadSignature:
            messages.warning(request, '删除确认已失效，请重新选择。')
            return redirect(list_url(request, status))
        if intent['actor'] != request.user.pk:
            raise PermissionDenied
        status = intent['status']
        with transaction.atomic():
            rows = deletion_targets(request.user, status, intent['ids']).select_for_update()
            matched_ids = list(rows.values_list('pk', flat=True))
            if not matched_ids or target_digest(matched_ids) != intent['digest']:
                messages.warning(request, '待删除的留言已变化，没有删除任何记录，请重新选择。')
            else:
                # Delete only the locked snapshot, even if new rows now match the filter.
                for start in range(0, len(matched_ids), 500):
                    ImprovementSuggestion.objects.filter(pk__in=matched_ids[start:start + 500]).delete()
                messages.success(request, f'已删除 {len(matched_ids)} 条留言。')
        return redirect(list_url(request, status))

    ids = None
    is_single = 'single' in request.POST
    if is_single:
        raw_ids = request.POST.getlist('single')
        scope = '单条留言'
        limit = 1
    elif request.POST.get('scope') == 'selected':
        raw_ids = request.POST.getlist('ids')
        scope = '本页勾选的留言'
        limit = PAGE_SIZE
    elif request.POST.get('scope') == 'filtered':
        scope = f'当前筛选「{dict(FILTERS)[status]}」的全部留言（含其他页）'
        raw_ids = None
    else:
        messages.warning(request, '请选择删除范围。')
        return redirect(list_url(request, status))

    back_url = list_url(request, status)
    if raw_ids is not None:
        if not raw_ids or len(raw_ids) > limit:
            messages.warning(request, '请选择本页要删除的留言。')
            return redirect(back_url)
        pk_field = forms.IntegerField(min_value=1, max_value=2**63 - 1)
        try:
            ids = sorted({pk_field.clean(value) for value in raw_ids})
        except forms.ValidationError:
            messages.warning(request, '留言选择无效，请重新选择。')
            return redirect(back_url)
        if not is_single:
            page = Paginator(suggestions_for(request.user, status).values_list('pk', flat=True), PAGE_SIZE)
            page_ids = page.get_page(request.GET.get('page')).object_list
            if not set(ids).issubset(page_ids):
                messages.warning(request, '本页留言已变化，请重新选择。')
                return redirect(back_url)

    rows = deletion_targets(request.user, status, ids)
    matched_ids = list(rows.values_list('pk', flat=True))
    if not matched_ids or (ids is not None and matched_ids != ids):
        messages.warning(request, '所选范围中没有可删除的留言，或留言状态已变化。')
        return redirect(back_url)
    confirmation_token = signing.dumps({
        'actor': request.user.pk, 'status': status, 'ids': ids, 'digest': target_digest(matched_ids),
    }, salt=DELETE_SALT)
    return render(request, 'accounts/suggestion_delete_confirm.html', {
        'scope': scope, 'count': len(matched_ids), 'confirmation_token': confirmation_token,
        'back_url': back_url, 'status': status, 'page_number': request.GET.get('page', '1'),
        'entry': rows.first() if ids is not None and len(ids) == 1 else None,
    })
