from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET

from .views import _today
from .views_supplier_delivery import PAGE_SIZES, display, parse_delivery_period, source_query, spreadsheet


TITLE = '送货单对账'
COLUMNS = (
    ('supplier', '供应商', 9.4), ('date', '日期', 4.65), ('delivery_no', '送货单', 9.45),
    ('purchase_no', '订单号', 7.3), ('delivered', '数量', 3.7), ('unit', '单位', 3.7),
    ('price', '单价', 3.7), ('rate', '税率', 3.7), ('amount', '金额', 3.7),
    ('code', '物料编码', 5.8), ('name', '名称', 4.65), ('spec', '规格', 34.2), ('note', '备注', 3.7),
)


class ReconcileFilters(forms.Form):
    code = forms.CharField(label='物料编码', required=False, max_length=80)
    supplier_code = forms.CharField(label='供应商编码', required=False, max_length=80)
    dates = forms.CharField(label='日期', required=False, max_length=31,
                            widget=forms.TextInput(attrs={'placeholder': 'YYYY/MM/DD - YYYY/MM/DD'}))

    def clean_dates(self):
        value = self.cleaned_data['dates']
        return parse_delivery_period(value) if value else None


def reconcile_row(record):
    supplier_code, unit, note, rate, original_id, purchase_id, _ = record[-7:]
    row = display(record[:-7], show_prices=True)
    values = row['values']
    price = values['price']
    values.update(supplier_code=supplier_code, date=record[13], unit=unit, note=note,
                  rate=f'{rate.normalize():f}%' if rate is not None else None,
                  amount=(price * values['delivered']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                  if price is not None else None)
    return values, original_id, purchase_id, row['url']


@login_required
@require_GET
def reconcile_report(request):
    if not request.user.can_view_material_cost():
        raise PermissionDenied
    query = request.GET.copy()
    today = _today()
    query.setdefault('dates', f'{today - timedelta(days=7):%Y/%m/%d} - {today:%Y/%m/%d}')
    size = next((n for n in PAGE_SIZES if str(n) == query.get('size')), 10)
    page_no, mode = query.get('page'), query.get('fmt')
    for key in tuple(query):
        if key not in ReconcileFilters.base_fields:
            del query[key]
    form = ReconcileFilters(query)
    records = []
    if form.is_valid():
        data = {**form.cleaned_data, 'period': form.cleaned_data['dates']}
        receipts = source_query(direct=False, data=data, show_prices=True, reconcile=True)
        directs = source_query(direct=True, data=data, show_prices=True, reconcile=True)
        records = receipts.union(directs, all=True).order_by('-report_day', F('report_timestamp').desc(nulls_last=True),
                                                             'report_source', '-report_pk')
        if mode == 'xlsx':
            rows = ({'values': reconcile_row(record)[0]} for record in records.iterator(chunk_size=300))
            return spreadsheet(rows, COLUMNS, title=TITLE)
        if mode == 'print':
            rows = (reconcile_row(record)[0] for record in records.iterator(chunk_size=300))
            return render(request, 'inventory/procurement/supplier_reconcile_print.html', {
                'columns': COLUMNS, 'rows': ([(key, label, values[key]) for key, label, _ in COLUMNS] for values in rows),
                'autoprint': request.GET.get('autoprint') == '1', 'dates': query.get('dates'),
            })
    page = Paginator(records, size).get_page(page_no)
    size_fields = list(query.items())
    query['size'] = str(size)
    params = query.urlencode()
    rows = []
    for record in page:
        values = reconcile_row(record)[0]
        link = reverse('delivery_reconcile_detail', args=record[:2])
        rows.append((f'{link}?{params}&page={page.number}', [(key, label, values[key]) for key, label, _ in COLUMNS]))
    pages = [None if n == page.paginator.ELLIPSIS else n for n in
             page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)]
    return render(request, 'inventory/procurement/supplier_reconcile_report.html', {
        'form': form, 'columns': COLUMNS, 'page': page, 'pages': pages, 'rows': rows,
        'params': params, 'size_fields': size_fields, 'sizes': PAGE_SIZES, 'column_count': len(COLUMNS) + 1,
    })


@login_required
@require_GET
def reconcile_detail(request, source, pk):
    if not request.user.can_view_material_cost():
        raise PermissionDenied
    if source not in ('receipt', 'direct'):
        raise Http404
    record = source_query(direct=source == 'direct', data={}, show_prices=True, reconcile=True, pk=pk).first()
    if record is None:
        raise Http404
    values, original_id, purchase_id, metadata_url = reconcile_row(record)
    back = request.GET.copy()
    for key in tuple(back):
        if key not in (*ReconcileFilters.base_fields, 'size', 'page'):
            del back[key]
    return render(request, 'inventory/procurement/supplier_reconcile_detail.html', {
        'back_url': reverse('delivery_reconcile_report') + ('?' + back.urlencode() if back else ''),
        'original_url': reverse('inbound_detail', args=[original_id]) if source == 'receipt' else '',
        'purchase_url': reverse('purchase_detail', args=[purchase_id]) if purchase_id else '',
        'metadata_url': metadata_url, 'source_label': '原料入库' if source == 'receipt' else '供应商直发',
        'monthly_url': reverse('purchase_monthly_detail', args=[record[-1], values['date'].strftime('%Y-%m')]),
        'fields': [(key, label, values[key]) for key, label, _ in COLUMNS], 'values': values,
    })
