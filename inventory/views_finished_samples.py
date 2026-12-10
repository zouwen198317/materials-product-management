from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts.departments import (DEPARTMENT_LABELS, can_access_finished_samples,
    can_process_finished_samples, normalize_department, workspace_departments_for_user)
from accounts.internal_messages import publish
from accounts.models import InternalDelivery, User

from .models import FinishedBatch, FinishedSampleRequest as Sample, Item, ItemKind, LedgerType, StockLedger
from .table_services import audit


SOURCE = 'finished_sample'
S = Sample.Status
ZERO = Decimal('0')


def visible_samples(user):
    rows = Sample.objects.all()
    if not can_access_finished_samples(user):
        return rows.none()
    return rows if can_process_finished_samples(user) else rows.filter(applicant=user)


def available_products():
    balance = StockLedger.objects.filter(item_id=OuterRef('pk')).order_by('-pk').values('balance_after')[:1]
    reserved = (FinishedBatch.objects.filter(product_id=OuterRef('pk'), voided_at__isnull=True).order_by()
                .values('product_id').annotate(qty=Sum('remaining')).values('qty'))
    zero = Value(ZERO, output_field=DecimalField(max_digits=16, decimal_places=3))
    return Item.objects.filter(kind=ItemKind.FINISHED, is_active=True).annotate(
        sample_available=Coalesce(Subquery(balance), zero) - Coalesce(Subquery(reserved), zero)).order_by('code')


def product_label(item):
    return ' · '.join(filter(None, (item.code, item.name, item.model_no)))


class ProductChoice(forms.ModelChoiceField):
    def label_from_instance(self, item):
        available = f'{max(ZERO, item.sample_available):.3f}'.rstrip('0').rstrip('.')
        return f'{product_label(item)} · 可领 {available} {item.unit}'


class ApplicationForm(forms.Form):
    key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    department = forms.ChoiceField(label='申请部门')
    product = ProductChoice(label='成品样品', queryset=Item.objects.none(),
                            error_messages={'invalid_choice': '请选择启用的成品，不能领用原料。'})
    quantity = forms.DecimalField(label='申请数量', max_digits=14, decimal_places=3, min_value=Decimal('0.001'))
    needed_date = forms.DateField(label='期望领用日期', required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    purpose = forms.CharField(label='领用用途', max_length=2000, widget=forms.Textarea(attrs={'rows': 3}))

    def __init__(self, *args, actor, selected=None, **kwargs):
        super().__init__(*args, **kwargs)
        codes = workspace_departments_for_user(actor)
        self.fields['department'].choices = [(code, DEPARTMENT_LABELS[code]) for code in codes]
        self.fields['department'].initial = (selected if selected in codes else
            normalize_department(actor.department) or ('general_office' if actor.is_admin_role else codes[0]))
        if len(codes) == 1:
            self.fields['department'].disabled = True
        self.fields['product'].queryset = available_products()


class ActionForm(forms.Form):
    note = forms.CharField(label='办理意见', max_length=500, required=False,
                           widget=forms.Textarea(attrs={'rows': 2}))


def notify(doc, actor, action, *, warehouse=False):
    admins = User.active_administrators().values_list('pk', flat=True) if warehouse else ()
    users = {*admins, doc.applicant_id} - {actor.pk}
    publish(key=f'{SOURCE}:{doc.pk}:{action}', title=f'{doc.number} 成品样品{doc.get_status_display()}',
        body=f'{doc.product_label}\n数量：{doc.quantity:g} {doc.unit}', sender=actor,
        users=users, departments=('warehouse',) if warehouse else (), source=(SOURCE, doc.pk))


@transaction.atomic
def submit(actor, data):
    original = Sample.objects.filter(key=data['key']).first()
    if original:
        if original.applicant_id != actor.pk:
            raise ValidationError('提交凭据已使用，请重新打开申请表。')
        return original
    item = Item.objects.select_for_update().filter(pk=data['product'].pk, is_active=True, kind=ItemKind.FINISHED).first()
    if not item:
        raise ValidationError('所选成品已停用或转类。')
    doc, created = Sample.objects.get_or_create(key=data['key'], defaults={
        'department': data['department'], 'applicant': actor, 'product': item, 'product_label': product_label(item),
        'unit': item.unit, 'quantity': data['quantity'], 'purpose': data['purpose'], 'needed_date': data['needed_date'],
    })
    if doc.applicant_id != actor.pk:
        raise ValidationError('提交凭据已使用，请重新打开申请表。')
    if created:
        notify(doc, actor, 'requested', warehouse=True)
        audit(actor, SOURCE, 'submit', [doc.pk], number=doc.number, department=doc.department, product=item.pk,
              quantity=str(doc.quantity), purpose=doc.purpose, due=str(doc.needed_date or ''))
    return doc


def available_actions(actor, doc):
    processor = can_process_finished_samples(actor)
    reviewer = processor and (actor.pk != doc.applicant_id or actor.is_admin_role)
    actions = []
    if doc.status == S.PENDING and reviewer:
        actions.extend((('approve', '审核通过'), ('reject', '驳回申请')))
    if doc.status in (S.PENDING, S.APPROVED) and (actor.pk == doc.applicant_id or actor.is_admin_role):
        actions.append(('cancel', '撤回申请'))
    if doc.status == S.APPROVED and reviewer:
        actions.append(('issue', '确认已发放'))
    if doc.status == S.ISSUED and processor:
        actions.append(('return', '确认已全部归还'))
    return dict(actions)


def close_warehouse_notice(doc, actor, action):
    InternalDelivery.objects.filter(message__event_key=f'{SOURCE}:{doc.pk}:{action}', department='warehouse',
        handled=False).update(handled=True, handled_at=timezone.now(), handled_by=actor, handled_name=actor.username)


@transaction.atomic
def transition(actor, pk, action, note):
    doc = get_object_or_404(visible_samples(actor).select_for_update(), pk=pk)
    if action not in available_actions(actor, doc):
        raise PermissionDenied('当前状态或账号不能办理此操作。')
    if action in ('reject', 'return') and not note:
        raise ValidationError('请填写驳回或归还说明。')
    if action in ('issue', 'return'):
        item = Item.objects.select_for_update().get(pk=doc.product_id)
        if item.kind != ItemKind.FINISHED or (action == 'issue' and (not item.is_active or item.unit != doc.unit)):
            raise ValidationError('成品档案或计量单位已变更，无法过账。')
        if action == 'return' and item.unit != doc.unit:
            raise ValidationError('成品计量单位已变更，请先由管理员核对原计量单位。')
        if action == 'issue':
            available = max(ZERO, available_products().get(pk=item.pk).sample_available)
            if doc.quantity > available:
                raise ValidationError(f'可领成品仅剩 {available:g} {doc.unit}；客户订单预留批次不可领用。')
        StockLedger._post(item, -doc.quantity if action == 'issue' else doc.quantity,
            LedgerType.SAMPLE_ISSUE if action == 'issue' else LedgerType.SAMPLE_RETURN,
            ref_type=SOURCE, ref_id=doc.pk, ref_no=doc.number, operator=actor, note=note[:200])
    now = timezone.now()
    previous = doc.status
    if action in ('approve', 'reject'):
        doc.status = S.APPROVED if action == 'approve' else S.REJECTED
        doc.reviewed_by, doc.reviewed_at, doc.review_note = actor, now, note
    elif action == 'issue':
        doc.status, doc.issued_by, doc.issued_at = S.ISSUED, actor, now
    else:
        doc.status = S.CANCELLED if action == 'cancel' else S.RETURNED
        doc.closed_by, doc.closed_at, doc.close_note = actor, now, note
    doc.save()
    if previous in (S.PENDING, S.APPROVED):
        close_warehouse_notice(doc, actor, 'requested' if previous == S.PENDING else 'approve')
    notify(doc, actor, action, warehouse=action == 'approve')
    audit(actor, SOURCE, action, [doc.pk], number=doc.number, previous=previous, status=doc.status,
          quantity=str(doc.quantity), note=note)


@login_required
@require_http_methods(['GET', 'POST'])
def sample_list(request):
    actor = request.user
    if not can_access_finished_samples(actor):
        raise PermissionDenied('请先分配工作部门。')
    form = ApplicationForm(request.POST if request.method == 'POST' else None,
        actor=actor, selected=request.session.get('active_department'))
    if request.method == 'POST' and form.is_valid():
        try:
            doc = submit(actor, form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, '申请已提交，尚未扣减库存。')
            return redirect('finished_sample_detail', pk=doc.pk)
    rows = visible_samples(actor).select_related('applicant', 'product')
    q = request.GET.get('q', '').strip()[:150]
    status = request.GET.get('status', '')
    if q:
        match = Q(product_label__icontains=q) | Q(product__size_spec__icontains=q) | Q(product__spec__icontains=q) | Q(purpose__icontains=q) | Q(applicant__username__icontains=q)
        number = q.upper().removeprefix('YP-')
        if number.isascii() and number.isdecimal() and len(number) < 19:
            match |= Q(pk=int(number))
        rows = rows.filter(match)
    if status in S.values:
        rows = rows.filter(status=status)
    if request.GET.get('format') == 'xlsx':
        from openpyxl import Workbook
        from .views import _excel_response, _write_header
        from .views_tables import excel_value
        book = Workbook()
        sheet = book.active
        sheet.title = '成品样品领用'
        _write_header(sheet, ('申请单号', '成品', '数量', '单位', '部门', '申请人', '用途', '申请时间', '状态'), [20] * 9)
        for doc in rows.iterator():
            submitted = timezone.localtime(doc.submitted_at) if timezone.is_aware(doc.submitted_at) else doc.submitted_at
            sheet.append([excel_value(value) for value in (doc.number, doc.product_label, doc.quantity, doc.unit,
                DEPARTMENT_LABELS[doc.department], str(doc.applicant), doc.purpose,
                submitted.strftime('%Y-%m-%d %H:%M'), doc.get_status_display())])
        return _excel_response(book, '成品样品领用.xlsx')
    printing = request.GET.get('format') == 'print'
    page = None if printing else Paginator(rows, 25).get_page(request.GET.get('page'))
    rows = list(rows if printing else page)
    for doc in rows:
        doc.department_label = DEPARTMENT_LABELS[doc.department]
    return render(request, 'inventory/finished_samples/list.html', {
        'form': form, 'rows': rows, 'page': page, 'printing': printing, 'q': q, 'status': status,
        'statuses': S.choices, 'page_query': urlencode({'q': q, 'status': status}),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def sample_detail(request, pk):
    actor = request.user
    doc = get_object_or_404(visible_samples(actor).select_related('applicant', 'reviewed_by', 'issued_by', 'closed_by'), pk=pk)
    form = ActionForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            transition(actor, pk, request.POST.get('action'), form.cleaned_data['note'])
        except (ValidationError, ValueError) as exc:
            form.add_error(None, exc if isinstance(exc, ValidationError) else str(exc))
        else:
            return redirect('finished_sample_detail', pk=pk)
    return render(request, 'inventory/finished_samples/detail.html', {
        'doc': doc, 'department': DEPARTMENT_LABELS[doc.department], 'form': form,
        'actions': available_actions(actor, doc).items(),
    })
