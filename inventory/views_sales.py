"""销售模块：客户、送货单（销售出库）、收款登记、送货单打印与导出"""
import io
import calendar
from datetime import date, timedelta
from decimal import Decimal


from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Count, DecimalField, Exists, ExpressionWrapper, F, OuterRef, Q, Sum, Value,
)
from django.db.models.functions import Coalesce
from django.forms import inlineformset_factory
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.utils.dateparse import parse_date
from openpyxl import Workbook
from openpyxl.styles import Font

from accounts.models import PermissionGrant

from .line_forms import OutboundLineForm
from .purchase_services import orders_with_activity, purchase_read, sales_confirm, summarize
from .models import (
    Customer, CustomerOrder, CustomerOrderStatus, DocSequence, Item, ItemKind, LedgerType, OutboundKind,
    OutboundLine, OutboundOrder, PaymentStatus, Receipt, StockLedger,
)


def _user_display(user):
    """经办人/领用人显示名，避免模板里链式 default 在 None 上炸"""
    if not user:
        return '-'
    return user.get_full_name() or user.username




def _perm(request, action):
    """销售操作权限：管理员、工程师、项目经理之外，采购不能开销售单"""
    if not request.user.is_authenticated:
        return False
    if not (request.user.is_admin_role or request.user.has_grant(PermissionGrant.SALES) or request.user.role in
            ('engineer', 'pm', 'purchaser')):
        messages.error(request, f'没有{action}的权限')
        return False
    return True


# ======================================================================
# 客户
# ======================================================================
class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ('code', 'name', 'short_name', 'contact_person', 'phone',
                  'mobile', 'email', 'address', 'delivery_address',
                  'bank_info', 'tax_no', 'payment_terms', 'note', 'is_active')
        widgets = {'note': forms.Textarea(attrs={'rows': 2})}


@login_required
def sales_home(request):
    """销售看板：按周/月/年汇总送货金额，并提供订单关键词查询。"""
    now = timezone.now()
    today = timezone.localdate() if timezone.is_aware(now) else now.date()
    period = request.GET.get('period', 'month')
    if period not in {'week', 'month', 'year'}:
        period = 'month'
    anchor = parse_date(request.GET.get('date', '')) or today
    if anchor.year < 1900 or anchor.year > 2100:
        anchor = today

    if period == 'week':
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=6)
        previous_anchor = anchor - timedelta(days=7)
        next_anchor = anchor + timedelta(days=7)
    elif period == 'year':
        start, end = date(anchor.year, 1, 1), date(anchor.year, 12, 31)
        previous_anchor = date(anchor.year - 1, anchor.month, min(
            anchor.day, calendar.monthrange(anchor.year - 1, anchor.month)[1]))
        next_anchor = date(anchor.year + 1, anchor.month, min(
            anchor.day, calendar.monthrange(anchor.year + 1, anchor.month)[1]))
    else:
        start = anchor.replace(day=1)
        end = anchor.replace(day=calendar.monthrange(anchor.year, anchor.month)[1])
        previous_month = start - timedelta(days=1)
        next_month = end + timedelta(days=1)
        previous_anchor = previous_month.replace(
            day=min(anchor.day, calendar.monthrange(previous_month.year,
                                                    previous_month.month)[1]))
        next_anchor = next_month.replace(
            day=min(anchor.day, calendar.monthrange(next_month.year,
                                                    next_month.month)[1]))

    sales = OutboundOrder.objects.filter(
        outbound_type=OutboundKind.SALE,
        outbound_date__range=(start, end),
    )
    amount_expr = ExpressionWrapper(
        F('lines__quantity') * F('lines__unit_price'),
        output_field=DecimalField(max_digits=20, decimal_places=2),
    )
    zero = Value(Decimal('0.00'), output_field=DecimalField(
        max_digits=20, decimal_places=2))
    period_rows = list(sales.order_by().values(
        'pk', 'outbound_date', 'customer_id', 'customer__name', 'received_amount',
        'discount',
    ).annotate(subtotal=Coalesce(Sum(amount_expr), zero)))

    bucket_amounts = {}
    bucket_counts = {}
    customer_totals = {}
    total_amount = total_received = Decimal('0.00')
    for row in period_rows:
        amount = (row['subtotal'] - row['discount']).quantize(Decimal('0.01'))
        received = row['received_amount'] or Decimal('0.00')
        total_amount += amount
        total_received += received
        bucket = row['outbound_date']
        if period == 'year':
            bucket = bucket.month
        bucket_amounts[bucket] = bucket_amounts.get(bucket, Decimal('0.00')) + amount
        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
        if row['customer_id']:
            customer = customer_totals.setdefault(row['customer_id'], {
                'name': row['customer__name'], 'count': 0,
                'amount': Decimal('0.00'), 'received': Decimal('0.00'),
            })
            customer['count'] += 1
            customer['amount'] += amount
            customer['received'] += received

    stage_counts = dict(CustomerOrder.objects.filter(
        order_date__range=(start, end)
    ).values('status').annotate(count=Count('pk')).values_list('status', 'count'))
    order_stages = [
        {'value': value, 'label': label, 'count': stage_counts.get(value, 0)}
        for value, label in CustomerOrderStatus.choices
        if stage_counts.get(value, 0)
    ]

    if period == 'week':
        buckets = [start + timedelta(days=offset) for offset in range(7)]
        chart = [{'label': day.strftime('%m/%d'), 'amount': bucket_amounts.get(day, Decimal('0.00')),
                  'count': bucket_counts.get(day, 0)}
                 for day in buckets]
    elif period == 'year':
        chart = [{'label': f'{month}月', 'amount': bucket_amounts.get(month, Decimal('0.00')),
                  'count': bucket_counts.get(month, 0)}
                 for month in range(1, 13)]
    else:
        buckets = [start + timedelta(days=offset)
                   for offset in range((end - start).days + 1)]
        chart = [{'label': f'{day.day}日', 'amount': bucket_amounts.get(day, Decimal('0.00')),
                  'count': bucket_counts.get(day, 0)}
                 for day in buckets]
    peak = max((row['amount'] for row in chart), default=Decimal('0.00'))
    count_peak = max((row['count'] for row in chart), default=0)
    for row in chart:
        row['percent'] = int(row['amount'] * 100 / peak) if peak else 0
        row['count_percent'] = int(row['count'] * 100 / count_peak) if count_peak else 0

    show_amounts = request.user.can_view_sales_amount()
    rank_field = 'count' if request.user.is_factory_purchase_only else 'amount'
    customer_ranking = sorted(customer_totals.values(),
                              key=lambda row: row[rank_field], reverse=True)[:8]
    for row in customer_ranking:
        row['unpaid'] = max(row['amount'] - row['received'], Decimal('0.00'))

    keyword = request.GET.get('q', '').strip()
    selected_customer = request.GET.get('customer', '')
    filtered = sales
    if selected_customer:
        filtered = filtered.filter(customer_id=selected_customer)
    if keyword:
        line_match = OutboundLine.objects.filter(order_id=OuterRef('pk')).filter(
            Q(item__name__icontains=keyword) |
            Q(item__code__icontains=keyword) |
            Q(item__model_no__icontains=keyword) |
            Q(remark__icontains=keyword)
        )
        filtered = filtered.annotate(has_matching_line=Exists(line_match)).filter(
            Q(order_no__icontains=keyword) |
            Q(delivery_no__icontains=keyword) |
            Q(sales_order_no__icontains=keyword) |
            Q(customer__name__icontains=keyword) |
            Q(contact_person__icontains=keyword) |
            Q(has_matching_line=True)
        )
    filtered_rows = list(filtered.order_by().values(
        'pk', 'order_no', 'delivery_no', 'sales_order_no', 'outbound_date',
        'customer__name', 'received_amount', 'discount',
    ).annotate(subtotal=Coalesce(Sum(amount_expr), zero))
      .order_by('-outbound_date', '-pk'))
    filtered_amount = Decimal('0.00')
    filtered_unpaid = Decimal('0.00')
    for row in filtered_rows:
        row['amount'] = (row['subtotal'] - row['discount']).quantize(Decimal('0.01'))
        row['unpaid'] = max(row['amount'] - row['received_amount'], Decimal('0.00'))
        filtered_amount += row['amount']
        filtered_unpaid += row['unpaid']

    return render(request, 'inventory/sales/home.html', {
        'period': period, 'anchor': anchor, 'anchor_date': anchor.isoformat(),
        'previous_anchor': previous_anchor.isoformat(),
        'next_anchor': next_anchor.isoformat(), 'start': start, 'end': end,
        'total_count': len(period_rows), 'total_amount': total_amount,
        'total_received': total_received,
        'total_unpaid': max(total_amount - total_received, Decimal('0.00')),
        'chart': chart, 'customer_ranking': customer_ranking,
        'order_stages': order_stages,
        'customers': Customer.objects.filter(is_active=True).order_by('name'),
        'keyword': keyword, 'selected_customer': selected_customer,
        'orders': filtered_rows[:100], 'result_count': len(filtered_rows),
        'result_amount': filtered_amount, 'result_unpaid': filtered_unpaid,
        'customer_count': Customer.objects.filter(is_active=True).count(),
        'stage_order_count': sum(stage_counts.values()),
        'active_order_count': sum(
            count for value, count in stage_counts.items()
            if value != CustomerOrderStatus.CANCELLED),
        'show_amounts': show_amounts,
    })


@login_required
def customer_list(request):
    q = request.GET.get('q', '').strip()
    qs = Customer.objects.all()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(short_name__icontains=q) |
                       Q(contact_person__icontains=q) | Q(phone__icontains=q) |
                       Q(mobile__icontains=q) | Q(address__icontains=q))
    rows = []
    show_amounts = request.user.can_view_sales_amount()
    for c in qs:
        sales = c.outbound_orders.filter(outbound_type=OutboundKind.SALE)
        row = {
            'cust': c,
            'order_count': sales.count(),
        }
        if show_amounts:
            row.update({
                'amount': sum((o.total_amount for o in sales), Decimal('0')),
                'unpaid': sum((o.unpaid_amount for o in sales
                               if o.payment_status in ('unpaid', 'partial')),
                              Decimal('0')),
            })
        rows.append(row)
    return render(request, 'inventory/sales/customer_list.html',
                  {'rows': rows, 'keyword': q, 'show_amounts': show_amounts})


@login_required
def customer_create(request):
    if not _perm(request, '维护客户'):
        return redirect('/sales/')
    form = CustomerForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        c = form.save()
        messages.success(request, f'客户「{c.name}」已创建')
        return redirect('customer_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': '新建客户', 'back': 'customer_list', 'reuse_key': 'customers',})


@login_required
def customer_edit(request, pk):
    if not _perm(request, '维护客户'):
        return redirect('/sales/')
    c = get_object_or_404(Customer, pk=pk)
    form = CustomerForm(request.POST or None, instance=c)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'客户「{c.name}」已更新')
        return redirect('customer_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': f'编辑客户：{c.name}', 'back': 'customer_list'})


@login_required
@require_POST
def customer_delete(request, pk):
    """删除客户 —— 只有管理员；被送货单/领料单引用过则改为停用"""
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除客户')
        return redirect('customer_list')
    c = get_object_or_404(Customer, pk=pk)
    label = f'「{c.name}」'
    orders = c.outbound_orders.all()
    if orders.exists():
        if c.is_active:
            c.is_active = False
            c.save(update_fields=['is_active'])
            messages.warning(
                request,
                f'客户{label}已被 {orders.count()} 张送货单/领料单引用，不能删除，'
                f'已改为「停用」：新建单据时下拉框不再出现，历史单据照常可查。')
        else:
            messages.info(request, f'客户{label}已经是停用状态')
    else:
        c.delete()
        messages.success(request, f'客户{label}已删除')
    return redirect('customer_list')


# ======================================================================
# 送货单（销售出库）
# ======================================================================
class DeliveryLineForm(OutboundLineForm):
    item_label = '产品'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['item'].error_messages.update(required='请选择产品', invalid_choice='所选产品不存在或已停用')


DeliveryLineFormSet = inlineformset_factory(
    OutboundOrder, OutboundLine,
    form=DeliveryLineForm, extra=3, can_delete=True,
    labels={'item': '产品', 'quantity': '数量', 'unit_price': '单价',
            'remark': '备注'},
)


class DeliveryForm(forms.ModelForm):
    class Meta:
        model = OutboundOrder
        fields = ('customer', 'sales_order_no', 'delivery_no', 'outbound_date',
                  'contact_person', 'contact_phone', 'delivery_address',
                  'discount', 'operator_name')
        labels = {'customer': '收货客户', 'sales_order_no': '客户订单号',
                  'delivery_no': '送货单号', 'outbound_date': '出库/送货日期',
                  'contact_person': '客户联系人', 'contact_phone': '联系人电话',
                  'delivery_address': '送货地址', 'discount': '折扣/优惠金额'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['customer'].queryset = Customer.objects.filter(is_active=True)
        self.fields['delivery_no'].help_text = '留空自动生成 SH-日期-序号'
        self.fields['delivery_no'].required = False

    def clean_discount(self):
        discount = self.cleaned_data['discount']
        if discount < 0:
            raise forms.ValidationError('折扣/优惠金额不能为负数。')
        if self.instance.pk and discount > self.instance.subtotal:
            raise forms.ValidationError('折扣/优惠金额不能超过送货明细金额。')
        return discount


def _delivery_lines_ok(formset):
    """校验明细：必须有明细，销售单单价不能为空"""
    lines = [l for l in formset.save(commit=False) if l.quantity]
    if not lines:
        return None, '请至少添加一条送货明细'
    for l in lines:
        if l.unit_price is None:
            return None, f'「{l.item.name}」未填写单价'
    return lines, None


@login_required
def delivery_list(request):
    q = request.GET.get('q', '').strip()
    cust = request.GET.get('customer', '')
    status = request.GET.get('status', '')
    date_from = request.GET.get('from', '')
    date_to = request.GET.get('to', '')
    qs = (OutboundOrder.objects
          .filter(outbound_type=OutboundKind.SALE)
          .select_related('customer', 'operator'))
    if q:
        qs = qs.filter(Q(order_no__icontains=q) | Q(delivery_no__icontains=q) |
                       Q(sales_order_no__icontains=q) |
                       Q(customer__name__icontains=q) |
                       Q(contact_person__icontains=q))
    if cust:
        qs = qs.filter(customer_id=cust)
    if date_from:
        qs = qs.filter(outbound_date__gte=date_from)
    if date_to:
        qs = qs.filter(outbound_date__lte=date_to)
    rows = []
    for o in qs[:500]:
        if status and o.payment_status != status:
            continue
        rows.append(o)
    return render(request, 'inventory/sales/delivery_list.html', {
        'rows': rows,
        'customers': Customer.objects.filter(is_active=True),
        'keyword': q, 'selected_customer': cust, 'status': status,
        'date_from': date_from, 'date_to': date_to,
        'total_amount': sum((o.total_amount for o in rows), Decimal('0')),
        'unpaid_amount': sum((o.unpaid_amount for o in rows
                              if o.payment_status in ('unpaid', 'partial')),
                             Decimal('0')),
    })


@login_required
def delivery_create(request):
    if not _perm(request, '开送货单'):
        return redirect('/sales/')
    order = OutboundOrder(operator=request.user, outbound_type=OutboundKind.SALE)
    form = DeliveryForm(request.POST or None, instance=order)
    formset = DeliveryLineFormSet(request.POST or None, instance=order, prefix='lines')
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        lines, err = _delivery_lines_ok(formset)
        if not err:
            subtotal = sum((line.quantity * line.unit_price for line in lines), Decimal('0.00'))
            if form.cleaned_data['discount'] > subtotal:
                err = '折扣/优惠金额不能超过送货明细金额'
        if err:
            messages.error(request, err)
        else:
            order = form.save(commit=False)
            order.operator = request.user
            order.outbound_type = OutboundKind.SALE
            order.order_no = DocSequence.next_no('CK')
            if not order.delivery_no:
                order.delivery_no = DocSequence.next_no('SH')
            # 客户档案里的联系人和地址自动带出
            if order.customer:
                order.contact_person = order.contact_person or order.customer.contact_person
                order.contact_phone = order.contact_phone or order.customer.phone
                order.delivery_address = (order.delivery_address or
                                          order.customer.delivery_address or
                                          order.customer.address)
            try:
                order.full_clean(exclude=['project', 'device', 'receiver',
                                          'usage_note', 'discount', 'received_amount'])
            except ValidationError as e:
                messages.error(request, '；'.join(
                    m for ms in e.message_dict.values() for m in ms))
                return render(request, 'inventory/sales/delivery_form.html', {
                    'form': form, 'formset': formset,
                    'title': '新建送货单（销售出库）'})
            order.save()
            formset.instance = order
            for l in order.lines.all():
                l.delete()
            for l in lines:
                l.pk = None
                l.order = order
                l.save()
            try:
                StockLedger.apply_outbound(order, lines, operator=request.user)
            except ValueError as e:
                order.delete()
                messages.error(request, str(e))
            else:
                messages.success(request, f'送货单 {order.delivery_no} 已保存，库存已扣减')
                return redirect('delivery_detail', pk=order.pk)
    return render(request, 'inventory/sales/delivery_form.html', {
        'form': form, 'formset': formset, 'title': '新建送货单（销售出库）'})


@login_required
def delivery_edit(request, pk):
    """修改送货单抬头（客户、地址、折扣等）；明细与库存不动"""
    if not _perm(request, '修改送货单'):
        return redirect('/sales/')
    order = get_object_or_404(OutboundOrder, pk=pk, outbound_type=OutboundKind.SALE)
    form = DeliveryForm(request.POST or None, instance=order)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            order = OutboundOrder.objects.select_for_update().get(pk=order.pk)
            received = order.receipts.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            if order.receipts.exists() and form.cleaned_data['customer'] != order.customer:
                form.add_error('customer', '本单已有收款记录，不能更换客户；请先核对并处理收款记录。')
            elif order.subtotal - form.cleaned_data['discount'] < received:
                form.add_error(
                    'discount',
                    f'本单已收 {received}，修改后的应收金额不能低于已收金额；'
                    '请先核对收款或按退款流程处理。',
                )
            else:
                form.save()
        if form.errors:
            return render(request, 'inventory/form_page.html', {
                'form': form, 'title': f'编辑送货单 {order.delivery_no}',
                'back': 'delivery_list'})
        messages.success(request, '送货单已更新')
        return redirect('delivery_detail', pk=order.pk)
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': f'编辑送货单 {order.delivery_no}',
        'back': 'delivery_list'})


@login_required
@require_POST
def delivery_delete(request, pk):
    """
    删除（作废）送货单 —— 只有管理员。

    送货是出库，作废就是把货退回仓库：先按整单数量反记正数流水，
    再删单据（收款记录随单据级联删除）。台账留「送货单作废」可追溯。
    """
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除送货单')
        return redirect('delivery_list')

    from .table_services import audit, delete_record
    try:
        with transaction.atomic():
            order = get_object_or_404(OutboundOrder.objects.select_for_update(), pk=pk, outbound_type=OutboundKind.SALE)
            no = order.delivery_no or order.order_no
            batch_returns = (list(order.finished_allocations.values_list('batch__batch_no', 'quantity'))
                             if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else [])
            delete_record(order, request.user)
            audit(request.user, 'deliveries', 'void', [pk], delivery_no=no,
                  finished_batch_returns={number: str(qty) for number, qty in batch_returns})
    except (ValidationError, ValueError) as exc:
        messages.error(request, exc.messages[0] if isinstance(exc, ValidationError) else str(exc))
        if order.receipts.exists():
            return redirect('delivery_list')
        return redirect('delivery_detail', pk=pk)

    messages.success(request, f'送货单 {no} 已删除，库存已退回')
    return redirect('delivery_list')


@login_required
def delivery_detail(request, pk):
    order = get_object_or_404(
        OutboundOrder.objects.select_related('customer', 'operator'),
        pk=pk, outbound_type=OutboundKind.SALE)
    move = getattr(order, 'purchase_movement', None)
    show_sales = request.user.can_view_sales_amount() or request.user.is_finance_role
    if move and not (show_sales or purchase_read(request.user)):
        raise PermissionDenied
    can_sign = sales_confirm(request.user)
    signing_enabled = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    signed = move if move else order
    stats = summarize(orders_with_activity().get(pk=move.line.order_id)) if move and purchase_read(request.user) else None
    order.operator_display = _user_display(order.operator)
    receipts = list(order.receipts.select_related('operator')) if show_sales else []
    for r in receipts:
        r.operator_display = _user_display(r.operator)
    return render(request, 'inventory/sales/delivery_detail.html', {
        'order': order,
        'lines': order.lines.select_related('item'),
        'receipts': receipts,
        'show_sales': show_sales, 'purchase_move': move, 'purchase_stats': stats,
        'shipment_evidence': move.evidence.all() if move and not request.user.is_factory_purchase_only else (),
        'can_sign': can_sign, 'signing_enabled': signing_enabled,
        'signature_visible': bool(move) or signing_enabled,
        'signature_date': signed.signed_at, 'signature_name': signed.signed_by,
        'signature_url': reverse('purchase_ship_sign', args=[move.pk]) if move else reverse('delivery_signature', args=[order.pk]),
        'can_revoke_signature': signing_enabled and request.user.is_admin_role,
        'can_receive': can_register_delivery_receipt(request.user, order),
        'finished_allocations': (order.finished_allocations.select_related('batch')
                                 if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else ()),
    })


@login_required
@require_POST
def delivery_signature(request, pk):
    from .internal_notices import shipment_changed
    from .production_workflow import refresh_order_stage
    from .table_services import audit
    from .views_purchases import SignatureForm

    revoke = request.POST.get('action') == 'revoke'
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory' or not (request.user.is_admin_role if revoke else sales_confirm(request.user)):
        raise PermissionDenied
    form = SignatureForm(request.POST)
    with transaction.atomic():
        order = get_object_or_404(OutboundOrder.objects.select_for_update(), pk=pk, outbound_type=OutboundKind.SALE)
        if getattr(order, 'purchase_movement', None):
            raise PermissionDenied('采购履约发货请按原采购流程处理签收。')
        parent = None
        if order.sales_order_no and not order.is_sample:
            parent = CustomerOrder.objects.select_for_update().filter(order_no=order.sales_order_no,
                                                                         customer_id=order.customer_id).first()
        if revoke and order.signed_at:
            reason = request.POST.get('reason', '').strip()
            if not reason or len(reason) > 200:
                messages.error(request, '请填写撤销签收的原因，最多 200 字。')
                return redirect('delivery_detail', pk=pk)
            audit(request.user, 'deliveries', '撤销签收', [pk], reason=reason, signed_by=order.signed_by,
                  signed_at=order.signed_at.isoformat())
            order.signed_at, order.signed_by = None, ''
            order.save(update_fields=['signed_at', 'signed_by'])
            shipment_changed(order, request.user, 'signature_revoked')
        elif not revoke and not order.signed_at:
            if not form.is_valid():
                messages.error(request, '请输入签收人，最多 100 字。')
                return redirect('delivery_detail', pk=pk)
            order.signed_at, order.signed_by = timezone.now(), form.cleaned_data['signed_by']
            order.save(update_fields=['signed_at', 'signed_by'])
            audit(request.user, 'deliveries', '登记签收', [pk], signed_by=order.signed_by,
                  signed_at=order.signed_at.isoformat())
            shipment_changed(order, request.user, 'signed')
        else:
            return redirect('delivery_detail', pk=pk)
        if parent:
            refresh_order_stage(parent)
    return redirect('delivery_detail', pk=pk)


@login_required
def delivery_print(request, pk):
    order = get_object_or_404(
        OutboundOrder.objects.select_related('customer'),
        pk=pk, outbound_type=OutboundKind.SALE)
    if not (request.user.can_view_sales_amount() or request.user.is_finance_role):
        raise PermissionDenied
    return render(request, 'inventory/sales/delivery_print.html', {
        'order': order,
        'lines': order.lines.select_related('item'),
    })


# ======================================================================
# 收款
# ======================================================================
class ReceiptForm(forms.ModelForm):
    class Meta:
        model = Receipt
        fields = ('receipt_date', 'amount', 'method', 'note')
        labels = {'receipt_date': '收款日期', 'amount': '收款金额',
                  'method': '收款方式', 'note': '备注'}

    def __init__(self, *args, **kwargs):
        self.order = kwargs.pop('order')
        super().__init__(*args, **kwargs)
        self.fields['amount'].initial = self.order.unpaid_amount

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        received = self.order.receipts.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        remaining = self.order.total_amount - received
        if amount > remaining:
            raise forms.ValidationError(f'本单剩余应收 {max(remaining, Decimal("0.00"))}，不能超收。')
        return amount


def _recalc_received(order):
    total = order.receipts.aggregate(s=Sum('amount'))['s'] or Decimal('0')
    order.received_amount = min(total, Decimal('9999999999.99'))
    order.save(update_fields=['received_amount'])


def can_register_delivery_receipt(user, order):
    return user.is_finance_role or (sales_confirm(user) and not getattr(order, 'purchase_movement', None))


@login_required
def receipt_create(request, pk):
    order = get_object_or_404(OutboundOrder, pk=pk, outbound_type=OutboundKind.SALE)
    if not can_register_delivery_receipt(request.user, order):
        raise PermissionDenied
    form = ReceiptForm(request.POST or None, order=order)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            order = get_object_or_404(OutboundOrder.objects.select_for_update(), pk=order.pk, outbound_type=OutboundKind.SALE)
            received = order.receipts.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            amount = form.cleaned_data['amount']
            remaining = order.total_amount - received
            if amount > remaining:
                form.add_error('amount', f'本单剩余应收 {max(remaining, Decimal("0.00"))}，不能超收。')
            else:
                r = form.save(commit=False)
                r.order = order
                r.operator = request.user
                r.save()
                _recalc_received(order)
                from .internal_notices import receipt_changed
                receipt_changed(r, request.user, 'receipt_added')
        if not form.errors:
            messages.success(request, f'已登记收款 {r.amount}，当前状态：{order.payment_status_label}')
            return redirect('delivery_detail', pk=order.pk)
    return render(request, 'inventory/form_page.html', {
        'form': form,
        'title': f'登记收款：{order.delivery_no}（未收 {order.unpaid_amount}）',
        'back': 'delivery_list'})


@login_required
@require_POST
def receipt_delete(request, pk):
    """删除错误的送货收款记录并重算已收金额，仅管理员可操作。"""
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除收款记录')
        return redirect('delivery_list')
    with transaction.atomic():
        receipt = get_object_or_404(Receipt.objects.select_for_update(), pk=pk)
        order = get_object_or_404(OutboundOrder.objects.select_for_update(), pk=receipt.order_id,
                                  outbound_type=OutboundKind.SALE)
        amount = receipt.amount
        receipt.delete()
        _recalc_received(order)
        from .internal_notices import receipt_changed
        receipt_changed(receipt, request.user, 'receipt_removed')
    messages.success(
        request, f'已删除收款 ¥{amount}，送货单目前已收 ¥{order.received_amount}')
    return redirect('delivery_detail', pk=order.pk)


# ======================================================================
# 导出：销售台账
# ======================================================================
@login_required
def export_deliveries(request):
    if not (request.user.can_view_sales_amount() or request.user.is_finance_role):
        raise PermissionDenied
    wb = Workbook()
    ws = wb.active
    ws.title = '送货单'
    headers = ['送货单号', '出库单号', '送货日期', '客户', '销售订单号',
               '联系人', '电话', '送货地址', '数量', '金额', '已收', '未收', '收款状态']
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font = Font(bold=True)
    qs = (OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE)
          .select_related('customer'))
    for r, o in enumerate(qs, start=2):
        ws.append([o.delivery_no, o.order_no, str(o.outbound_date),
                   o.customer.name if o.customer else '', o.sales_order_no,
                   o.contact_person, o.contact_phone, o.delivery_address,
                   float(o.total_qty), float(o.total_amount),
                   float(o.received_amount or 0), float(o.unpaid_amount),
                   o.payment_status_label])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = (
        f'attachment; filename="deliveries-{timezone.now():%Y%m%d}.xlsx"')
    return resp


def _tag_display(order):
    order.operator_display = _user_display(order.operator)
    return order
