"""供应商货款 —— 按供应商归总：买了什么料、多少钱、付了没、用在哪

数据全部由入库单 + 付款记录自动归总，不单独维护一套账：
  · 交易金额 = 该供应商所有入库单的明细金额合计
  · 已付 / 未付 = 付款记录汇总 vs 应付
  · 用料去向 = 这些物料被哪些项目领用（按领料单的项目归集）

价格敏感，只有管理员和采购能进（can_view_purchase_price）。
"""
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Sum, Q, Count
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook

from .models import (
    InboundLine, InboundOrder, Item, OutboundKind, OutboundLine, PaymentStatus,
    Supplier, SupplierPayment,
)
from .views import THIN_BORDER, _excel_response, _today, _write_header


def _user_display(user):
    if not user:
        return '-'
    return user.get_full_name() or user.username


def _guard(request):
    """价格权限：管理员 / 采购"""
    if not request.user.can_view_purchase_price():
        messages.error(request, '只有管理员和采购可以查看供应商货款与价格')
        return False
    return True


# ======================================================================
# 汇总计算
# ======================================================================
def _supplier_summary():
    """每个供应商一行：交易额、已付、未付、单数、逾期情况"""
    rows = []
    for sup in Supplier.objects.all().order_by('name'):
        orders = list(sup.inbound_orders.filter(purchase_movement__isnull=True).prefetch_related('lines'))
        total = sum((o.total_amount for o in orders), Decimal('0'))
        paid = sum((o.paid_amount or Decimal('0') for o in orders), Decimal('0'))
        unpaid = (total - paid).quantize(Decimal('0.01'))
        overdue = [o for o in orders if o.is_overdue]
        unpaid_orders = [o for o in orders
                         if o.payment_status in (PaymentStatus.UNPAID,
                                                 PaymentStatus.PARTIAL)]
        # 最早一个没付清的约定付款日，用来提示「最近该付哪笔」
        due_dates = [o.due_date for o in unpaid_orders if o.due_date]
        rows.append({
            'supplier': sup,
            'order_count': len(orders),
            'total': total,
            'paid': paid,
            'unpaid': unpaid,
            'unpaid_count': len(unpaid_orders),
            'overdue_count': len(overdue),
            'overdue_amount': sum((o.unpaid_amount for o in overdue),
                                  Decimal('0')),
            'next_due': min(due_dates) if due_dates else None,
            'last_date': max((o.inbound_date for o in orders), default=None),
        })
    return rows


def _supplier_detail(sup):
    """单个供应商：入库单、物料明细、项目去向"""
    orders = list(sup.inbound_orders
                  .filter(purchase_movement__isnull=True)
                  .select_related('operator')
                  .prefetch_related('lines__item', 'payments')
                  .order_by('-inbound_date', '-id'))
    for o in orders:
        o.operator_display = _user_display(o.operator)

    total = sum((o.total_amount for o in orders), Decimal('0'))
    paid = sum((o.paid_amount or Decimal('0') for o in orders), Decimal('0'))

    # 按物料汇总：买过多少、花了多少钱、最近单价
    by_item = {}
    for o in orders:
        for l in o.lines.all():
            row = by_item.setdefault(l.item_id, {
                'item': l.item, 'qty': 0, 'amount': Decimal('0'),
                'last_price': None, 'last_date': None,
            })
            row['qty'] += l.quantity
            if l.unit_price is not None:
                row['amount'] += (l.unit_price * l.quantity)
                if row['last_date'] is None or o.inbound_date > row['last_date']:
                    row['last_date'] = o.inbound_date
                    row['last_price'] = l.unit_price
    item_rows = sorted(by_item.values(), key=lambda r: -r['amount'])

    # 这些物料被哪些项目领走了多少（按领料单的项目归集）
    item_ids = list(by_item.keys())
    project_rows = {}
    if item_ids:
        usage = (OutboundLine.objects
                 .filter(order__outbound_type=OutboundKind.PROJECT,
                         item_id__in=item_ids)
                 .values('order__project__id', 'order__project__code',
                         'order__project__name', 'item_id', 'item__code',
                         'item__name')
                 .annotate(qty=Sum('quantity'))
                 .order_by('order__project__code', 'item__code'))
        for u in usage:
            key = u['order__project__id']
            row = project_rows.setdefault(key, {
                'project_id': key,
                'code': u['order__project__code'] or '（未指定项目）',
                'name': u['order__project__name'] or '',
                'items': [],
                'qty': 0,
            })
            row['items'].append(f"{u['item__name']} ×{u['qty']}")
            row['qty'] += u['qty']

    return {
        'orders': orders,
        'item_rows': item_rows,
        'project_rows': sorted(project_rows.values(),
                               key=lambda r: -r['qty']),
        'payments': _payments_for(orders),
        'total': total,
        'paid': paid,
        'unpaid': (total - paid).quantize(Decimal('0.01')),
        'order_count': len(orders),
        'payment_count': sum(o.payments.count() for o in orders),
    }


def _payments_for(orders):
    """把这几张入库单的付款记录拉平成一个列表，按日期倒序"""
    order_ids = [o.pk for o in orders]
    if not order_ids:
        return []
    pays = list(SupplierPayment.objects
                .filter(order_id__in=order_ids)
                .select_related('order', 'operator')
                .order_by('-pay_date', '-id'))
    for p in pays:
        p.operator_display = _user_display(p.operator)
    return pays


# ======================================================================
# 页面
# ======================================================================
@login_required
def payable_list(request):
    """供应商货款总览：每家欠多少、逾期多少"""
    if not _guard(request):
        return redirect('dashboard')

    rows = _supplier_summary()
    keyword = request.GET.get('q', '').strip()
    only_unpaid = request.GET.get('unpaid') == '1'
    if keyword:
        rows = [r for r in rows
                if keyword in r['supplier'].name
                or keyword in (r['supplier'].short_name or '')
                or keyword in (r['supplier'].contact_person or '')]
    if only_unpaid:
        rows = [r for r in rows if r['unpaid'] > 0]

    totals = {
        'total': sum((r['total'] for r in rows), Decimal('0')),
        'paid': sum((r['paid'] for r in rows), Decimal('0')),
        'unpaid': sum((r['unpaid'] for r in rows), Decimal('0')),
        'overdue': sum((r['overdue_amount'] for r in rows), Decimal('0')),
        'supplier_count': len(rows),
        'unpaid_count': sum(r['unpaid_count'] for r in rows),
    }
    return render(request, 'inventory/payable/list.html', {
        'rows': rows, 'totals': totals,
        'keyword': keyword, 'only_unpaid': only_unpaid,
    })


@login_required
def payable_detail(request, pk):
    """单个供应商的货款明细：入库单、物料、项目去向、付款记录"""
    if not _guard(request):
        return redirect('dashboard')
    sup = get_object_or_404(Supplier, pk=pk)
    data = _supplier_detail(sup)
    data['supplier'] = sup
    return render(request, 'inventory/payable/detail.html', data)


# ======================================================================
# 付款登记
# ======================================================================
class SupplierPaymentForm(forms.ModelForm):
    class Meta:
        model = SupplierPayment
        fields = ('pay_date', 'amount', 'method', 'note')
        labels = {'pay_date': '付款日期', 'amount': '本次付款金额',
                  'method': '付款方式', 'note': '备注'}

    def __init__(self, *args, **kwargs):
        self.order = kwargs.pop('order')
        super().__init__(*args, **kwargs)
        unpaid = self.order.unpaid_amount
        if unpaid > 0:
            self.fields['amount'].initial = unpaid
        self.fields['amount'].help_text = (
            f'本单应付 {self.order.total_amount}，已付 {self.order.paid_amount}，'
            f'还欠 {unpaid}')
        self.fields['method'].widget.attrs['placeholder'] = '转账 / 承兑 / 现金 / 微信'

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        paid = self.order.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        remaining = self.order.total_amount - paid
        if amount > remaining:
            raise forms.ValidationError(f'本单剩余应付 {max(remaining, Decimal("0.00"))}，不能超付。')
        return amount


def _recalc_paid(order):
    """按付款记录重算已付金额"""
    total = order.payments.aggregate(s=Sum('amount'))['s'] or Decimal('0')
    order.paid_amount = min(total, Decimal('9999999999.99'))
    order.save(update_fields=['paid_amount'])


@login_required
def payment_create(request, pk):
    """给某张入库单登记一笔付款"""
    if not _guard(request):
        return redirect('dashboard')
    order = get_object_or_404(
        InboundOrder.objects.select_related('supplier'), pk=pk, purchase_movement__isnull=True)
    form = SupplierPaymentForm(request.POST or None, order=order)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            order = InboundOrder.objects.select_for_update().get(pk=order.pk)
            paid = order.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            amount = form.cleaned_data['amount']
            remaining = order.total_amount - paid
            if amount > remaining:
                form.add_error('amount', f'本单剩余应付 {max(remaining, Decimal("0.00"))}，不能超付。')
            else:
                pay = form.save(commit=False)
                pay.order = order
                pay.operator = request.user
                pay.save()
                _recalc_paid(order)
        if not form.errors:
            sup_name = order.supplier.name if order.supplier else '未指定供应商'
            messages.success(
                request,
                f'已登记付款 {pay.amount} 给「{sup_name}」，'
                f'当前状态：{order.payment_status_label}')
            next_url = request.POST.get('next')
            if next_url:
                return redirect(next_url)
            if order.supplier_id:
                return redirect('payable_detail', pk=order.supplier_id)
            return redirect('inbound_detail', pk=order.pk)
    return render(request, 'inventory/payable/payment_form.html', {
        'form': form, 'order': order,
        'title': f'登记付款：{order.order_no}',
        'next': request.GET.get('next', ''),
    })


@login_required
@require_POST
def payment_delete(request, pk):
    """删除一笔付款记录（登记错了）—— 管理员和采购都可以"""
    if not _guard(request):
        return redirect('dashboard')
    pay = get_object_or_404(SupplierPayment.objects.select_related('order'), pk=pk,
                            purchase_order__isnull=True, order__purchase_movement__isnull=True)
    order = pay.order
    amount = pay.amount
    pay.delete()
    _recalc_paid(order)
    messages.success(request, f'已删除一笔 {amount} 的付款记录，'
                              f'该单当前状态：{order.payment_status_label}')
    return redirect(request.POST.get('next') or 'payable_list')


@login_required
@require_POST
def inbound_due_update(request, pk):
    """快速设置约定付款日期（在入库单详情页直接改）"""
    if not _guard(request):
        return redirect('dashboard')
    order = get_object_or_404(InboundOrder, pk=pk)
    due = request.POST.get('due_date') or None
    if getattr(order, 'purchase_movement', None):
        return redirect('purchase_detail', pk=order.purchase_movement.line.order_id)
    order.due_date = due
    order.save(update_fields=['due_date'])
    messages.success(request, '约定付款日期已更新' if due else '已清除约定付款日期')
    return redirect(request.POST.get('next') or 'inbound_detail')


# ======================================================================
# 导出
# ======================================================================
@login_required
def payable_export(request):
    """导出供应商货款汇总（每家一行）"""
    if not _guard(request):
        return redirect('dashboard')
    wb = Workbook()
    ws = wb.active
    ws.title = '供应商货款'
    headers = ['供应商', '简称', '联系人', '电话', '付款条件', '入库单数',
               '交易金额', '已付金额', '未付金额', '未付单数',
               '逾期单数', '逾期金额', '最近约定付款日', '最后入库日期']
    widths = [28, 14, 12, 16, 20, 10, 14, 14, 14, 10, 10, 14, 16, 14]
    _write_header(ws, headers, widths)

    for row, r in enumerate(_supplier_summary(), start=2):
        s = r['supplier']
        values = [
            s.name, s.short_name, s.contact_person, s.phone, s.payment_terms,
            r['order_count'], float(r['total']), float(r['paid']),
            float(r['unpaid']), r['unpaid_count'], r['overdue_count'],
            float(r['overdue_amount']),
            r['next_due'].strftime('%Y-%m-%d') if r['next_due'] else '',
            r['last_date'].strftime('%Y-%m-%d') if r['last_date'] else '',
        ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v).border = THIN_BORDER

    return _excel_response(wb, f'供应商货款_{_today():%Y%m%d}.xlsx')


@login_required
def payable_detail_export(request, pk):
    """导出单个供应商的货款明细（逐笔入库单）"""
    if not _guard(request):
        return redirect('dashboard')
    sup = get_object_or_404(Supplier, pk=pk)
    wb = Workbook()
    ws = wb.active
    ws.title = '货款明细'
    headers = ['入库单号', '入库日期', '采购单号', '物料编码', '物料名称',
               '数量', '单价', '金额', '约定付款日', '本单应付',
               '本单已付', '本单未付', '付款状态']
    widths = [20, 12, 18, 16, 24, 10, 12, 14, 14, 12, 12, 12, 12]
    _write_header(ws, headers, widths)

    row = 2
    for o in (sup.inbound_orders.select_related('supplier')
              .prefetch_related('lines__item').order_by('-inbound_date', '-id')):
        for l in o.lines.all():
            values = [
                o.order_no, o.inbound_date.strftime('%Y-%m-%d'),
                o.purchase_no, l.item.code, l.item.name, l.quantity,
                float(l.unit_price) if l.unit_price is not None else '',
                float(l.amount) if l.amount is not None else '',
                o.due_date.strftime('%Y-%m-%d') if o.due_date else '',
                float(o.total_amount), float(o.paid_amount),
                float(o.unpaid_amount), o.payment_status_label,
            ]
            for col, v in enumerate(values, start=1):
                ws.cell(row=row, column=col, value=v).border = THIN_BORDER
            row += 1

    return _excel_response(wb, f'货款明细_{sup.name}_{_today():%Y%m%d}.xlsx')
