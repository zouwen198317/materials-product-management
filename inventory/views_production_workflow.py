from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from accounts.departments import can_manage_schedules, can_view_product_material_price, departments_for_user
from accounts.models import PermissionGrant

from . import outbound_approval as approvals, production_workflow as workflow
from .models import (CustomerOrder, FinishedBatch, Item, ItemKind, OutboundKind, OutboundLine, OutboundOrder,
                     ProductionSchedule, ScheduleStatus, StockLedger)
from .table_registry import CATALOG, can_write


class ScheduleForm(forms.ModelForm):
    class Meta:
        model = ProductionSchedule
        fields = ('due_date', 'delivery_date', 'sales_owner', 'production_owner', 'outsourced', 'contractor', 'note')
        widgets = {'due_date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
                   'delivery_date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
                   'note': forms.Textarea(attrs={'rows': 3})}

    def clean(self):
        data = super().clean()
        if data.get('due_date') and data.get('delivery_date') and data['due_date'] > data['delivery_date']:
            self.add_error('due_date', '完工期限不能晚于交货日期。')
        if data.get('outsourced') and not data.get('contractor'):
            self.add_error('contractor', '有外协时请填写外协单位。')
        if not data.get('outsourced') and data.get('contractor'):
            self.add_error('outsourced', '已填写外协单位，请勾选有外协。')
        return data


class ScheduleCreateForm(ScheduleForm):
    allow_no_materials = forms.BooleanField(label='确认无自供原料（仅用于无配方产品）', required=False)


class ReceiveForm(forms.Form):
    production_date = forms.DateField(label='实际生产日期', widget=forms.DateInput(attrs={'type': 'date'}))
    issue_mode = forms.ChoiceField(label='原料扣账方式', choices=[('auto', '本次入库按排单扣原料'),
        ('existing', '使用已过账领料单，不重复扣料')])
    issue_no = forms.CharField(label='已过账领料单号', max_length=64, required=False,
        help_text='仅选择使用已过账领料单时填写。')
    confirm = forms.BooleanField(label='确认入成品仓，并过账库存')

    def clean(self):
        data = super().clean()
        if data.get('issue_mode') == 'existing' and not data.get('issue_no'):
            self.add_error('issue_no', '请选择已过账的领料单号。')
        if data.get('issue_mode') == 'auto' and data.get('issue_no'):
            self.add_error('issue_mode', '已填写领料单号，请选择使用已过账领料单。')
        return data


class VoidForm(forms.Form):
    reason = forms.CharField(label='冲销原因', max_length=200)
    confirm = forms.BooleanField(label='确认冲销成品入库')


class ScheduleIssueForm(approvals.ApprovalChoice):
    outbound_date = forms.DateField(label='领料日期', widget=forms.DateInput(attrs={'type': 'date'}))
    operator_name = forms.CharField(label='经办人', max_length=100)
    usage_note = forms.CharField(label='用途说明', required=False, max_length=200,
                                 widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, kind='issues', **kwargs)
        self.fields['approver'].required = True
        self.fields['approver'].empty_label = '请选择签核人'


def show_cost(user):
    return (not user.is_factory_purchase_only and can_view_product_material_price(user)
            and (user.is_finance_role or user.has_grant(PermissionGrant.SALES)
                 or not {'production', 'engineering'}.intersection(departments_for_user(user))))


def form_errors(form, exc):
    if isinstance(exc, ValidationError):
        for field, errors in (exc.message_dict if hasattr(exc, 'message_dict') else {None: exc.messages}).items():
            form.add_error(field if field in form.fields else None, errors)
    else:
        form.add_error(None, str(exc))


def paged(request, rows):
    page = Paginator(rows, 30).get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    return {'page': page, 'page_query': params.urlencode()}


@login_required
def schedule_list(request):
    q = request.GET.get('q', '').strip()[:200]
    status = request.GET.get('status', 'open')
    rows = ProductionSchedule.objects.select_related('customer_order__customer', 'product')
    if q:
        rows = rows.filter(Q(order_no__icontains=q) | Q(customer_order__order_no__icontains=q) |
                           Q(customer_order__customer__name__icontains=q) | Q(product__name__icontains=q) |
                           Q(product__code__icontains=q) | Q(product__model_no__icontains=q) | Q(product__size_spec__icontains=q) |
                           Q(contractor__icontains=q))
    if status == 'open':
        rows = rows.filter(status__in=[ScheduleStatus.PENDING, ScheduleStatus.RUNNING, ScheduleStatus.COMPLETED])
    elif status in ScheduleStatus.values:
        rows = rows.filter(status=status)
    return render(request, 'inventory/production/schedule_list.html', {
        **paged(request, rows), 'q': q, 'status': status, 'statuses': ScheduleStatus.choices,
        'can_manage': can_manage_schedules(request.user), 'today': workflow.business_date(),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def schedule_create(request, order_id=None):
    from_order = order_id is not None
    if not ((from_order and request.user.is_sales) or (not from_order and can_manage_schedules(request.user))):
        raise PermissionDenied('没有新建排单权限')
    candidates = CustomerOrder.objects.filter(status__in=workflow.SCHEDULABLE).select_related('customer', 'operator')
    if not from_order:
        value = request.POST.get('order', '') if request.method == 'POST' else request.GET.get('order', '')
        order_id = value if value.isdecimal() and len(value) <= 18 else None
    order = get_object_or_404(CustomerOrder.objects.select_related('customer', 'operator'), pk=order_id) if order_id else None
    stock_rows = workflow.order_stock(order) if order else []
    items = [(row['product'], row['due']) for row in stock_rows if row['can_plan']]
    selected_product = (request.POST if request.method == 'POST' else request.GET).get('product', '')
    unavailable_product = bool(selected_product and all(str(item.pk) != selected_product for item, _ in items))
    initial = {'sales_owner': order.operator_name or order.operator.get_full_name() or order.operator.username} if order else {}
    form = ScheduleCreateForm(request.POST if request.method == 'POST' else None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        try:
            product_id = None
            if not order:
                raise ValidationError('请选择正式客户订单。')
            if not from_order or selected_product:
                choice = selected_product
                if not choice.isascii() or not choice.isdecimal() or len(choice) > 18:
                    raise ValidationError('请选择该订单尚未排产的产品。')
                product_id = int(choice)
            schedules = workflow.schedule_order(order.pk, request.user, form.cleaned_data, product_id)
        except ValidationError as exc:
            form_errors(form, exc)
        else:
            messages.success(request, f'已创建 {len(schedules)} 张生产排单。')
            if from_order:
                return redirect('customer_order_detail', pk=order.pk)
            return redirect('production_schedule_detail', pk=schedules[0].pk)
    return render(request, 'inventory/production/workflow_form.html', {
        'title': '发送到生产部' if from_order else '新建生产排单', 'order': order,
        'form': form, 'items': items, 'candidates': candidates, 'create': True, 'from_order': from_order,
        'selected_product': selected_product, 'unavailable_product': unavailable_product, 'stock_rows': stock_rows,
        'can_ship_order': can_write(request.user, CATALOG['deliveries']),
        'back': reverse('customer_order_detail', args=[order.pk]) if from_order else reverse('production_schedule_list'),
    })


def material_rows(schedule, can_see_cost=False):
    fields = ['item_id', 'code', 'name', 'model_no', 'unit', 'per_unit', 'quantity', 'item__model_no', 'item__size_spec', 'item__spec']
    if can_see_cost:
        fields.extend(['estimated_price', 'price_source', 'price_date'])
    rows = list(schedule.materials.values(*fields))
    from .models import format_material_specification
    for row in rows:
        model, size, spec = (row.pop(field) for field in ('item__model_no', 'item__size_spec', 'item__spec'))
        row['specification'] = (row['model_no'] if row['model_no'] and row['model_no'] != model
                                else format_material_specification(model, size, spec))
    if schedule.status not in (ScheduleStatus.STOCKED, ScheduleStatus.CANCELLED):
        stock = dict(StockLedger.objects.filter(item_id__in=[row['item_id'] for row in rows], pk=Subquery(
            StockLedger.objects.filter(item_id=OuterRef('item_id')).order_by('-pk').values('pk')[:1],
        )).values_list('item_id', 'balance_after'))
        for row in rows:
            row['available'] = stock.get(row['item_id'], 0)
            row['short'] = max(0, row['quantity'] - row['available'])
    if can_see_cost:
        for row in rows:
            price = row['estimated_price']
            row['amount'] = row['quantity'] * price if price is not None else None
    return rows


@login_required
@require_http_methods(['GET', 'POST'])
def schedule_detail(request, pk):
    schedule = get_object_or_404(ProductionSchedule.objects.select_related(
        'customer_order__customer', 'product', 'material_issue', 'finished_batch'), pk=pk)
    can_manage = can_manage_schedules(request.user)
    if request.method == 'POST':
        if not can_manage:
            raise PermissionDenied('没有维护生产排单权限')
        action = request.POST.get('action')
        if action not in ('start', 'complete', 'cancel'):
            raise PermissionDenied('无效操作')
        try:
            workflow.transition(pk, action, request.user, {})
            messages.success(request, '生产排单状态已更新。')
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        return redirect('production_schedule_detail', pk=pk)
    costs = show_cost(request.user) and schedule.status == ScheduleStatus.STOCKED
    from .message_documents import schedule_issue_actions
    return render(request, 'inventory/production/schedule_detail.html', {
        'schedule': schedule, 'can_manage': can_manage, 'materials': material_rows(schedule, costs),
        'show_cost': costs, 'batch': getattr(schedule, 'finished_batch', None),
        'can_open_order': request.user.is_sales,
        'issue_actions': schedule_issue_actions(request.user, schedule),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def schedule_form(request, pk, action):
    if not can_manage_schedules(request.user):
        raise PermissionDenied('没有维护生产排单权限')
    schedule = get_object_or_404(ProductionSchedule.objects.select_related('customer_order__customer', 'product'), pk=pk)
    data = request.POST if request.method == 'POST' else None
    inbound = action == 'receive'
    form = (ReceiveForm(data, initial={'production_date': workflow.business_date(schedule.completed_at)})
            if inbound else ScheduleForm(data, instance=schedule))
    if ((inbound and schedule.status != ScheduleStatus.COMPLETED) or
            (not inbound and schedule.status in (ScheduleStatus.STOCKED, ScheduleStatus.CANCELLED))):
        messages.error(request, '该生产排单当前不能办理此操作。')
        return redirect('production_schedule_detail', pk=pk)
    if inbound and schedule.material_issue_id:
        form.fields.pop('issue_mode')
        form.fields.pop('issue_no')
    if request.method == 'POST' and form.is_valid():
        try:
            if inbound:
                batch = workflow.receive_finished(pk, request.user, form.cleaned_data)
                messages.success(request, '成品批次已入库。')
                return redirect('finished_batch_detail', pk=batch.pk)
            workflow.transition(pk, 'edit', request.user, form.cleaned_data)
            messages.success(request, '排单已更新。')
            return redirect('production_schedule_detail', pk=pk)
        except (ValidationError, ValueError) as exc:
            form_errors(form, exc)
    return render(request, 'inventory/production/workflow_form.html', {
        'title': '确认成品入库' if inbound else '编辑生产排单', 'form': form, 'schedule': schedule,
        'materials': material_rows(schedule) if inbound else [],
        'back': reverse('production_schedule_detail', args=[pk]),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def schedule_issue(request, pk, *, retry=None):
    actor = request.user
    if not actor.can_outbound():
        raise PermissionDenied('没有领料出库权限。')
    schedule = get_object_or_404(ProductionSchedule.objects.select_related('customer_order__customer', 'product'), pk=pk)
    initial = {'outbound_date': workflow.business_date(), 'operator_name': actor.get_full_name() or actor.username,
               'usage_note': f'生产排单 {schedule.order_no} · 客户订单 {schedule.customer_order.order_no}'}
    if retry:
        initial['usage_note'] = retry.payload['header'].get('usage_note', '')
    form = ScheduleIssueForm(request.POST if request.method == 'POST' else None, actor=actor, initial=initial)

    def blocked(parent, schedule):
        if not workflow.material_issue_allowed(parent, schedule) or not schedule.materials.exists():
            return '该排单当前不能新建领料单。'
        if workflow.pending_material_approval(schedule).exists():
            return '该排单已有待签核领料单，请先处理原签核。'
        return ''

    if request.method == 'GET':
        if schedule.material_issue_id:
            return redirect('issue_detail', pk=schedule.material_issue_id)
        pending = workflow.pending_material_approval(schedule).filter(pk__in=approvals.visible(actor)).first()
        if pending:
            return redirect('outbound_approval_detail', pk=pending.pk)
        reason = blocked(schedule.customer_order, schedule)
        if reason:
            messages.error(request, reason)
            return redirect('production_schedule_detail', pk=pk)
    elif form.is_valid():
        try:
            with transaction.atomic():
                parent, schedule = workflow.lock_schedule(pk)
                data = form.cleaned_data
                key = data['approval_key']
                prior = (approvals.replacement(retry) if retry else approvals.visible(actor).filter(
                    key=key, requester=actor, kind='issues', payload__production_schedule_id=pk).first())
                if prior:
                    return redirect('outbound_approval_detail', pk=prior.pk)
                if schedule.material_issue_id:
                    return redirect('issue_detail', pk=schedule.material_issue_id)
                reason = blocked(parent, schedule)
                if reason:
                    raise ValidationError(reason)
                if not workflow.business_date(schedule.created_at) <= data['outbound_date'] <= workflow.business_date():
                    raise ValidationError({'outbound_date': '领料日期必须在排单日和今天之间。'})
                issue = OutboundOrder(outbound_type=OutboundKind.PROJECT, customer_id=parent.customer_id,
                                      outbound_date=data['outbound_date'], usage_note=data['usage_note'],
                                      operator_name=data['operator_name'], operator=actor)
                lines = [OutboundLine(item=row.item, quantity=row.quantity) for row in schedule.materials.select_related('item')]
                record = approvals.submit(issue, lines, 'issues', actor, data['approver'], key,
                                          production_schedule=schedule, replaces=retry)
            messages.success(request, '已提交领料签核，尚未扣减库存。')
            return redirect('outbound_approval_detail', pk=record.pk)
        except (ValidationError, IntegrityError) as exc:
            form_errors(form, exc if isinstance(exc, ValidationError) else '提交凭据冲突，请重新打开表单。')
    return render(request, 'inventory/production/workflow_form.html', {
        'title': '按排单创建领料单', 'schedule_issue': True, 'schedule': schedule, 'form': form,
        'retry': retry,
        'materials': material_rows(schedule), 'back': reverse('production_schedule_detail', args=[pk]),
    })


def legacy_stock():
    balance = StockLedger.objects.filter(item_id=OuterRef('pk')).order_by('-pk').values('balance_after')[:1]
    reserved = (FinishedBatch.objects.filter(product_id=OuterRef('pk'), voided_at__isnull=True)
                .order_by().values('product_id').annotate(total=Sum('remaining')).values('total')[:1])
    zero = Value(0, output_field=DecimalField(max_digits=16, decimal_places=3))
    return Item.objects.filter(kind=ItemKind.FINISHED).annotate(
        unbatched=Coalesce(Subquery(balance), zero) - Coalesce(Subquery(reserved), zero),
    ).filter(unbatched__gt=0).order_by('code')


@login_required
def batch_list(request):
    q = request.GET.get('q', '').strip()[:200]
    status = request.GET.get('status', 'stock')
    rows = FinishedBatch.objects.select_related('product', 'customer', 'schedule__customer_order')
    if q:
        rows = rows.filter(Q(batch_no__icontains=q) | Q(product_name__icontains=q) | Q(product_code__icontains=q) |
                           Q(model_no__icontains=q) | Q(product__size_spec__icontains=q) | Q(customer__name__icontains=q) |
                           Q(schedule__customer_order__order_no__icontains=q) | Q(sales_owner__icontains=q))
    if status == 'stock':
        rows = rows.filter(voided_at__isnull=True, remaining__gt=0)
    elif status == 'shipped':
        rows = rows.filter(voided_at__isnull=True, remaining=0)
    elif status == 'void':
        rows = rows.filter(voided_at__isnull=False)
    elif status == 'legacy':
        rows = legacy_stock()
        if q:
            rows = rows.filter(Q(name__icontains=q) | Q(code__icontains=q) | Q(model_no__icontains=q))
    return render(request, 'inventory/production/batch_list.html', {
        **paged(request, rows), 'q': q, 'status': status,
    })


@login_required
@require_http_methods(['GET', 'POST'])
def batch_detail(request, pk):
    batch = get_object_or_404(FinishedBatch.objects.select_related(
        'customer', 'schedule__customer_order', 'schedule__material_issue', 'assembly', 'received_by'), pk=pk)
    can_void = request.user.is_admin_role and not batch.voided_at and batch.quantity == batch.remaining
    form = VoidForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST':
        if not request.user.is_admin_role:
            raise PermissionDenied('只有管理员可以冲销成品入库')
        if form.is_valid():
            try:
                workflow.void_finished(pk, request.user, form.cleaned_data['reason'])
                messages.success(request, '成品入库已冲销。')
                return redirect('finished_batch_detail', pk=pk)
            except (ValidationError, ValueError) as exc:
                form_errors(form, exc)
    costs = show_cost(request.user)
    materials = material_rows(batch.schedule, costs)
    return render(request, 'inventory/production/batch_detail.html', {
        'batch': batch, 'form': form, 'can_void': can_void, 'show_cost': costs, 'materials': materials,
        'cost_total': sum(row['amount'] for row in materials) if costs and materials and
                      all(row['amount'] is not None for row in materials) else None,
        'allocations': batch.allocations.select_related('outbound').order_by('-outbound__outbound_date', '-pk'),
        'can_ship': request.user.is_sales and batch.remaining > 0 and not batch.voided_at,
        'can_open_delivery': request.user.can_view_sales_amount() or request.user.is_finance_role,
    })
