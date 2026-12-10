"""Supplier delivery report: posted receipts and supplier-direct movements only."""
import re
from datetime import date, timedelta
from io import BytesIO
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, When, CharField, DateField, DecimalField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Concat, Greatest, NullIf, Trim, TruncDate
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from accounts.departments import can_view_supplier_delivery
from . import models as m
from .purchase_services import purchase_write
from .table_services import audit
from .views import _today


Kind = m.PurchaseMovement.Kind
State = m.PurchaseMovement.State
PAGE_SIZES = (10, 25, 50, 100)
PRICE_FIELDS = ('price', 'with_tax')
COLUMNS = (('gift', '是否赠品', 4.25), ('supplier', '供应商名称', 8.2), ('purchase_no', '采购订单号', 6.4),
           ('delivery_no', '送货单号', 8.25), ('code', '物料编码', 5.5), ('legacy_code', '旧物料编码', 5.0),
           ('name', '物料名称', 4.45), ('ordered', '订单数量', 4.3), ('delivered', '送货数量', 4.3),
           ('open_qty', '未交数量', 4.4), ('price', '单价', 3.35), ('with_tax', '含税单价', 4.55),
           ('ship_date', '送货时间', 6.55), ('spec', '物料规格', 28.25))
QTY = DecimalField(max_digits=18, decimal_places=3)
META = 'supplier_delivery_data__'


def parse_delivery_period(value):
    dates = re.fullmatch(r'(\d{4}[-/]\d{2}[-/]\d{2})\s*[-–~至]\s*(\d{4}[-/]\d{2}[-/]\d{2})', value)
    if not dates:
        raise forms.ValidationError('请输入起止日期，格式为 YYYY/MM/DD - YYYY/MM/DD。')
    try:
        start, end = (date.fromisoformat(d.replace('/', '-')) for d in dates.groups())
    except ValueError as exc:
        raise forms.ValidationError('日期无效。') from exc
    if end < start:
        raise forms.ValidationError('结束日期不能早于开始日期。')
    return start, end


class DeliveryFilters(forms.Form):
    delivery_no = forms.CharField(label='送货单号', max_length=64, required=False)
    purchase_no = forms.CharField(label='采购订单号', max_length=64, required=False)
    code = forms.CharField(label='物料编码', max_length=80, required=False)
    dates = forms.CharField(label='时间', required=False, max_length=31,
                            widget=forms.TextInput(attrs={'placeholder': 'YYYY/MM/DD - YYYY/MM/DD'}))
    date_field = forms.ChoiceField(label='日期口径', choices=(('sent', '送货时间'), ('bought', '采购日期'), ('recorded', '登记时间')))
    filter_date = forms.ChoiceField(label='是否过滤', choices=(('yes', '是'), ('no', '否')))

    def clean(self):
        data = super().clean()
        if data.get('filter_date') != 'yes':
            return data
        try:
            data['period'] = parse_delivery_period(data.get('dates', ''))
        except forms.ValidationError as exc:
            self.add_error('dates', exc)
        return data


def receipt_rows():
    return m.InboundLine.objects.filter(order__supplier__isnull=False, item__kind=m.ItemKind.PURCHASED).filter(
        Q(order__purchase_movement__isnull=True) | Q(order__purchase_movement__kind=Kind.RECEIVE,
                                                    order__purchase_movement__state=State.POSTED))


def direct_rows():
    return m.PurchaseMovement.objects.filter(kind=Kind.DIRECT, state=State.POSTED, outbound_id__isnull=False,
                                             line__item__kind=m.ItemKind.PURCHASED)


def matching(qs, data):
    if data.get('delivery_no'):
        qs = qs.filter(report_delivery__icontains=data['delivery_no'])
    if data.get('purchase_no'):
        qs = qs.filter(report_purchase__icontains=data['purchase_no'])
    if data.get('code'):
        qs = qs.filter(Q(report_code__icontains=data['code']) | Q(report_legacy__icontains=data['code']))
    if data.get('period'):
        field = {'sent': 'report_day', 'bought': 'report_purchase_day', 'recorded': 'report_recorded_day'}[data.get('date_field', 'sent')]
        qs = qs.filter(**{f'{field}__range': data['period']})
    return qs


def source_query(*, direct, data, show_prices, reconcile=False, pk=None):
    if direct:
        qs = direct_rows()
        item, purchase = 'line__item__', 'line__'
        supplier = 'line__order__supplier__name'
        purchase_number, delivery_number = 'line__order__order_no', 'source_reference'
        source_date, recorded_at = 'event_date', 'confirmed_at'
        base_price = 'line__unit_price'
    else:
        qs = receipt_rows()
        item, purchase = 'item__', 'order__purchase_movement__line__'
        supplier = 'order__supplier__name'
        purchase_number, delivery_number = 'order__purchase_no', 'order__receipt_no'
        source_date, recorded_at = 'order__inbound_date', 'order__created_at'
        base_price = 'unit_price'
    if pk is not None:
        qs = qs.filter(pk=pk)
    if reconcile and data.get('supplier_code'):
        qs = qs.filter(**{supplier.removesuffix('name') + 'code__icontains': data['supplier_code']})
    if reconcile and data.get('supplier_id'):
        qs = qs.filter(**{supplier.removesuffix('name') + 'id': data['supplier_id']})
    purchased_qty = purchase + 'quantity'
    fulfilled = (m.PurchaseMovement.objects.filter(line_id=OuterRef(purchase + 'id'), state=State.POSTED,
                  kind__in=(Kind.RECEIVE, Kind.DIRECT)).order_by().values('line_id').annotate(total=Sum('quantity')).values('total')[:1])
    model, size = (Trim(item + field) for field in ('model_no', 'size_spec'))
    catalog_spec = Case(
        When(Q(**{item + 'size_spec__regex': r'\S'}) & ~Q(**{item + 'model_no': F(item + 'size_spec')}) &
             Q(**{item + 'model_no__regex': r'\S'}), then=Concat(model, Value(' / '), size)),
        default=Coalesce(NullIf(model, Value('')), NullIf(size, Value('')), Trim(item + 'spec')),
        output_field=CharField(),
    )
    annotations = {
        'report_source': Value('direct' if direct else 'receipt', output_field=CharField()),
        'report_pk': F('pk'), 'report_gift': F(META + 'is_gift'), 'report_supplier': F(supplier),
        'report_purchase': F(purchase_number), 'report_delivery': F(delivery_number),
        'report_code': F(item + 'code'), 'report_legacy': F(META + 'legacy_code'), 'report_name': F(item + 'name'),
        'report_order_qty': F(purchased_qty), 'report_qty': F('quantity'),
        'report_remaining': Greatest(Value(0, output_field=QTY), F(purchased_qty) - Subquery(fulfilled, output_field=QTY), output_field=QTY),
        'report_timestamp': F(META + 'delivered_at'),
        'report_day': Coalesce(TruncDate(META + 'delivered_at'), F(source_date), output_field=DateField()),
        'report_spec': Coalesce(NullIf(Trim(META + 'specification'), Value('')),
                                NullIf(Trim(purchase + 'spec'), Value('')), catalog_spec,
                                Value(''), output_field=CharField()),
    }
    if show_prices:
        annotations.update(report_price=Coalesce(F(META + 'unit_price'), F(base_price),
                           output_field=DecimalField(max_digits=16, decimal_places=6)), report_tax=F(META + 'tax_included_price'))
    if reconcile:
        annotations.update(
            report_supplier_code=F(supplier.removesuffix('name') + 'code'),
            report_unit=Coalesce(NullIf(F(purchase + 'unit'), Value('')), F(item + 'unit'), output_field=CharField()),
            report_note=F('note' if direct else 'remark'),
            report_tax_rate=F(META + 'tax_rate'),
            report_original=F('line__order_id' if direct else 'order_id'),
            report_purchase_id=F(purchase + 'order_id'),
            report_supplier_id=F(supplier.removesuffix('name') + 'id'),
        )
    qs = qs.order_by().annotate(**annotations).alias(report_purchase_day=F(purchase + 'order__order_date'),
                                                   report_recorded_day=TruncDate(recorded_at))
    return matching(qs, data).values_list(*annotations)


def display(record, show_prices):
    source, pk, gift, supplier, purchase, number, code, legacy, name, ordered, shipped, remaining, stamp, day, spec, *prices = record
    if stamp:
        stamp = (timezone.localtime(stamp) if timezone.is_aware(stamp) else stamp).strftime('%Y-%m-%d %H:%M:%S')
    values = {'gift': dict(m.SupplierDeliveryData.Gift.choices).get(gift), 'supplier': supplier, 'purchase_no': purchase,
        'delivery_no': number, 'code': code, 'legacy_code': legacy, 'name': name, 'ordered': ordered,
        'delivered': shipped, 'open_qty': remaining if ordered is not None else None,
        'ship_date': stamp or day.isoformat(), 'spec': spec}
    if show_prices:
        values.update(price=prices[0], with_tax=prices[1])
    return {'values': values, 'url': reverse('supplier_delivery_fields', args=[source, pk])}


def spreadsheet(rows, columns, title='送货单报表'):
    book = Workbook(write_only=True)
    sheet = book.create_sheet(title)
    sheet.freeze_panes = 'D2'
    sheet.append(['序号', *(label for _, label, _ in columns)])
    for index, row in enumerate(rows, 1):
        values = [WriteOnlyCell(sheet, value=row['values'][field]) for field, _, _ in columns]
        for cell in values:
            if isinstance(cell.value, str):
                cell.data_type = 's'
        sheet.append([index, *values])
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return FileResponse(output, as_attachment=True, filename=title + '.xlsx',
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@login_required
@require_GET
def delivery_report(request):
    if not can_view_supplier_delivery(request.user):
        raise PermissionDenied
    show_prices = request.user.can_view_material_cost()
    query = request.GET.copy()
    today = _today()
    query.setdefault('dates', f'{today - timedelta(days=7):%Y/%m/%d} - {today:%Y/%m/%d}')
    query.setdefault('filter_date', 'yes')
    query.setdefault('date_field', 'sent')
    filters = DeliveryFilters(query)
    columns = [c for c in COLUMNS if show_prices or c[0] not in PRICE_FIELDS]
    if filters.is_valid():
        receipts = source_query(direct=False, data=filters.cleaned_data, show_prices=show_prices)
        directs = source_query(direct=True, data=filters.cleaned_data, show_prices=show_prices)
        qs = receipts.union(directs, all=True).order_by('-report_day', F('report_timestamp').desc(nulls_last=True),
                                                        'report_source', '-report_pk')
        if request.GET.get('fmt') == 'xlsx':
            return spreadsheet((display(row, show_prices) for row in qs.iterator(chunk_size=300)), columns)
        if request.GET.get('fmt') == 'print':
            rows = (display(row, show_prices) for row in qs.iterator(chunk_size=300))
            return render(request, 'inventory/procurement/supplier_delivery_print.html', {'columns': columns,
                          'rows': [[row['values'][key] for key, _, _ in columns] for row in rows]})
    else:
        qs = []
    size = next((n for n in PAGE_SIZES if str(n) == request.GET.get('size')), 10)
    page = Paginator(qs, size).get_page(request.GET.get('page'))
    for key in ('page', 'fmt', 'size'):
        query.pop(key, None)
    entries = []
    for record in page:
        row = display(record, show_prices)
        entries.append((row['url'], [(field, label, row['values'][field]) for field, label, _ in columns]))
    controls = [None if n == page.paginator.ELLIPSIS else n for n in
                page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)]
    return render(request, 'inventory/procurement/supplier_delivery_report.html', {'form': filters, 'columns': columns,
        'entries': entries, 'page': page, 'pages': controls, 'sizes': PAGE_SIZES, 'size_fields': list(query.items()),
        'params': urlencode({**query.dict(), 'size': size}), 'column_count': len(columns) + 1})


class DeliveryFieldsForm(forms.ModelForm):
    revision = forms.CharField(required=False, widget=forms.HiddenInput, max_length=40)

    class Meta:
        model = m.SupplierDeliveryData
        fields = ('is_gift', 'legacy_code', 'delivered_at', 'unit_price', 'tax_included_price', 'tax_rate', 'specification')
        widgets = {'delivered_at': forms.DateTimeInput(format='%Y-%m-%dT%H:%M:%S', attrs={'type': 'datetime-local', 'step': 1})}


@login_required
@require_http_methods(['GET', 'POST'])
def delivery_fields(request, source, pk):
    if not can_view_supplier_delivery(request.user):
        raise PermissionDenied
    editable = purchase_write(request.user) and request.user.can_view_material_cost()
    if request.method == 'POST' and not editable:
        raise PermissionDenied
    if source == 'receipt':
        relation = 'receipt_line'
        qs = receipt_rows().select_related('item', 'order__supplier')
    elif source == 'direct':
        relation = 'direct_movement'
        qs = direct_rows().select_related('line__item', 'line__order__supplier')
    else:
        raise Http404
    with transaction.atomic():
        entry = get_object_or_404(qs.select_for_update(of=('self',)) if request.method == 'POST' else qs, pk=pk)
        meta = getattr(entry, 'supplier_delivery_data', None)
        revision = meta.updated_at.isoformat() if meta else ''
        form = None
        if editable:
            form = DeliveryFieldsForm(request.POST if request.method == 'POST' else None,
                                       instance=meta, initial={'revision': revision})
            if request.method == 'POST' and form.is_valid():
                if form.cleaned_data['revision'] != revision:
                    form.add_error(None, '明细已有更新，请重新打开后核对。')
                else:
                    values = form.save(commit=False)
                    setattr(values, relation, entry)
                    values.save()
                    audit(request.user, 'supplier-delivery', '维护供应商送货资料', [pk], source=source)
                    messages.success(request, '供应商送货资料已保存。')
                    return redirect('supplier_delivery_fields', source=source, pk=pk)
    inbound = source == 'receipt'
    item = entry.item if inbound else entry.line.item
    order = entry.order if inbound else entry.line.order
    source_url = reverse('inbound_detail', args=[order.pk]) if inbound else (
        reverse('purchase_detail', args=[order.pk]) if request.user.can_view_material_cost() else '')
    return render(request, 'inventory/procurement/supplier_delivery_data.html', {'form': form,
        'item': item, 'supplier': order.supplier, 'source_url': source_url,
        'metadata': meta, 'show_prices': request.user.can_view_material_cost(),
        'quantity': entry.quantity, 'delivery_date': order.inbound_date if inbound else entry.event_date,
        'number': order.receipt_no if inbound else entry.source_reference}, status=400 if request.method == 'POST' else 200)
