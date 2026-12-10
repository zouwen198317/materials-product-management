"""Operational reports built from posted inventory, sales and payment records."""
from collections import defaultdict
import calendar
from datetime import date, timedelta
from decimal import Decimal
import re

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST
from openpyxl import Workbook

from finance.models import EntryKind, FinanceEntry
from projects.models import ProjectInvoice, ProjectReceipt

from .models import (
    Customer, InboundLine, InboundOrder, LedgerType, OutboundKind,
    OutboundLine, OutboundOrder, Receipt, StockLedger, SupplierPayment,
    Supplier, SupplierInvoice, PurchaseMovement, weighted_purchase_price,
)
from .views import _excel_response, _today, _write_header
from .purchase_services import amount as extended_amount


ZERO = Decimal('0.00')


def posted_direct_shipments():
    return PurchaseMovement.objects.filter(kind=PurchaseMovement.Kind.DIRECT,
        state=PurchaseMovement.State.POSTED).select_related('line__item', 'line__order__supplier')


class SupplierInvoiceForm(forms.ModelForm):
    class Meta:
        model = SupplierInvoice
        fields = ('supplier', 'inbound_order', 'invoice_no', 'invoice_date',
                  'invoice_type', 'amount', 'tax_amount', 'note')
        widgets = {'invoice_date': forms.DateInput(attrs={'type': 'date'})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['supplier'].queryset = Supplier.objects.filter(is_active=True)
        self.fields['inbound_order'].queryset = InboundOrder.objects.filter(
            purchase_movement__isnull=True).select_related('supplier').order_by('-inbound_date')
        self.fields['inbound_order'].required = False

    def clean(self):
        data = super().clean()
        order = data.get('inbound_order')
        supplier = data.get('supplier')
        if order and supplier and order.supplier_id and order.supplier_id != supplier.pk:
            self.add_error('inbound_order', '关联入库单的供应商与发票供应商不一致')
        return data


def _period(request, default_year=False):
    today = _today()
    start = parse_date(request.GET.get('from', ''))
    end = parse_date(request.GET.get('to', ''))
    year = request.GET.get('year', '').strip()
    if default_year and not start and not end:
        try:
            selected_year = int(year) if year else today.year
            start, end = date(selected_year, 1, 1), date(selected_year, 12, 31)
        except (TypeError, ValueError):
            start, end = date(today.year, 1, 1), date(today.year, 12, 31)
    if start and end and start > end:
        start, end = end, start
    return start, end


def _range(qs, field, start, end):
    if start:
        qs = qs.filter(**{f'{field}__gte': start})
    if end:
        qs = qs.filter(**{f'{field}__lte': end})
    return qs


def _can_sales_amount(user):
    return user.is_admin_role or user.can_view_sales_amount()


def _report(request, title, headers, rows, totals=None, note='', export_name=None,
            filters=None, detail_headers=None, details=None, money_columns=(), detail_money_columns=()):
    if request.GET.get('export') == 'xlsx':
        wb = Workbook()
        ws = wb.active
        ws.title = re.sub(r'[\\/*?:\[\]]', '_', title)[:31]
        _write_header(ws, headers, [20] * len(headers))
        for row in rows:
            ws.append([value if value is not None else '' for value in row])
        if detail_headers:
            detail_ws = wb.create_sheet('明细流水')
            _write_header(detail_ws, detail_headers, [20] * len(detail_headers))
            for row in details or []:
                detail_ws.append([value if value is not None else '' for value in row])
        return _excel_response(wb, f'{export_name or title}_{_today():%Y%m%d}.xlsx')
    return render(request, 'inventory/report_table.html', {
        'title': title, 'headers': headers, 'rows': rows,
        'totals': totals or [], 'note': note, 'filters': filters or {},
        'detail_headers': detail_headers or [], 'details': details or [],
        'money_columns': money_columns, 'detail_money_columns': detail_money_columns,
    })


@login_required
def period_report(request):
    can_purchase = request.user.can_view_purchase_price()
    can_sales = _can_sales_amount(request.user)
    if not (can_purchase or can_sales):
        messages.error(request, '没有查看进销金额报表的权限')
        return redirect('dashboard')
    start, end = _period(request)
    inbound = _range(InboundOrder.objects.all(), 'inbound_date', start, end)
    sales = _range(OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE),
                   'outbound_date', start, end)
    purchase_total = sum((o.total_amount for o in inbound), ZERO)
    sales_total = sum((o.total_amount for o in sales), ZERO)
    receipts = _range(Receipt.objects.filter(order__outbound_type=OutboundKind.SALE), 'receipt_date', start, end)
    payments = _range(SupplierPayment.objects.all(), 'pay_date', start, end)
    received = receipts.aggregate(v=Sum('amount'))['v'] or ZERO
    supplier_paid = payments.aggregate(v=Sum('amount'))['v'] or ZERO
    rows = []
    if can_purchase:
        direct = list(_range(posted_direct_shipments(), 'event_date', start, end))
        rows.extend([
            ['有效采购入库', inbound.count(), purchase_total, '入库单当前有效明细金额'],
            ['有效采购直发', len(direct), sum((extended_amount(m.quantity, m.line.unit_price) for m in direct), ZERO), '实际直发，不计入仓库出入库'],
            ['供应商付款', payments.count(), supplier_paid, '按实际付款日期'],
        ])
    if can_sales:
        rows.extend([
            ['销售送货', sales.count(), sales_total, '按销售送货单金额；不含项目合同金额'],
            ['销售收款', receipts.count(), received, '按实际收款日期'],
        ])
    return _report(request, '时段报表', ['业务', '单据/笔数', '金额（元）', '统计口径'], rows,
                   note='删除或作废的单据不计入；入库/销售金额是单据金额，收付款是现金流水，不可互相相加作为利润。',
                   export_name='时段报表', money_columns=(2,),
                   filters={'from': request.GET.get('from', ''), 'to': request.GET.get('to', '')})


@login_required
def company_cashflow_report(request):
    """Company-wide operational cash flow, with optional finance-register entries."""
    user = request.user
    can_purchase = user.can_view_purchase_price() or user.is_finance_role
    can_sales = _can_sales_amount(user) or user.is_finance_role
    if not (can_purchase or can_sales):
        messages.error(request, '没有查看公司经营收支的权限')
        return redirect('dashboard')

    can_include_finance = user.is_finance_role
    include_finance = request.GET.get('include_finance') == '1'
    if include_finance and not can_include_finance:
        messages.warning(request, '只有管理员或财务人员可以合并财务登记')
        include_finance = False

    scope = request.GET.get('scope', 'month')
    if scope not in {'year', 'month', 'day', 'range'}:
        scope = 'month'
    anchor = parse_date(request.GET.get('date', '')) or _today()
    if not 1900 <= anchor.year <= 2100:
        anchor = _today()

    if scope == 'year':
        start, end = date(anchor.year, 1, 1), date(anchor.year, 12, 31)
        buckets = [(date(anchor.year, month, 1), date(anchor.year, month,
                    calendar.monthrange(anchor.year, month)[1]),
                    f'{anchor.year}-{month:02d}') for month in range(1, 13)]
        period_label = f'{anchor.year} 年'
    elif scope == 'month':
        start = anchor.replace(day=1)
        end = anchor.replace(day=calendar.monthrange(anchor.year, anchor.month)[1])
        buckets = [(date(anchor.year, anchor.month, day),
                    date(anchor.year, anchor.month, day),
                    f'{anchor.year}-{anchor.month:02d}-{day:02d}')
                   for day in range(1, end.day + 1)]
        period_label = f'{anchor.year}-{anchor.month:02d}'
    elif scope == 'day':
        start = end = anchor
        buckets = [(start, end, start.isoformat())]
        period_label = start.isoformat()
    else:
        start = parse_date(request.GET.get('from', ''))
        end = parse_date(request.GET.get('to', ''))
        if start and end and start > end:
            start, end = end, start
        if not start and not end:
            start = end = anchor
        elif not start:
            start = end
        elif not end:
            end = start
        buckets = [(start, end, f'{start.isoformat()} 至 {end.isoformat()}')]
        period_label = buckets[0][2]

    headers = ['统计期间']
    if can_purchase:
        headers.extend(['采购入库单数', '采购入库额', '供应商付款笔数', '供应商实际付款'])
    if can_sales:
        headers.extend(['销售送货单数', '订单送货金额', '客户收款笔数', '客户实际收款',
                        '历史履约回款笔数', '历史履约实际回款'])
    if include_finance:
        headers.extend(['财务登记收入笔数', '财务登记收入',
                        '财务登记支出笔数', '财务登记支出'])
    show_net = can_purchase and can_sales
    if show_net:
        headers.append('综合现金净流入（含财务登记）' if include_finance
                       else '业务现金净流入')

    stats = {label: {'purchase_count': 0, 'purchase': ZERO,
                     'payment_count': 0, 'paid': ZERO,
                     'sales_count': 0, 'sales': ZERO,
                     'receipt_count': 0, 'received': ZERO,
                     'project_receipt_count': 0, 'project_received': ZERO,
                     'finance_income_count': 0, 'finance_income': ZERO,
                     'finance_expense_count': 0, 'finance_expense': ZERO}
             for _, _, label in buckets}

    def bucket_for(value):
        for bucket_start, bucket_end, label in buckets:
            if bucket_start <= value <= bucket_end:
                return stats[label]
        return None

    detail_headers = ['日期', '业务类型', '单据编号', '往来单位', '物料或产品名称 / 事项', '规格',
                      '数量', '单位']
    if can_purchase:
        detail_headers.append('采购单价')
    if can_sales:
        detail_headers.append('销售单价')
    detail_headers.extend(['金额（元）', '说明'])
    details = []

    def detail_row(event_date, kind, number, party, description, quantity='',
                   unit='', purchase_price=None, sales_price=None, amount=None,
                   note='', *, specification=''):
        row = [event_date, kind, number, party, description, specification, quantity, unit]
        if can_purchase:
            row.append(purchase_price if can_purchase else '')
        if can_sales:
            row.append(sales_price if can_sales else '')
        row.extend([amount, note])
        details.append(row)

    if can_purchase:
        orders = _range(InboundOrder.objects.select_related('supplier')
                        .prefetch_related('lines__item'),
                        'inbound_date', start, end)
        for order in orders:
            lines = list(order.lines.all())
            bucket = bucket_for(order.inbound_date)
            if bucket is not None:
                bucket['purchase_count'] += 1
                bucket['purchase'] += sum(
                    (line.amount for line in lines if line.amount is not None), ZERO)
            if lines:
                for line in lines:
                    detail_row(order.inbound_date, '采购入库', order.order_no,
                               order.supplier.name if order.supplier else '',
                               f'{line.item.code} {line.item.name}',
                               line.quantity, line.item.unit,
                               purchase_price=line.unit_price,
                               amount=line.amount, note=line.remark, specification=line.item.material_specification)
            else:
                detail_row(order.inbound_date, '采购入库', order.order_no,
                           order.supplier.name if order.supplier else '',
                           '无物料明细', amount=ZERO, note=order.note)
        for move in _range(posted_direct_shipments(), 'event_date', start, end):
            line = move.line
            total = extended_amount(move.quantity, line.unit_price)
            bucket = bucket_for(move.event_date)
            if bucket is not None:
                bucket['purchase_count'] += 1
                bucket['purchase'] += total
            detail_row(move.event_date, '采购直发', line.order.order_no, line.order.supplier.name,
                       f'{line.item.code} {line.item.name}', move.quantity, line.unit,
                       purchase_price=line.unit_price, amount=total, note=move.note,
                       specification=line.material_specification)
        for payment in _range(SupplierPayment.objects.select_related(
                'order__supplier', 'purchase_order__supplier'), 'pay_date', start, end):
            bucket = bucket_for(payment.pay_date)
            if bucket is not None:
                bucket['payment_count'] += 1
                bucket['paid'] += payment.amount
                parent = payment.purchase_order or payment.order
                detail_row(payment.pay_date, '供应商付款', parent.order_no,
                           parent.supplier.name if parent.supplier else '',
                           payment.method or '付款', amount=-payment.amount,
                           note=payment.note)

    if can_sales:
        orders = _range(OutboundOrder.objects.filter(
            outbound_type=OutboundKind.SALE).select_related('customer')
            .prefetch_related('lines__item'),
            'outbound_date', start, end)
        for order in orders:
            lines = list(order.lines.all())
            bucket = bucket_for(order.outbound_date)
            if bucket is not None:
                bucket['sales_count'] += 1
                bucket['sales'] += (
                    sum((line.amount for line in lines
                         if line.amount is not None), ZERO)
                    - (order.discount or ZERO))
            if lines:
                for line in lines:
                    detail_row(order.outbound_date, '销售送货',
                               order.delivery_no or order.order_no,
                               order.customer.name if order.customer else '',
                               f'{line.item.code} {line.item.name}',
                               line.quantity, line.item.unit,
                               sales_price=line.unit_price, amount=line.amount,
                               note=line.remark, specification=line.item.material_specification)
            else:
                detail_row(order.outbound_date, '销售送货',
                           order.delivery_no or order.order_no,
                           order.customer.name if order.customer else '',
                           '无产品明细', amount=ZERO)
            if order.discount:
                detail_row(order.outbound_date, '销售折让',
                           order.delivery_no or order.order_no,
                           order.customer.name if order.customer else '',
                           '订单折扣/优惠', amount=-order.discount)
        receipts = _range(Receipt.objects.filter(
            order__outbound_type=OutboundKind.SALE).select_related(
                'order', 'order__customer'), 'receipt_date', start, end)
        for receipt in receipts:
            bucket = bucket_for(receipt.receipt_date)
            if bucket is not None:
                bucket['receipt_count'] += 1
                bucket['received'] += receipt.amount
                detail_row(receipt.receipt_date, '客户收款',
                           receipt.order.delivery_no or receipt.order.order_no,
                           receipt.order.customer.name if receipt.order.customer else '',
                           receipt.method or '收款', amount=receipt.amount,
                           note=receipt.note)
        for receipt in _range(ProjectReceipt.objects.select_related('project'),
                              'receipt_date', start, end):
            bucket = bucket_for(receipt.receipt_date)
            if bucket is not None:
                bucket['project_receipt_count'] += 1
                bucket['project_received'] += receipt.amount
                detail_row(receipt.receipt_date, '历史履约回款',
                           receipt.project.code, receipt.project.customer.name
                           if receipt.project.customer else '',
                           receipt.project.name, amount=receipt.amount,
                           note=f'{receipt.method} {receipt.note}'.strip())

    if include_finance:
        entries = _range(
            FinanceEntry.objects.filter(kind__in=(EntryKind.INCOME, EntryKind.EXPENSE))
            .select_related('account', 'operator'), 'date', start, end)
        for entry in entries:
            bucket = bucket_for(entry.date)
            if bucket is None:
                continue
            is_income = entry.kind == EntryKind.INCOME
            amount_key = 'finance_income' if is_income else 'finance_expense'
            count_key = 'finance_income_count' if is_income else 'finance_expense_count'
            bucket[count_key] += 1
            bucket[amount_key] += entry.amount
            note_parts = [
                f'用途：{entry.purpose}' if entry.purpose else '',
                f'项目：{entry.project}' if entry.project else '',
                f'经办人：{entry.operator_name}' if entry.operator_name else '',
            ]
            detail_row(
                entry.date,
                '财务登记收入' if is_income else '财务登记支出',
                entry.voucher_no,
                entry.account.name if entry.account else '未指定账户',
                entry.summary,
                amount=entry.amount if is_income else -entry.amount,
                note='；'.join(part for part in note_parts if part),
            )

    details.sort(key=lambda row: (row[0], row[2]), reverse=True)

    rows = []
    totals = ['合计']
    total_stats = {key: sum((value[key] for value in stats.values()), ZERO)
                   for key in ('purchase', 'paid', 'sales', 'received',
                               'project_received', 'finance_income',
                               'finance_expense')}
    total_stats.update({key: sum(value[key] for value in stats.values())
                        for key in ('purchase_count', 'payment_count',
                                    'sales_count', 'receipt_count',
                                    'project_receipt_count',
                                    'finance_income_count',
                                    'finance_expense_count')})
    for _, _, label in buckets:
        value = stats[label]
        row = [label]
        if can_purchase:
            row.extend([value['purchase_count'], value['purchase'],
                        value['payment_count'], value['paid']])
        if can_sales:
            row.extend([value['sales_count'], value['sales'],
                        value['receipt_count'], value['received'],
                        value['project_receipt_count'], value['project_received']])
        if include_finance:
            row.extend([value['finance_income_count'], value['finance_income'],
                        value['finance_expense_count'], value['finance_expense']])
        if show_net:
            cash_in = value['received'] + value['project_received']
            cash_out = value['paid']
            if include_finance:
                cash_in += value['finance_income']
                cash_out += value['finance_expense']
            row.append(cash_in - cash_out)
        rows.append(row)
    if can_purchase:
        totals.extend([total_stats['purchase_count'], total_stats['purchase'],
                       total_stats['payment_count'], total_stats['paid']])
    if can_sales:
        totals.extend([total_stats['sales_count'], total_stats['sales'],
                       total_stats['receipt_count'], total_stats['received'],
                       total_stats['project_receipt_count'], total_stats['project_received']])
    if include_finance:
        totals.extend([total_stats['finance_income_count'], total_stats['finance_income'],
                       total_stats['finance_expense_count'], total_stats['finance_expense']])
    if show_net:
        cash_in = total_stats['received'] + total_stats['project_received']
        cash_out = total_stats['paid']
        if include_finance:
            cash_in += total_stats['finance_income']
            cash_out += total_stats['finance_expense']
        totals.append(cash_in - cash_out)

    note = ('采购按入库日期、供应商付款按实际付款日期；销售订单按送货日期、'
            '回款按实际收款日期。订单金额不是现金收付；入库额与实际付款分开列示。'
            '历史履约回款单列，不与销售送货收款合并。')
    if include_finance:
        note += ('已合并财务登记收入与支出，期初余额不计入；财务登记与业务付款/收款'
                 '没有自动勾稽，若同一笔重复登记会重复统计，请核对明细。')
    else:
        note += '未合并财务登记；勾选下方选项可纳入工资、水电、报销等财务登记。'
    note += '现金净流入不等同会计利润。'

    filters = {'scope': scope, 'date': anchor.isoformat(),
               'from': request.GET.get('from', ''),
               'to': request.GET.get('to', ''),
               'period_label': period_label}
    if can_include_finance:
        filters['include_finance'] = include_finance
    return _report(request, '公司经营收支', headers, rows, totals=totals,
                   note=note, export_name='公司经营收支',
                   detail_headers=detail_headers, details=details,
                   money_columns=tuple(i for i, label in enumerate(headers) if i and not label.endswith('数')),
                   detail_money_columns=tuple(range(8, len(detail_headers) - 1)),
                   filters=filters)


@login_required
def annual_summary(request):
    can_purchase = request.user.can_view_purchase_price()
    can_sales = _can_sales_amount(request.user)
    if not (can_purchase or can_sales):
        messages.error(request, '没有查看年度金额报表的权限')
        return redirect('dashboard')
    start, end = _period(request, default_year=True)
    monthly = defaultdict(lambda: {'purchase': ZERO, 'sales': ZERO, 'received': ZERO, 'paid': ZERO})
    for order in _range(InboundOrder.objects.prefetch_related('lines'), 'inbound_date', start, end):
        monthly[order.inbound_date.month]['purchase'] += order.total_amount
    if can_purchase:
        for move in _range(posted_direct_shipments(), 'event_date', start, end):
            monthly[move.event_date.month]['purchase'] += extended_amount(move.quantity, move.line.unit_price)
    for order in _range(OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE).prefetch_related('lines'), 'outbound_date', start, end):
        monthly[order.outbound_date.month]['sales'] += order.total_amount
    for receipt in _range(Receipt.objects.filter(order__outbound_type=OutboundKind.SALE), 'receipt_date', start, end):
        monthly[receipt.receipt_date.month]['received'] += receipt.amount
    for payment in _range(SupplierPayment.objects.all(), 'pay_date', start, end):
        monthly[payment.pay_date.month]['paid'] += payment.amount
    rows = []
    for month in range(1, 13):
        m = monthly[month]
        rows.append([f'{start.year}-{month:02d}',
                     m['purchase'] if can_purchase else '-',
                     m['paid'] if can_purchase else '-',
                     m['sales'] if can_sales else '-',
                     m['received'] if can_sales else '-',
                     (m['received'] - m['paid']) if can_purchase and can_sales else '-'])
    totals = ['年度合计'] + [sum((monthly[m][key] for m in range(1, 13)), ZERO)
                            for key in ('purchase', 'paid', 'sales', 'received')]
    totals.append(totals[4] - totals[2])
    if not can_purchase:
        totals[1] = totals[2] = '-'
    if not can_sales:
        totals[3] = totals[4] = '-'
    if not (can_purchase and can_sales):
        totals[5] = '-'
    return _report(request, '年度汇总', ['月份', '采购入库额', '供应商已付款', '销售额', '销售已收款', '送货收款-供应商付款'], rows,
                   money_columns=(1, 2, 3, 4, 5),
                   totals=totals, note='采购/销售按单据日期归月，供应商付款/销售收款按实际流水日期归月；最后一列是现金流入减流出，不等同于当月应收余额。项目合同/项目回款不纳入，避免与送货业务混算。',
                   export_name='年度汇总', filters={'year': start.year})


@login_required
def stocktake_report(request):
    start, end = _period(request)
    ledgers = StockLedger.objects.select_related('item', 'operator').filter(
        ledger_type__in=[LedgerType.ADJUST, LedgerType.INBOUND_FIX]).order_by('-created_at', '-id')
    if start:
        ledgers = ledgers.filter(created_at__date__gte=start)
    if end:
        ledgers = ledgers.filter(created_at__date__lte=end)
    keyword = request.GET.get('q', '').strip()
    if keyword:
        from django.db.models import Q
        ledgers = ledgers.filter(Q(item__name__icontains=keyword) | Q(item__code__icontains=keyword) | Q(ref_no__icontains=keyword) | Q(note__icontains=keyword))
    rows = [[l.created_at.strftime('%Y-%m-%d %H:%M'), l.item.code, l.item.name, l.item.material_specification,
             l.get_ledger_type_display(), l.change_qty, l.balance_after, l.ref_no,
             l.operator.get_full_name() or l.operator.username if l.operator else '', l.note]
            for l in ledgers]
    if request.GET.get('export') == 'xlsx':
        return _report(request, '盘点报表', ['时间', '编码', '物料名称', '物料规格', '类型', '调整数量', '调整后库存', '关联单号', '操作人', '说明'], rows, export_name='盘点报表')
    return _report(request, '盘点报表', ['时间', '编码', '物料名称', '物料规格', '类型', '调整数量', '调整后库存', '关联单号', '操作人', '说明'], rows,
                   note='这里只列人工盘点/更正流水，不包含普通采购入库和领料出库。库存余额以库存台账为准。', export_name='盘点报表',
                   filters={'from': request.GET.get('from', ''), 'to': request.GET.get('to', ''), 'q': keyword})


@login_required
def receivable_report(request):
    if not _can_sales_amount(request.user):
        messages.error(request, '没有查看客户应收金额的权限')
        from django.shortcuts import redirect
        return redirect('dashboard')
    start, end = _period(request)
    orders = _range(OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE), 'outbound_date', start, end)
    keyword = request.GET.get('q', '').strip()
    if keyword:
        from django.db.models import Q
        orders = orders.filter(Q(customer__name__icontains=keyword) | Q(delivery_no__icontains=keyword) | Q(order_no__icontains=keyword))
    groups = defaultdict(lambda: {'name': '', 'count': 0, 'sales': ZERO, 'received': ZERO, 'unpaid': ZERO})
    for order in orders.select_related('customer'):
        key = order.customer_id or 0
        row = groups[key]
        row['name'] = order.customer.name if order.customer else '未关联客户'
        row['count'] += 1
        row['sales'] += order.total_amount
        row['received'] += order.received_amount or ZERO
        row['unpaid'] += order.unpaid_amount
    rows = [[x['name'], x['count'], x['sales'], x['received'], x['unpaid']] for x in groups.values()]
    rows.sort(key=lambda r: r[-1], reverse=True)
    return _report(request, '应收统计 / 客户对账', ['客户', '送货单数', '销售金额', '已收金额', '未收金额'], rows,
                   money_columns=(2, 3, 4),
                   totals=['合计', sum(r[1] for r in rows)] + [sum((r[i] for r in rows), ZERO) for i in (2, 3, 4)],
                   note='仅统计销售送货单及其收款流水；历史合同回款另见历史履约收款，不重复并入。', export_name='客户应收',
                   filters={'from': request.GET.get('from', ''), 'to': request.GET.get('to', ''), 'q': keyword})


@login_required
def sales_profit_report(request):
    if not _can_sales_amount(request.user):
        messages.error(request, '没有查看销售金额的权限')
        from django.shortcuts import redirect
        return redirect('dashboard')
    start, end = _period(request)
    orders = _range(OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE).prefetch_related('lines__item').select_related('customer'), 'outbound_date', start, end)
    rows, sales_total, cost_total, missing = [], ZERO, ZERO, ZERO
    for order in orders:
        order_sale, order_cost, unknown = ZERO, ZERO, ZERO
        for line in order.lines.all():
            amount = line.amount or ZERO
            order_sale += amount
            cost = weighted_purchase_price(line.item_id, order.outbound_date)
            if cost is None:
                unknown += line.quantity
            else:
                order_cost += cost * line.quantity
        order_sale -= order.discount or ZERO
        sales_total += order_sale
        cost_total += order_cost
        missing += unknown
        rows.append([order.outbound_date, order.delivery_no or order.order_no,
                     order.customer.name if order.customer else '', order_sale,
                     order_cost if not unknown else f'{order_cost}（部分缺成本）',
                     (order_sale - order_cost) if not unknown else '无法完整计算', unknown])
    complete_margin = sales_total - cost_total if missing == 0 else '无法完整计算'
    return _report(request, '销售利润（毛利估算）', ['日期', '送货单号', '客户', '销售额', '估算成本', '估算毛利', '缺成本数量'], rows,
                   money_columns=(3, 4, 5),
                   totals=['合计', '', '', sales_total, cost_total, complete_margin, missing],
                   note='估算成本按送货日前有价格的入库明细加权均价计算，不是财务净利润；历史销售未保存成本快照，缺少采购价的数量已单列。',
                   export_name='销售毛利', filters={'from': request.GET.get('from', ''), 'to': request.GET.get('to', '')})


@login_required
def invoice_report(request):
    if not request.user.can_view_sales_amount():
        messages.error(request, '没有查看销项发票的权限')
        return redirect('dashboard')
    invoices = ProjectInvoice.objects.select_related('project', 'project__customer')
    start, end = _period(request)
    invoices = _range(invoices, 'invoice_date', start, end)
    keyword = request.GET.get('q', '').strip()
    if keyword:
        from django.db.models import Q
        invoices = invoices.filter(Q(invoice_no__icontains=keyword) | Q(project__code__icontains=keyword) | Q(project__name__icontains=keyword) | Q(project__customer__name__icontains=keyword))
    if request.GET.get('export') == 'xlsx':
        rows = [[i.invoice_date, i.invoice_no, i.project.customer.name if i.project.customer else '', i.project.code, i.project.name, i.invoice_type, i.amount, i.note] for i in invoices]
        return _report(request, '销项发票', ['开票日期', '发票号码', '客户', '项目编号', '项目名称', '发票类型', '金额', '备注'], rows, export_name='销项发票')
    return render(request, 'inventory/outgoing_invoice_report.html', {
        'invoices': invoices, 'date_from': request.GET.get('from', ''),
        'date_to': request.GET.get('to', ''), 'keyword': keyword,
    })


@login_required
def supplier_invoice_list(request):
    if not (request.user.can_view_purchase_price() or request.user.is_finance_role):
        messages.error(request, '没有查看进项发票的权限')
        return redirect('dashboard')
    invoices = SupplierInvoice.objects.select_related('supplier', 'inbound_order')
    start, end = _period(request)
    invoices = _range(invoices, 'invoice_date', start, end)
    keyword = request.GET.get('q', '').strip()
    if keyword:
        from django.db.models import Q
        invoices = invoices.filter(Q(supplier__name__icontains=keyword) | Q(invoice_no__icontains=keyword) | Q(inbound_order__order_no__icontains=keyword))
    if request.GET.get('export') == 'xlsx':
        rows = [[i.invoice_date, i.supplier.name, i.invoice_no, i.invoice_type,
                 i.inbound_order.order_no if i.inbound_order else '', i.amount,
                 i.tax_amount, i.note] for i in invoices]
        return _report(request, '进项发票',
                       ['开票日期', '供应商', '发票号码', '发票类型', '关联入库单', '价税合计', '税额', '备注'],
                       rows, export_name='进项发票')
    if request.method == 'POST':
        if not request.user.is_finance_role:
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied
        form = SupplierInvoiceForm(request.POST)
        if form.is_valid():
            invoice = form.save(commit=False)
            invoice.operator = request.user
            invoice.save()
            messages.success(request, '进项发票已登记；该登记不改变库存和应付金额')
            return redirect('supplier_invoice_list')
    else:
        form = SupplierInvoiceForm()
    return render(request, 'inventory/supplier_invoice_list.html', {
        'invoices': invoices, 'form': form, 'keyword': keyword,
        'date_from': request.GET.get('from', ''), 'date_to': request.GET.get('to', ''),
    })


@login_required
def supplier_invoice_edit(request, pk):
    if not request.user.is_finance_role:
        messages.error(request, '没有编辑进项发票的权限')
        return redirect('dashboard')
    invoice = get_object_or_404(SupplierInvoice, pk=pk, purchase_order__isnull=True,
                                inbound_order__purchase_movement__isnull=True)
    form = SupplierInvoiceForm(request.POST or None, instance=invoice)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, '进项发票已更新；库存和应付未改变')
        return redirect('supplier_invoice_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': '编辑进项发票', 'back': 'supplier_invoice_list'})


@login_required
@require_POST
def supplier_invoice_delete(request, pk):
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除进项发票')
        return redirect('supplier_invoice_list')
    get_object_or_404(SupplierInvoice, pk=pk, purchase_order__isnull=True,
                      inbound_order__purchase_movement__isnull=True).delete()
    messages.success(request, '进项发票已删除；库存和应付未改变')
    return redirect('supplier_invoice_list')
