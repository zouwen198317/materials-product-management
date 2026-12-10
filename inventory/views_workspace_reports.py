from collections import defaultdict
from decimal import Decimal
from io import BytesIO
from subprocess import SubprocessError, run

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.http import urlencode
from django.views.decorators.http import require_safe
from openpyxl import Workbook

from accounts.departments import can_count_incoming, can_use_dispatch_tools
from . import models as m
from .customer_statement import HEADERS, month_end, statement_rows, statement_workbook
from .product_shipping import FORMAL_ORDER_STATES, formal_sales_lines
from .purchase_services import purchase_read
from .views import _today


class ReportFilter(forms.Form):
    q = forms.CharField(label='关键词', required=False, max_length=80)
    start = forms.DateField(label='开始日期', required=False, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    end = forms.DateField(label='结束日期', required=False, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    month = forms.DateField(label='对账月份', input_formats=['%Y-%m'], widget=forms.DateInput(attrs={'type': 'month'}, format='%Y-%m'))

    def __init__(self, data, monthly=False):
        super().__init__(data)
        for field in (('start', 'end') if monthly else ('month',)):
            self.fields.pop(field)

    def clean(self):
        data = super().clean()
        if data.get('start') and data.get('end') and data['start'] > data['end']:
            self.add_error('end', '结束日期不能早于开始日期。')
        return data


def date_range(qs, field, data):
    for key, suffix in (('start', 'gte'), ('end', 'lte')):
        if data.get(key):
            qs = qs.filter(**{f'{field}__{suffix}': data[key]})
    if data.get('month'):
        qs = qs.filter(**{f'{field}__year': data['month'].year, f'{field}__month': data['month'].month})
    return qs


def match(qs, keyword, *fields):
    if not keyword:
        return qs
    query = Q()
    for name in fields:
        query |= Q(**{f'{name}__icontains': keyword})
    return qs.filter(query)


def report(request, title, headers, rows, form, *, note='', totals=(), monthly_link=False):
    # A row is a list of cell values plus its source document URL, if applicable.
    query = request.GET.copy()
    for key in ('fmt', 'page'):
        query.pop(key, None)
    mode = request.GET.get('fmt') if not form.errors else ''
    if mode == 'xlsx':
        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet(title)
        sheet.append(headers)
        for values, _ in rows:
            sheet.append(['\'' + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@')) else value for value in values])
        for label, value in totals:
            sheet.append([label, value])
        file = BytesIO()
        workbook.save(file)
        file.seek(0)
        return FileResponse(file, as_attachment=True, filename=title + '.xlsx',
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    page = None if mode == 'print' else Paginator(rows, 60).get_page(request.GET.get('page'))
    return render(request, 'inventory/workspace_report.html', dict(title=title, headers=headers, form=form,
        rows=page.object_list if page is not None else rows, page=page, query=query.urlencode(),
        note=note, totals=totals, printing=mode == 'print', monthly_link=monthly_link))


def delivery_orders():
    return m.OutboundOrder.objects.filter(outbound_type=m.OutboundKind.SALE, customer__isnull=False).filter(
        Q(purchase_movement__isnull=True) | Q(purchase_movement__state=m.PurchaseMovement.State.POSTED))


@login_required
def incoming_count(request):
    if not can_count_incoming(request.user):
        raise PermissionDenied
    form = ReportFilter(request.GET)
    rows = []
    if form.is_valid():
        data = form.cleaned_data
        source = m.InboundLine.objects.exclude(order__supplier=None).filter(
            Q(order__purchase_movement__isnull=True) | Q(order__purchase_movement__state=m.PurchaseMovement.State.POSTED))
        source = match(date_range(source, 'order__inbound_date', data), data['q'], 'order__order_no',
                       'order__purchase_no', 'order__receipt_no', 'order__supplier__name', 'item__code', 'item__name', 'item__model_no', 'item__size_spec', 'item__spec')
        for line in source.select_related('order__supplier', 'item').order_by('-order__inbound_date', '-order_id', 'pk').iterator():
            order = line.order
            rows.append(((order.order_no, order.inbound_date, order.receipt_no, str(order.supplier),
                          line.item.code, line.item.name, line.item.material_specification, line.item.unit, line.quantity, ''),
                         reverse('inbound_detail', args=[order.pk])))
    return report(request, '来料清点', ('入库单号', '入库日期', '供应商送货单', '供应商', '原料编码', '原料名称', '原料规格',
                  '单位', '入库数量', '实点数量'), rows, form, note='列出已登记的供应商入库明细；实点栏留空供现场填写。')


@login_required
def delivery_report(request, scope):
    monthly = scope == 'monthly'
    account = scope in ('reconcile', 'monthly')
    can_amount = request.user.can_view_sales_amount() or request.user.is_finance_role
    if (account and not can_amount) or (not account and not can_use_dispatch_tools(request.user)):
        raise PermissionDenied
    params = request.GET.copy()
    if monthly and 'month' not in params:
        params['month'] = _today().strftime('%Y-%m')
    form = ReportFilter(params, monthly=monthly)
    rows, totals = [], []
    title = {'details': '客户送货明细', 'reconcile': '客户送货对账', 'monthly': '客户月度对账'}[scope]
    if account:
        headers = ('客户', '月份', '送货单数', '应收（人民币）', '累计已收', '未收', '缺价单数') if monthly else (
            '送货单号', '发货日期', '客户', '客户订单号', '应收（人民币）', '累计已收', '未收')
    else:
        headers = ('送货单号', '发货日期', '客户', '客户订单号', '用途', '签收', '产品编码', '产品名称', '产品规格', '单位', '数量')
    if form.is_valid():
        data = form.cleaned_data
        orders = match(date_range(delivery_orders(), 'outbound_date', data), data['q'], 'delivery_no',
                       'order_no', 'sales_order_no', 'customer__name')
        grouped = defaultdict(lambda: [0, Decimal('0.00'), Decimal('0.00'), Decimal('0.00'), 0])
        for order in orders.select_related('customer', 'purchase_movement').prefetch_related('lines__item').iterator(chunk_size=200):
            lines = list(order.lines.all())
            movement = getattr(order, 'purchase_movement', None)
            link = reverse('delivery_detail', args=[order.pk]) if not movement or can_amount or purchase_read(request.user) else ''
            base = (order.delivery_no or order.order_no, order.outbound_date, str(order.customer), order.sales_order_no)
            if not account:
                shipped = (movement or order).signed_at
                for line in lines:
                    rows.append(((*base, '送样' if order.is_sample else '正式发货', '已签收' if shipped else '待签收',
                                  line.item.code, line.item.name, line.item.material_specification, line.item.unit, line.quantity), link))
                continue
            received = order.received_amount or Decimal('0.00')
            amount = balance = None
            if lines and all(line.unit_price is not None for line in lines):
                amount = (sum(line.quantity * line.unit_price for line in lines) - order.discount).quantize(Decimal('0.01'))
                balance = amount - received
            key = (str(order.customer), order.customer_id)
            group = grouped[key]
            group[0] += 1
            group[2] += received
            if amount is not None:
                group[1] += amount
                group[3] += balance
            else:
                group[4] += 1
            if not monthly:
                rows.append(((*base, amount, received, balance), link))
        if monthly:
            for (name, customer_id), values in sorted(grouped.items()):
                month_value = data['month'].strftime('%Y-%m')
                url = reverse('customer_statement', args=[customer_id]) + '?' + urlencode({'month': month_value})
                rows.append(((name, month_value, *values), url))
        if grouped:
            totals = tuple((label, sum(values[idx] for values in grouped.values())) for idx, label in
                           ((0, '送货单数'), (1, '已定价应收'), (2, '累计已收'), (3, '已定价未收'), (4, '缺价单数')))
    return report(request, title, headers, rows, form, totals=totals, monthly_link=scope == 'reconcile',
                  note='按发货日期筛选，累计已收为所选送货单当前回款；缺价单不计入应收和未收。' if account else '')


@login_required
@require_safe
def customer_statement(request, customer_id):
    if not (request.user.can_view_sales_amount() or request.user.is_finance_role):
        raise PermissionDenied
    customer = get_object_or_404(m.Customer, pk=customer_id)
    form = ReportFilter({'month': request.GET.get('month', _today().strftime('%Y-%m'))}, monthly=True)
    rows, missing, total = [], 0, Decimal('0.00')
    month = None
    if form.is_valid():
        month = form.cleaned_data['month']
        shipments = list(delivery_orders().filter(customer=customer, outbound_date__range=(month, month_end(month)))
                         .prefetch_related('lines__item').order_by('outbound_date', 'pk'))
        rows, missing = statement_rows(customer, shipments)
        total = sum((row[11] for row in rows if row[11] is not None), total)
        fmt = request.GET.get('fmt')
        if fmt in ('xlsx', 'print'):
            workbook = statement_workbook(customer, month, rows)
            filename = f'{customer.name}_{month:%Y-%m}_对账单'
            if fmt == 'print':
                from .purchase_contract import ContractPrintError, workbook_to_pdf
                try:
                    pdf = workbook_to_pdf(workbook)
                except ContractPrintError:
                    return HttpResponse('打印转换暂不可用，请使用导出的 Excel 打印。', status=503)
                response = FileResponse(BytesIO(pdf), filename=filename + '.pdf', content_type='application/pdf')
                response['X-Content-Type-Options'] = 'nosniff'
            else:
                response = FileResponse(workbook, as_attachment=True, filename=filename + '.xlsx',
                                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            add_never_cache_headers(response)
            return response
    page = Paginator(rows, 60).get_page(request.GET.get('page'))
    return render(request, 'inventory/customer_statement.html', {'customer': customer, 'form': form, 'month': month,
                  'month_query': month.strftime('%Y-%m') if month else '', 'headers': HEADERS, 'page': page,
                  'total': total, 'missing': missing})


@login_required
def overdue_delivery(request):
    if not can_use_dispatch_tools(request.user):
        raise PermissionDenied
    form = ReportFilter(request.GET)
    rows = []
    if form.is_valid():
        data = form.cleaned_data
        today = _today()
        orders = match(m.CustomerOrder.objects.filter(status__in=FORMAL_ORDER_STATES), data['q'],
                       'order_no', 'customer__name', 'customer_po_no')
        for order in orders.select_related('customer').prefetch_related('lines__product', 'production_schedules').iterator(chunk_size=200):
            due_by_product = {}
            for schedule in order.production_schedules.all():
                if schedule.status != m.ScheduleStatus.CANCELLED:
                    former = due_by_product.get(schedule.product_id, schedule.delivery_date)
                    due_by_product[schedule.product_id] = min(former, schedule.delivery_date)
            batches = {}
            for line in order.lines.all():
                due = line.confirmed_delivery or order.delivery_due_date or due_by_product.get(line.product_id)
                key = (line.product_id, due)
                batches[key] = (line.product, batches.get(key, (None, Decimal('0')))[1] + line.quantity)
            if not any(due and due < today for _, due in batches):
                continue
            shipped = defaultdict(Decimal)
            for pid, quantity in formal_sales_lines().filter(order__sales_order_no=order.order_no,
                    order__customer_id=order.customer_id).values_list('item_id', 'quantity'):
                shipped[pid] += quantity
            # Dispatch links to order/product, not PO line. Allocate once to earliest buckets.
            for (pid, due), (product, qty) in sorted(batches.items(), key=lambda entry: (entry[0][1] is None, entry[0][1])):
                fulfilled = min(qty, shipped[pid])
                shipped[pid] -= fulfilled
                if (qty > fulfilled and due and due < today and
                        (not data['start'] or due >= data['start']) and (not data['end'] or due <= data['end'])):
                    rows.append(((order.order_no, str(order.customer), product.code, product.name, product.material_specification, product.unit,
                                  due, qty, fulfilled, qty - fulfilled, (today - due).days),
                                 reverse('customer_order_detail', args=[order.pk])))
        rows.sort(key=lambda row: (row[0][6], row[0][0], row[0][2]))
    return report(request, '延期未交报表', ('客户订单号', '客户', '成品编码', '产品名称', '产品规格', '单位', '交货日期',
                  '订单数量', '已发数量', '未交数量', '逾期天数'), rows, form,
                  note='优先按明细确认交期，其次按订单约定交期、成品最早有效排单交期。同一订单同成品的正式发货按最早到期批次抵扣；草稿、无交期、送样和未确认订单不计入。')


class CartonForm(forms.Form):
    delivery_no = forms.CharField(label='送货单号', max_length=64)
    start = forms.IntegerField(label='起始箱号', min_value=1, max_value=9999, initial=1)
    count = forms.IntegerField(label='打印箱数', min_value=1, max_value=100, initial=1)

    def clean_delivery_no(self):
        value = self.cleaned_data['delivery_no']
        orders = list(delivery_orders().filter(Q(delivery_no__iexact=value) | Q(order_no__iexact=value))
                      .select_related('customer')[:2])
        if len(orders) != 1:
            raise forms.ValidationError('请输入唯一、已生效的送货单号。')
        return orders[0]

    def clean(self):
        data = super().clean()
        if data.get('start', 0) + data.get('count', 0) > 10000:
            self.add_error('count', '末箱箱号不能超过 9999。')
        return data


def carton_code(pk, serial):
    return f'JBR-{pk}-{serial:04d}'


@login_required
def carton_labels(request):
    if not can_use_dispatch_tools(request.user):
        raise PermissionDenied
    form = CartonForm(request.GET or None)
    order, labels = None, []
    if form.is_valid():
        order = form.cleaned_data['delivery_no']
        start = form.cleaned_data['start']
        labels = [(serial, carton_code(order.pk, serial), reverse('delivery_carton_barcode', args=[order.pk, serial]))
                  for serial in range(start, start + form.cleaned_data['count'])]
    return render(request, 'inventory/carton_labels.html', dict(form=form, order=order, labels=labels))


@login_required
def carton_barcode(request, pk, serial):
    if not can_use_dispatch_tools(request.user):
        raise PermissionDenied
    if not 1 <= serial <= 9999:
        raise Http404
    order = get_object_or_404(delivery_orders(), pk=pk)
    try:
        result = run(['/usr/bin/zint', '--barcode=20', '--data=' + carton_code(order.pk, serial),
                      '--direct', '--filetype=PNG', '--quietzones'], check=True, capture_output=True, timeout=4)
    except (SubprocessError, OSError):
        return HttpResponse('箱码生成暂时不可用', status=503)
    response = HttpResponse(result.stdout, content_type='image/png')
    response['Cache-Control'] = 'private, max-age=0, must-revalidate'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
