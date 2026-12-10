import logging
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Exists, OuterRef, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_http_methods, require_safe

from inventory import models as inventory
from inventory.outbound_approval import eligible as outbound_signer, visible as visible_outbound
from inventory.purchase_services import purchase_read
from inventory.production_workflow import SCHEDULABLE, order_stock
from inventory.order_department_work import DOCUMENT_TITLES, document_states, may_view_document
from inventory.message_documents import followups, may_follow
from inventory.internal_document_catalog import new_document_groups, related_creation, sources
from inventory.table_registry import CATALOG, can_write
from inventory.table_services import audit

from .departments import DEPARTMENTS, DEPARTMENT_LABELS, can_manage_schedules, departments_for_user
from .internal_messages import (DEPARTMENT_PENDING, DEPARTMENT_SIGN, UNHANDLED_MESSAGE, department_deliveries,
                                department_read_status, personal_deliveries, personal_messages, personal_sign_filter, publish)
from .message_attachments import LIMIT, MAX_MB, MessageFilesField, attachment_transaction
from .models import InternalAttachment, InternalDepartmentRead
from .models import InternalDecision as Decision, InternalDelivery, InternalMessage as Message
from .models import InternalMessageKind as Kind, RegistrationStatus, Role, User


LINKED_NOTICES = ('order', 'schedule', 'batch', 'purchase', 'purchase_receipt', 'delivery', 'completion')
logger = logging.getLogger(__name__)


def document_link(user, kind, pk):
    if pk is None:
        return None
    if kind == 'purchase_monthly':
        from inventory.monthly_purchase import can_read, detail_url
        row = inventory.MonthlyPurchaseStatement.objects.filter(pk=pk).values_list('supplier_id', 'month').first() if can_read(user) else None
        return (detail_url(*row), '采购月度对账单') if row else None
    if kind == 'registration':
        if user.can_manage_users() and User.objects.filter(pk=pk, registration_status__in=RegistrationStatus.values).exists():
            return reverse('registration_review', args=[pk]), '注册审核'
        return None
    if kind == 'outbound_approval':
        return (reverse('outbound_approval_detail', args=[pk]), f'出库签核 SQ-{pk}') if visible_outbound(user).filter(pk=pk).exists() else None
    if kind == 'shipment':
        from inventory.views_purchases import movement_signer
        move = inventory.PurchaseMovement.objects.filter(pk=pk).first()
        if move and move.state == inventory.PurchaseMovement.State.PENDING and movement_signer(user, move):
            return reverse('purchase_ship_confirm', args=[pk]), f'{move.get_kind_display()}签核'
        return None
    if kind == 'purchase_receipt':
        row = inventory.PurchaseMovement.objects.filter(pk=pk, kind=inventory.PurchaseMovement.Kind.RECEIVE,
                state=inventory.PurchaseMovement.State.POSTED).values_list('inbound_id', 'document_no').first()
        return (reverse('inbound_detail', args=[row[0]]), f'采购入库单 {row[1]}') if row and row[0] else None
    if kind == 'delivery':
        delivery = inventory.OutboundOrder.objects.filter(pk=pk, outbound_type=inventory.OutboundKind.SALE).first()
        if not delivery:
            return None
        if (getattr(delivery, 'purchase_movement', None) and not purchase_read(user)
                and not user.can_view_sales_amount()):
            return None
        return reverse('delivery_detail', args=[pk]), f'发货单 {delivery.delivery_no or delivery.order_no}'
    specs = {
        'order': (inventory.CustomerOrder, 'customer_order_detail', 'order_no', '客户订单', True),
        'schedule': (inventory.ProductionSchedule, 'production_schedule_detail', 'order_no', '生产排单', True),
        'batch': (inventory.FinishedBatch, 'finished_batch_detail', 'batch_no', '成品批次', True),
        'purchase': (inventory.PurchaseOrder, 'purchase_detail', 'order_no', '采购单', purchase_read(user)),
    }
    if kind == 'completion':
        row = inventory.ProductCompletionPlan.objects.filter(pk=pk).values_list('product_id', 'batch_name').first()
        return (reverse('product_completion_detail', args=[row[0], pk]), f'产品完成计划 {row[1]}') if row else None
    if kind == 'engineering_test':
        from inventory.views_engineering_tests import visible_test_requests
        doc = visible_test_requests(user).filter(pk=pk).only('id').first()
        return (reverse('engineering_test_detail', args=[pk]), f'送检申请 {doc.number}') if doc else None
    if kind == 'issue_purchase':
        from inventory.issue_purchasing import visible_requests
        source = visible_requests(user).filter(pk=pk).only('id').first()
        return (reverse('issue_purchase_detail', args=[pk]), source.number) if source else None
    if kind == 'finished_sample':
        from inventory.views_finished_samples import visible_samples
        sample = visible_samples(user).filter(pk=pk).only('id').first()
        return (reverse('finished_sample_detail', args=[pk]), sample.number) if sample else None
    if kind not in specs:
        source = sources(user).get(kind)
        row = source.rows.filter(pk=pk).first() if source else None
        return source.describe(row) if row else None
    if not specs[kind][-1]:
        return None
    model, route, field, label, _ = specs[kind]
    number = model.objects.filter(pk=pk).values_list(field, flat=True).first()
    return (reverse(route, args=[pk]), f'{label} {number}'.strip()) if number is not None else None


class ComposeForm(forms.Form):
    key = forms.UUIDField(widget=forms.HiddenInput)
    title = forms.CharField(label='主题', max_length=160)
    body = forms.CharField(label='正文', max_length=5000, required=False, widget=forms.Textarea(attrs={'rows': 6}))
    important = forms.BooleanField(label='标为重要提醒', required=False)
    attachments = MessageFilesField()
    signer = forms.ModelChoiceField(label='指定签核人', queryset=User.objects.none(), required=False)
    users = forms.ModelMultipleChoiceField(label='收件账号', queryset=User.objects.none(), required=False,
                                          widget=forms.CheckboxSelectMultiple)
    departments = forms.MultipleChoiceField(label='收件部门', choices=DEPARTMENTS, required=False,
                                           widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, actor, signing, restricted=None, **kwargs):
        super().__init__(*args, **kwargs)
        people = User.objects.filter(is_active=True).only('id', 'username', 'first_name', 'last_name', 'role')
        if restricted is not None:
            kind, pk = restricted
            ids = [user.pk for user in people.defer(None) if (
                user.is_finance_role if kind == 'finance' else document_link(user, kind, pk))]
            people = people.filter(pk__in=ids)
            self.fields['departments'].choices = ()
        self.fields['users'].queryset = people
        if signing:
            self.fields['signer'].queryset = people.exclude(pk=actor.pk)
            self.fields['signer'].required = True
            self.fields['users'].label = '抄送账号'
            self.fields['departments'].label = '抄送部门'
        else:
            self.fields.pop('signer')

    def clean(self):
        data = super().clean()
        if 'signer' not in self.fields and not data.get('users') and not data.get('departments'):
            raise forms.ValidationError('请至少选择一个收件账号或部门。')
        return data


class SignForm(forms.Form):
    action = forms.ChoiceField(choices=[(Decision.APPROVED, '批准'), (Decision.RETURNED, '退回')])
    opinion = forms.CharField(label='签核意见', max_length=2000, widget=forms.Textarea(attrs={'rows': 3}))


def may_handle(user):
    return user.is_admin_role or user.role != Role.VIEWER


def department_box(request, code):
    if code not in DEPARTMENT_LABELS:
        raise Http404
    if code not in departments_for_user(request.user):
        raise PermissionDenied('无权访问该部门信息面板。')
    request.session['active_department'] = code
    return department_deliveries(request.user).filter(department=code)


def list_context(request, queryset, title, tab, code=''):
    q = request.GET.get('q', '').strip()[:160]
    if q:
        prefix = 'message__' if queryset.model is InternalDelivery else ''
        queryset = queryset.filter(Q(**{f'{prefix}title__icontains': q}) | Q(**{f'{prefix}sender_name__icontains': q}))
    is_delivery = queryset.model is InternalDelivery
    queryset = queryset.select_related('message__reference' if is_delivery else 'reference').annotate(
        has_attachments=Exists(InternalAttachment.objects.filter(message_id=OuterRef('message_id' if is_delivery else 'pk'))))
    page = Paginator(queryset, 30).get_page(request.GET.get('page'))
    user = request.user
    workflows = set(InternalDelivery.objects.filter(recipient=user, message__kind=Kind.WORKFLOW,
        message_id__in=[(row.message_id if isinstance(row, InternalDelivery) else row.pk) for row in page])
        .values_list('message_id', flat=True))
    if code:
        order_ids = {row.message.source_id for row in page if row.message.source_kind == 'order'}
        order_states = dict(inventory.CustomerOrder.objects.filter(pk__in=order_ids).values_list('pk', 'status'))
        department_documents = may_view_document(user, code)
    for row in page:
        item = row.message if isinstance(row, InternalDelivery) else row
        row.can_handle = bool(code) and not item.decision and may_handle(user)
        row.has_followup = bool(item.source_id and item.source_kind in (*LINKED_NOTICES, 'shipment', 'outbound_approval'))
        if item.source_kind in ('engineering_test', 'issue_purchase', 'finished_sample'):
            row.test_request_link = document_link(user, item.source_kind, item.source_id)
        if code and item.source_kind == 'order' and may_follow(item):
            status = order_states.get(item.source_id)
            if status in SCHEDULABLE:
                row.order_stock_url = reverse('department_message_detail', args=[code, item.pk]) + '#order-stock'
                if code == 'production' and can_manage_schedules(user):
                    row.order_schedule_url = reverse('production_schedule_create') + f'?order={item.source_id}'
            if department_documents and status in document_states(code):
                row.department_document_url = reverse('order_department_document', args=[item.source_id, code])
                row.department_document_title = DOCUMENT_TITLES[code]
        row.can_sign = item.decision == Decision.PENDING and (
            item.signer_id == user.pk or (item.kind == Kind.WORKFLOW and item.pk in workflows))
        if item.kind == Kind.WORKFLOW and item.decision == Decision.PENDING and (
                row.can_sign or (code and item.source_kind == 'shipment' and not item.signer_id)):
            link = document_link(user, item.source_kind, item.source_id)
            row.sign_url = link[0] if link else ''
            row.can_sign = bool(link)
            if item.source_kind == 'outbound_approval':
                kind = inventory.OutboundApproval.objects.filter(pk=item.source_id).values_list('kind', flat=True).first()
                row.can_sign = bool(kind and outbound_signer(user, kind) and link)
            elif item.source_kind == 'purchase':
                row.can_sign = row.can_sign and user.is_admin_role
        elif row.can_sign:
            row.sign_url = reverse('internal_detail', args=[item.pk])
    query = request.GET.copy()
    query.pop('page', None)
    return {'title': title, 'tab': tab, 'department': code, 'q': q, 'page': page, 'page_query': query.urlencode()}


def listing_redirect(request, route, **kwargs):
    values = parse_qsl(request.POST['listing'][:1000])
    query = urlencode([(name, value) for name, value in values if name in ('tab', 'q', 'page')])
    return redirect(f'{reverse(route, kwargs=kwargs)}?{query}')


@login_required
@require_safe
def department_home(request):
    codes = departments_for_user(request.user)
    code = request.session.get('active_department')
    if codes:
        return redirect('department_messages', code=code if code in codes else codes[0])
    return render(request, 'accounts/internal/no_department.html')


@login_required
@never_cache
@require_safe
def inbox(request):
    tab = request.GET.get('tab', 'inbox')
    user = request.user
    if tab == 'sent':
        rows = Message.objects.filter(sender=user).filter(Q(event_key__startswith='manual:') | Q(kind=Kind.WORKFLOW) |
                                                         Q(source_kind__in=LINKED_NOTICES))
        if not user.can_manage_users():
            rows = rows.exclude(source_kind='registration')
    else:
        tab = tab if tab in ('unread', 'pending', 'sign', 'handled') else 'inbox'
        rows = personal_deliveries(user).select_related('message')
        if tab == 'unread':
            rows = rows.filter(read_at__isnull=True)
        elif tab == 'sign':
            rows = rows.filter(personal_sign_filter(user))
        elif tab == 'pending':
            rows = rows.filter(UNHANDLED_MESSAGE)
        elif tab == 'handled':
            rows = rows.filter(handled=True, message__decision='')
    return render(request, 'accounts/internal/list.html', list_context(request, rows, '个人信息平台', tab))


@login_required
@never_cache
@require_safe
def department_inbox(request, code):
    rows = department_box(request, code).select_related('message').annotate(is_read=department_read_status(request.user))
    tab = request.GET.get('tab', 'pending')
    if tab == 'unread':
        rows = rows.filter(is_read=False)
    elif tab == 'unhandled':
        rows = rows.filter(UNHANDLED_MESSAGE)
    elif tab == 'sign':
        rows = rows.filter(DEPARTMENT_SIGN)
    elif tab == 'handled':
        rows = rows.exclude(DEPARTMENT_PENDING)
    elif tab != 'all':
        tab = 'pending'
        rows = rows.filter(DEPARTMENT_PENDING)
    return render(request, 'accounts/internal/list.html',
                  list_context(request, rows, f'{DEPARTMENT_LABELS[code]}信息面板', tab, code))


@login_required
@never_cache
@require_safe
def document_center(request):
    actor = request.user
    code = origin_department(request)
    options = sources(actor)
    query = request.GET.get('q', '').strip()[:100]
    selected = request.GET.get('kind', '')
    if selected and selected not in options:
        raise Http404
    source = options.get(selected)
    suffix = '?' + urlencode({'department': code}) if code else ''
    page, rows, page_query = None, [], ''
    if source:
        page = Paginator(source.search(query), 20).get_page(request.GET.get('page'))
        page_query = urlencode({'kind': selected, 'q': query, **({'department': code} if code else {})})
        for row in page:
            url, label = source.describe(row)
            review = (url if source.native else
                      reverse('internal_linked_sign', args=[selected, row.pk]) + suffix)
            notice = reverse('internal_linked_notice', args=[selected, row.pk]) + suffix if source.notify else ''
            rows.append({'label': label, 'url': url, 'review': review, 'notice': notice, 'native': source.native,
                         'actions': related_creation(actor, selected, row)})
    groups = [(label, [(text, url + ('&' if '?' in url else '?') + urlencode({'department': code})
                       if code and url.startswith(reverse('internal_documents')) else url) for text, url in links])
              for label, links in new_document_groups(actor) if links]
    return render(request, 'accounts/internal/documents.html', {
        'department': code, 'return_url': platform_url(code), 'origin_query': suffix, 'selected_kind': selected,
        'groups': groups,
        'kinds': [(kind, spec.label) for kind, spec in options.items()], 'rows': rows, 'q': query,
        'page': page, 'page_query': page_query,
    })


def origin_department(request):
    code = request.GET.get('department', '')
    return code if code in departments_for_user(request.user) else ''


def platform_url(code):
    return reverse('department_messages', args=[code]) if code else reverse('internal_inbox')


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def compose(request, mode='notice', source_kind='', pk=None):
    signing = mode == 'sign'
    actor = request.user
    code = origin_department(request)
    source = sources(actor).get(source_kind) if source_kind else None
    linkable = (source is not None and (signing or source.notify)) or (not signing and source_kind in LINKED_NOTICES)
    linked = document_link(actor, source_kind, pk) if linkable else None
    if source_kind and not linked:
        raise Http404
    if signing and source and source.native:
        return redirect(linked[0])
    restricted = (source_kind, pk) if source and source.private and (signing or source_kind not in LINKED_NOTICES) else None
    initial = {'key': uuid4(), 'title': f'{linked[1]}{"签核" if signing else "通知"}'[:160] if linked else '',
               'departments': [code] if code and not restricted else []}
    is_post = request.method == 'POST'
    form = ComposeForm(request.POST if is_post else None, request.FILES if is_post else None,
                       actor=actor, signing=signing, restricted=restricted, initial=initial)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        signer = data.get('signer')
        try:
            with attachment_transaction(data['attachments']) as save_files:
                def on_create(record):
                    save_files(record)
                    audit(actor, '内部消息', '发起签核' if signing else '发送消息', [record.pk],
                          recipients=[user.username for user in data['users']], departments=data['departments'],
                          signer=signer.username if signer else '', attachments=len(data['attachments']))

                record = publish(key=f'manual:{actor.pk}:{data["key"]}', sender=actor, title=data['title'], body=data['body'],
                                 users=[user.pk for user in data['users']], departments=data['departments'],
                                 signer=signer, kind=Kind.REQUEST if signing else Kind.NOTICE,
                                 decision=Decision.PENDING if signing else '', source=(source_kind, pk), on_create=on_create,
                                 important=data['important'])
        except (OSError, DatabaseError):
            logger.exception('Could not save internal message')
            form.add_error(None, '消息未发送，请重新选择附件后再试。')
        else:
            messages.success(request, '已发送。')
            if not signing and code and department_deliveries(actor).filter(department=code, message=record).exists():
                return redirect('department_message_detail', code=code, pk=record.pk)
            return redirect('internal_detail', pk=record.pk)
    return render(request, 'accounts/internal/compose.html', {
        'form': form, 'linked': linked, 'department': code, 'signing': signing, 'return_url': platform_url(code),
        'origin_query': '?' + urlencode({'department': code}) if code else '',
        'attachment_limit': LIMIT, 'attachment_mb': MAX_MB, 'title': '发起签核' if signing else '写内部消息',
    })


def visible_message(user, pk):
    return get_object_or_404(personal_messages(user), pk=pk)


@login_required
@never_cache
@require_safe
def attachment_download(request, pk, code=''):
    if code:
        eligible = department_deliveries(request.user).filter(department=code).values('message_id')
    else:
        eligible = personal_messages(request.user).values('pk')
    attachment = get_object_or_404(InternalAttachment, pk=pk, message_id__in=eligible)
    try:
        handle = attachment.file.open('rb')
    except (OSError, ValueError):
        raise Http404('附件已丢失或不存在。')
    response = FileResponse(handle, as_attachment=True, filename=attachment.original_name,
                            content_type='application/octet-stream')
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def detail_context(request, message, delivery=None, code='', form=None):
    user = request.user
    pending = message.kind == Kind.REQUEST and message.decision == Decision.PENDING
    linked = document_link(user, message.source_kind, message.source_id)
    stock_context = {}
    if code and message.source_kind == 'order' and may_follow(message):
        order = inventory.CustomerOrder.objects.filter(pk=message.source_id).first()
        if order:
            stock_context.update({
                'order': order, 'stock_rows': order_stock(order) if order.status in SCHEDULABLE else [],
                'can_ship_order': can_write(user, CATALOG['deliveries']),
                'can_make_schedule': can_manage_schedules(user), 'can_send_production': user.is_sales,
            })
    has_origin = bool(message.reference_id) and (
        department_deliveries(user).filter(department=code, message_id=message.reference_id).exists() if code else
        personal_messages(user).filter(pk=message.reference_id).exists())
    return {
        'item': message, 'delivery': delivery, 'department': code, 'department_name': DEPARTMENT_LABELS.get(code),
        'can_handle': bool(code) and not message.decision and may_handle(user),
        'can_sign': not code and pending and message.signer_id == user.pk and (not message.source_kind or linked is not None),
        'can_cancel': not code and pending and message.sender_id == user.pk,
        'form': form or SignForm(), 'linked': linked,
        'document_actions': followups(user, message, code),
        'sent_targets': [item.recipient.username if item.recipient_id else DEPARTMENT_LABELS[item.department]
                         for item in message.deliveries.select_related('recipient')]
                        if not code and message.sender_id == user.pk else [],
        'has_origin': has_origin,
        **stock_context,
    }


@login_required
@never_cache
@require_safe
def detail(request, pk):
    record = visible_message(request.user, pk)
    delivery = record.deliveries.filter(recipient=request.user).first()
    if request.method == 'GET' and delivery and delivery.read_at is None:
        delivery.read_at = timezone.now()
        InternalDelivery.objects.filter(pk=delivery.pk, read_at__isnull=True).update(read_at=delivery.read_at)
    return render(request, 'accounts/internal/detail.html', detail_context(request, record, delivery))


@login_required
@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def department_detail(request, code, pk):
    box = department_box(request, code)
    if request.method == 'POST':
        if not may_handle(request.user):
            raise PermissionDenied('没有维护部门处理状态的权限。')
        action = request.POST.get('action')
        if action not in ('handle', 'reopen'):
            raise PermissionDenied('无效操作。')
        with transaction.atomic():
            delivery = get_object_or_404(box.select_for_update(), message_id=pk)
            if delivery.message.decision:
                raise PermissionDenied('签核状态由单据处理流程更新。')
            target = action == 'handle'
            if target != delivery.handled:
                delivery.handled, delivery.handled_at = target, timezone.now()
                delivery.handled_by, delivery.handled_name = request.user, request.user.username
                delivery.save(update_fields=['handled', 'handled_at', 'handled_by', 'handled_name'])
                audit(request.user, '部门信息', '已处理' if target else '退回待处理', [pk], department=code)
        if 'listing' in request.POST:
            return listing_redirect(request, 'department_messages', code=code)
        return redirect('department_message_detail', code=code, pk=pk)
    delivery = get_object_or_404(box.select_related('message'), message_id=pk)
    if request.method == 'GET':
        InternalDepartmentRead.objects.get_or_create(user=request.user, delivery=delivery)
    return render(request, 'accounts/internal/detail.html', detail_context(request, delivery.message, delivery, code))


@login_required
@require_POST
def mark_read(request, pk):
    delivery = get_object_or_404(personal_deliveries(request.user), message_id=pk)
    action = request.POST.get('action')
    if action in ('handle', 'reopen'):
        if delivery.message.decision:
            raise PermissionDenied('签核状态由单据处理流程更新。')
        target = action == 'handle'
        now = timezone.now()
        if InternalDelivery.objects.filter(pk=delivery.pk, handled=not target).update(
                handled=target, handled_at=now,
                handled_by=request.user, handled_name=request.user.username):
            audit(request.user, '个人信息', '已处理' if target else '退回待处理', [pk])
    elif action == 'unread':
        InternalDelivery.objects.filter(pk=delivery.pk).update(read_at=None)
    else:
        InternalDelivery.objects.filter(pk=delivery.pk, read_at__isnull=True).update(read_at=timezone.now())
    if 'listing' in request.POST:
        return listing_redirect(request, 'internal_inbox')
    if action == 'unread':
        return redirect(reverse('internal_inbox') + '?tab=unread')
    return redirect('internal_detail', pk=pk)


@login_required
@require_POST
def decide(request, pk):
    actor = request.user
    cancel = request.POST.get('action') == 'cancel'
    form = SignForm(request.POST)
    with transaction.atomic():
        record = get_object_or_404(Message.objects.select_for_update(), pk=pk, kind=Kind.REQUEST)
        if actor.pk != (record.sender_id if cancel else record.signer_id):
            raise PermissionDenied('只有指定签核人可以签核，只有发起人可以撤回。')
        if not cancel and record.source_kind and not document_link(actor, record.source_kind, record.source_id):
            raise PermissionDenied('已无权查看原单据，不能办理签核。')
        if record.decision != Decision.PENDING:
            messages.info(request, '该请求已处理，不能重复提交。')
            return redirect('internal_detail', pk=pk)
        if not cancel and not form.is_valid():
            return render(request, 'accounts/internal/detail.html', detail_context(request, record, form=form), status=400)
        record.decision = Decision.CANCELLED if cancel else form.cleaned_data['action']
        record.opinion = '' if cancel else form.cleaned_data['opinion']
        record.decided_at = timezone.now()
        record.save(update_fields=['decision', 'opinion', 'decided_at'])
        if not cancel:
            record.deliveries.filter(recipient=actor, read_at__isnull=True).update(read_at=record.decided_at)
        recipients = set(record.deliveries.exclude(recipient=None).values_list('recipient_id', flat=True))
        recipients.add(record.sender_id)
        recipients.discard(actor.pk)
        departments = list(record.deliveries.exclude(department='').values_list('department', flat=True))
        publish(key=f'sign-result:{record.pk}', title=f'{record.get_decision_display()}：{record.title}',
                body=record.opinion, sender=actor, users=recipients, departments=departments,
                reference=record, kind=Kind.RESULT, source=(record.source_kind, record.source_id))
        audit(actor, '内部消息', record.get_decision_display(), [pk], opinion=record.opinion)
    messages.success(request, f'{record.get_decision_display()}，相关人员已收到通知。')
    return redirect('internal_detail', pk=pk)
