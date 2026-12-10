from django.conf import settings
from base64 import b64encode
from logging import getLogger

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import CharField, F, Q, Value
from django.db.models.functions import Coalesce, NullIf, Trim
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from accounts.departments import can_print_engineering_labels
from . import engineering_labels as layout
from . import engineering_label_word as word
from .models import Customer, EngineeringLabel, EngineeringLabelPrint, Item, ItemKind, Supplier
from .table_services import audit
from .views import _today


PICK_FIELDS = {'customer': '客户', 'supplier': '供应商', 'product_name': '产品名称',
               'part_number': '料号', 'specification': '产品规格', 'conductivity': '导热系数', 'unit': '数量单位'}
logger = getLogger(__name__)


class LabelForm(forms.ModelForm):
    class Meta:
        model = EngineeringLabel
        fields = (*(key for key, _ in layout.ROWS[:-1]), 'unit', 'production_date')
        widgets = {
            'production_date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
        }


class PrintCorrectionForm(LabelForm):
    correction_reason = forms.CharField(label='更正原因', max_length=200,
                                         widget=forms.Textarea(attrs={'rows': 2}))

    class Meta(LabelForm.Meta):
        fields = (*LabelForm.Meta.fields, 'correction_reason')


def guard(request):
    if not can_print_engineering_labels(request.user):
        raise PermissionDenied('没有使用工程标签打印的权限。')


def admin_guard(request):
    guard(request)
    if not request.user.is_active or not request.user.can_delete():
        raise PermissionDenied('只有管理员可以删除标签或维护打印记录。')


def history_url():
    return reverse('engineering_label_list') + '?tab=history'


@login_required
@never_cache
@require_safe
def listing(request):
    guard(request)
    history = request.GET.get('tab') == 'history'
    q = request.GET.get('q', '').strip()[:80]
    if history:
        rows = EngineeringLabelPrint.objects.defer('image')
        if q:
            query = Q(operator_name__icontains=q)
            for source in ('snapshot', 'correction'):
                for field in ('customer', 'product_name', 'part_number', 'specification', 'supplier', 'conductivity'):
                    query |= Q(**{f'{source}__{field}__icontains': q})
            rows = rows.filter(query)
    else:
        rows = EngineeringLabel.objects.select_related('updated_by')
        if q:
            rows = rows.filter(Q(customer__icontains=q) | Q(product_name__icontains=q) | Q(part_number__icontains=q))
    return render(request, 'inventory/engineering_labels/list.html', {
        'history': history, 'q': q, 'page': Paginator(rows, 30).get_page(request.GET.get('page')),
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST', 'HEAD'])
@transaction.atomic
def editor(request, pk=None):
    guard(request)
    submitted = request.method == 'POST'
    labels = EngineeringLabel.objects.select_for_update() if submitted else EngineeringLabel.objects.all()
    instance = get_object_or_404(labels, pk=pk) if pk else None
    form = LabelForm(request.POST if submitted else None, instance=instance,
                     initial=None if instance else {'supplier': settings.COMPANY_NAME, 'production_date': _today()})
    preview = None
    if submitted and form.is_valid():
        action = request.POST.get('action')
        label = form.save(commit=False)
        try:
            preview = layout.render_png(layout.snapshot(label))
        except ValidationError as exc:
            for field, errors in exc.message_dict.items():
                form.add_error(field, errors)
        except layout.LabelFontUnavailable:
            form.add_error(None, '打印字体不可用，标签未保存。请联系管理员。')
        if preview and action == 'save':
            label.updated_by = request.user
            label.save()
            audit(request.user, '工程标签', '修改' if pk else '新增', [label.pk])
            messages.success(request, '标签已保存。')
            return redirect('engineering_label_edit', pk=label.pk)
    elif instance and not submitted:
        try:
            preview = layout.render_png(layout.snapshot(instance))
        except (ValidationError, layout.LabelFontUnavailable):
            form.add_error(None, '当前标签无法预览，请核对内容或联系管理员。')
    return render(request, 'inventory/engineering_labels/editor.html', {
        'label': instance, 'form': form, 'preview': b64encode(preview).decode('ascii') if preview else '',
        'pick_fields': PICK_FIELDS,
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST', 'HEAD'])
@transaction.atomic
def delete_label(request, pk):
    admin_guard(request)
    deleting = request.method == 'POST'
    labels = EngineeringLabel.objects.select_for_update() if deleting else EngineeringLabel.objects.all()
    label = labels.filter(pk=pk).first()
    if label is None:
        messages.info(request, '该标签已删除或不存在。')
        return redirect('engineering_label_list')
    records = label.prints.count()
    if deleting:
        audit(request.user, '工程标签', '删除标签', [pk], part_number=label.part_number, kept_prints=records)
        label.delete()
        messages.success(request, '标签已删除，已有打印记录保留。' if records else '标签已删除。')
        return redirect('engineering_label_list')
    return render(request, 'inventory/engineering_labels/delete.html', {
        'title': '删除标签', 'description': str(label), 'records': records,
        'cancel_url': reverse('engineering_label_edit', args=[pk]),
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST', 'HEAD'])
@transaction.atomic
def delete_print(request, pk):
    admin_guard(request)
    deleting = request.method == 'POST'
    prints = EngineeringLabelPrint.objects.defer('image')
    job = (prints.select_for_update() if deleting else prints).filter(pk=pk).first()
    if job is None:
        messages.info(request, '该打印记录已删除或不存在。')
        return redirect(history_url())
    if deleting:
        audit(request.user, '工程标签', '删除打印记录', [pk], label_id=job.label_id,
              part_number=job.snapshot.get('part_number'))
        job.delete()
        messages.success(request, '打印记录已删除。')
        return redirect(history_url())
    content = job.snapshot
    return render(request, 'inventory/engineering_labels/delete.html', {
        'title': '删除打印记录', 'job': job,
        'description': f'{content.get("part_number", "")} {content.get("product_name", "")}',
        'cancel_url': reverse('engineering_label_print_detail', args=[pk]),
    })


@login_required
@never_cache
@require_http_methods(['GET', 'POST', 'HEAD'])
@transaction.atomic
def correct_print(request, pk):
    admin_guard(request)
    submitted = request.method == 'POST'
    prints = EngineeringLabelPrint.objects.defer('image')
    job = get_object_or_404(prints.select_for_update() if submitted else prints, pk=pk)
    current = job.correction or job.snapshot
    quantity, _, unit = current['quantity'].partition(' ')
    initial = {**current, 'quantity': quantity, 'unit': unit,
               'production_date': current['production_date'].replace('.', '-'), 'correction_reason': job.correction_reason}
    form = PrintCorrectionForm(request.POST if submitted else None, initial=initial)
    if submitted and form.is_valid():
        corrected = layout.snapshot(form.save(commit=False))
        reason = form.cleaned_data['correction_reason']
        if not job.correction and corrected == current:
            messages.info(request, '打印内容没有变更。')
        elif corrected != current or reason != job.correction_reason:
            job.correction = corrected
            job.correction_reason = reason
            job.corrected_at = timezone.now()
            job.corrected_by = request.user
            job.save(update_fields=['correction', 'correction_reason', 'corrected_at', 'corrected_by'])
            audit(request.user, '工程标签', '更正打印记录', [pk], reason=reason)
            messages.success(request, '更正已保存，原打印图片和内容保留。')
        return redirect('engineering_label_print_detail', pk=pk)
    return render(request, 'inventory/engineering_labels/editor.html', {
        'job': job, 'form': form, 'pick_fields': PICK_FIELDS,
    })


@login_required
@never_cache
@require_safe
def choices(request):
    guard(request)
    field = request.GET.get('field', '')
    kind = request.GET.get('kind', ItemKind.FINISHED)
    if (field not in PICK_FIELDS and field != 'record') or kind not in ItemKind.values:
        return JsonResponse({'error': '无效的查询条件。'}, status=400)
    q = request.GET.get('q', '').strip()[:200]
    limit = 30
    if field in ('customer', 'supplier'):
        model = Customer if field == 'customer' else Supplier
        query = Q(name__icontains=q) | Q(code__icontains=q) | Q(short_name__icontains=q)
        rows = list(model.objects.filter(query, is_active=True).order_by('name', 'pk')
                    .values('name', 'code', 'short_name')[:limit + 1])
        options = [{'value': row['name'], 'description': ' · '.join(filter(None, (row['code'], row['short_name'])))}
                   for row in rows]
    else:
        items = Item.objects.filter(kind=kind, is_active=True).annotate(label_spec=Coalesce(
            NullIf(Trim('size_spec'), Value('')), Trim('model_no'), output_field=CharField()))
        columns = {'product_name': 'name', 'part_number': 'code', 'specification': 'label_spec',
                   'conductivity': 'thermal_conductivity', 'unit': 'unit'}
        if field == 'record':
            rows = items.filter(Q(code__icontains=q) | Q(name__icontains=q) | Q(model_no__icontains=q) |
                                Q(label_spec__icontains=q) | Q(thermal_conductivity__icontains=q))
            options = [{'value': row['name'], 'description': ' · '.join(filter(None, (
                row['code'], row['model_no'], row['size_spec'], row['thermal_conductivity']))),
                'fill': {target: row[source] for target, source in columns.items()}}
                for row in rows.order_by('name', 'code').values(*columns.values(), 'model_no', 'size_spec')[:limit + 1]]
        else:
            rows = items.annotate(option=Trim(F(columns[field]))).exclude(option='').filter(option__icontains=q)
            options = [{'value': value} for value in rows.order_by('option').values_list('option', flat=True)
                       .distinct()[:limit + 1]]
    return JsonResponse({'options': options[:limit], 'more': len(options) > limit})


@login_required
@require_POST
@transaction.atomic
def issue_print(request, pk):
    guard(request)
    label = get_object_or_404(EngineeringLabel.objects.select_for_update(), pk=pk)
    contents = layout.snapshot(label)
    try:
        image = layout.render_png(contents)
    except (ValidationError, layout.LabelFontUnavailable):
        messages.error(request, '无法生成打印件，请在标签编辑页核对。')
        return redirect('engineering_label_edit', pk=pk)
    job = _record_print(request.user, label.pk, contents, image)
    audit(request.user, '工程标签', '生成打印件', [job.pk], label_id=label.pk)
    return redirect('engineering_label_print_detail', pk=job.pk)


def _record_print(user, label_id, contents, image):
    return EngineeringLabelPrint.objects.create(label_id=label_id, snapshot=contents, image=image,
        operator=user, operator_name=(user.get_full_name() or user.get_username())[:150])


@login_required
@require_POST
@transaction.atomic
def reprint(request, pk):
    guard(request)
    source = get_object_or_404(EngineeringLabelPrint.objects.only('label_id'), pk=pk)
    if source.label_id:
        # Match deletion's lock order: source label before its print records.
        EngineeringLabel.objects.select_for_update().filter(pk=source.label_id).only('pk').first()
    original = get_object_or_404(EngineeringLabelPrint.objects.select_for_update().only('label_id', 'image', 'snapshot'), pk=pk)
    job = _record_print(request.user, original.label_id, original.snapshot, original.image)
    audit(request.user, '工程标签', '补打原标签', [job.pk], previous_print_id=original.pk, label_id=original.label_id)
    return redirect('engineering_label_print_detail', pk=job.pk)


@login_required
@never_cache
@require_safe
def print_detail(request, pk):
    guard(request)
    job = get_object_or_404(EngineeringLabelPrint.objects.defer('image').select_related('confirmed_by', 'corrected_by'), pk=pk)
    fields = LabelForm.base_fields
    contents = [(fields[key].label, job.snapshot.get(key)) for key, _caption in layout.ROWS]
    changes = [(fields[key].label, job.snapshot.get(key), job.correction.get(key)) for key, _caption in layout.ROWS
               if job.correction and job.correction.get(key) != job.snapshot.get(key)]
    return render(request, 'inventory/engineering_labels/print.html', {'job': job, 'contents': contents, 'changes': changes})


@login_required
@never_cache
@require_safe
def browser_print(request, pk):
    guard(request)
    job = get_object_or_404(EngineeringLabelPrint.objects.only('confirmed_at'), pk=pk)
    if job.confirmed_at:
        return redirect('engineering_label_print_detail', pk=pk)
    return render(request, 'inventory/engineering_labels/browser_print.html', {'job': job, 'size_mm': layout.SIZE_MM})


@login_required
@never_cache
@require_safe
def print_file(request, pk, extension):
    guard(request)
    job = get_object_or_404(EngineeringLabelPrint.objects.only('image' if request.method == 'GET' else 'pk'), pk=pk)
    formats = {
        'png': ('image/png', 'inline', bytes),
        'pdf': ('application/pdf', 'inline', layout.print_pdf),
        'docx': ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'attachment', word.print_docx),
        'doc': ('application/msword', 'attachment', word.print_doc),
    }
    content_type, disposition, generate = formats[extension]
    try:
        data = generate(bytes(job.image)) if request.method == 'GET' else b''
    except word.LabelWordUnavailable:
        logger.warning('Legacy Word label export failed for print record %s.', pk, exc_info=True)
        return HttpResponse('Word .doc 暂时无法导出，请返回改用 .docx、PDF 或直接打印。',
                            content_type='text/plain; charset=utf-8', status=503)
    response = HttpResponse(data, content_type=content_type)
    response['Content-Disposition'] = f'{disposition}; filename="label-{pk}-{layout.SIZE_MM}x{layout.SIZE_MM}.{extension}"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required
@require_POST
@transaction.atomic
def confirm_print(request, pk):
    guard(request)
    job = get_object_or_404(EngineeringLabelPrint.objects.select_for_update().defer('image'), pk=pk)
    if job.confirmed_at is None:
        job.confirmed_at = timezone.now()
        job.confirmed_by = request.user
        job.save(update_fields=['confirmed_at', 'confirmed_by'])
        audit(request.user, '工程标签', '确认已打印', [job.pk])
    return redirect('engineering_label_print_detail', pk=pk)
