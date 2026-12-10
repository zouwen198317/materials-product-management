"""Factory customer PO list, delivery replies and original contracts."""
import json
from functools import partial
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, OuterRef, Q, Subquery, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

from . import models as m
from .table_registry import CATALOG, allowed, can_write
from .table_services import audit


def _access(user, *, write=False, contracts=False):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        raise Http404
    table = CATALOG['orders']
    if (not allowed(user, table.read) or (write and not can_write(user, table)) or
            (contracts and user.is_factory_purchase_only)):
        raise PermissionDenied


def _orders():
    return m.CustomerOrder.objects.exclude(status=m.CustomerOrderStatus.QUOTATION)


class POFilter(forms.Form):
    document_type = forms.ChoiceField(label='单据类型', choices=[('', '全部'), *m.CustomerOrder.DocumentType.choices], required=False)
    collaboration = forms.ChoiceField(label='订单协同状态', choices=[('', '全部'), ('pending', '待首次回复'),
        ('draft', '有待确认草稿'), ('confirmed', '已确认'), ('revised', '已改期')], required=False)
    po_state = forms.ChoiceField(label='订单行状态', choices=[('', '全部'), *m.CustomerOrderLine.POState.choices], required=False)
    contract = forms.ChoiceField(label='采购合同状态', choices=[('', '全部'), ('yes', '已上传'), ('no', '未上传')], required=False)
    po = forms.CharField(label='采购单号', max_length=80, required=False, widget=forms.TextInput(attrs={'placeholder': '客户 PO 或内部单号'}))
    code = forms.CharField(label='产品编码', max_length=80, required=False)
    spec = forms.CharField(label='产品规格', max_length=200, required=False)
    start = forms.DateField(label='创建日期起', widget=forms.DateInput(attrs={'type': 'date'}), required=False)
    end = forms.DateField(label='创建日期止', widget=forms.DateInput(attrs={'type': 'date'}), required=False)
    customer = forms.ModelChoiceField(label='客户', queryset=m.Customer.objects.order_by('name'), required=False, empty_label='全部')
    status = forms.ChoiceField(label='订单阶段', choices=[('', '全部'), *[(key, label) for key, label in m.CustomerOrderStatus.choices
        if key != m.CustomerOrderStatus.QUOTATION]], required=False)
    q = forms.CharField(label='关键词', max_length=200, required=False, widget=forms.TextInput(attrs={'placeholder': '客户、产品名称、单号'}))

    def __init__(self, *args, contracts=True, **kwargs):
        super().__init__(*args, **kwargs)
        if not contracts:
            self.fields.pop('contract')

    def clean(self):
        data = super().clean()
        if data.get('start') and data.get('end') and data['start'] > data['end']:
            self.add_error('end', '不能早于开始日期。')
        return data


# Every line predicate uses the same joined line, including combined filters.
LINE_FIELDS = {key: F(f'lines__{field}') for key, field in {
    'line_id': 'id', 'line_no': 'customer_line_no', 'line_state': 'po_state',
    'item_code': 'customer_item_code', 'legacy_code': 'legacy_item_code', 'item_spec': 'customer_item_spec',
    'requested': 'requested_arrival', 'confirmed': 'confirmed_delivery', 'draft': 'draft_delivery',
    'draft_cause': 'draft_reason', 'cause': 'delivery_reason', 'model': 'customer_model',
    'first_reply': 'first_reply_at', 'revised': 'revised_reply_at', 'version': 'reply_version',
    'qty': 'quantity', 'product_code': 'product__code', 'product_name': 'product__name',
    'product_spec': 'product__model_no', 'product_size': 'product__size_spec',
    'product_technical_spec': 'product__spec', 'unit': 'product__unit',
}.items()}


def _matching_rows(form, show_amounts, show_contracts):
    qs = _orders().annotate(customer_name=F('customer__name'), **LINE_FIELDS)
    fields = ['pk', 'order_no', 'customer_name', 'status', 'order_date', 'created_at', 'updated_at', 'customer_po_date',
              'delivery_due_date', 'seller_name', 'customer_po_no', 'source_no', 'document_type', *LINE_FIELDS]
    if show_contracts:
        files = m.CustomerOrderContract.objects.filter(order_id=OuterRef('pk')).order_by('-pk')
        qs = qs.annotate(contract_id=Subquery(files.values('pk')[:1]))
        fields.append('contract_id')
    if show_amounts:
        qs = qs.annotate(price=F('lines__unit_price'), line_amount=F('lines__unit_price') * F('qty'))
        fields.extend(('price', 'line_amount'))
    if not form.is_valid():
        return qs.none().values(*fields)
    data = form.cleaned_data
    for field in ('document_type', 'customer', 'status'):
        if data.get(field):
            qs = qs.filter(**{field: data[field]})
    for field, lookup in (('start', 'created_at__date__gte'), ('end', 'created_at__date__lte')):
        if data[field]:
            qs = qs.filter(**{lookup: data[field]})
    if data['po']:
        qs = qs.filter(Q(customer_po_no__icontains=data['po']) | Q(order_no__icontains=data['po']))
    if data['code']:
        qs = qs.filter(Q(item_code__icontains=data['code']) | Q(legacy_code__icontains=data['code']) |
                       Q(product_code__icontains=data['code']))
    if data['spec']:
        qs = qs.filter(Q(item_spec__icontains=data['spec']) | Q(product_spec__icontains=data['spec']) |
                       Q(product_size__icontains=data['spec']) | Q(product_technical_spec__icontains=data['spec']))
    if data['q']:
        q = data['q']
        qs = qs.filter(Q(customer_name__icontains=q) | Q(order_no__icontains=q) | Q(customer_po_no__icontains=q) |
                       Q(source_no__icontains=q) | Q(item_code__icontains=q) | Q(product_code__icontains=q) |
                       Q(product_name__icontains=q) | Q(item_spec__icontains=q) | Q(product_spec__icontains=q) |
                       Q(product_size__icontains=q) | Q(product_technical_spec__icontains=q) | Q(note__icontains=q))
    if data['po_state']:
        qs = qs.filter(line_state=data['po_state'])
    if data.get('contract'):
        qs = qs.filter(contract_id__isnull=data['contract'] == 'no')
    collaboration = data['collaboration']
    if collaboration:
        qs = qs.filter(line_id__isnull=False)
        if collaboration == 'draft':
            qs = qs.filter(draft__isnull=False)
        else:
            qs = qs.filter(draft__isnull=True)
            if collaboration == 'pending':
                qs = qs.filter(confirmed__isnull=True)
            elif collaboration == 'confirmed':
                qs = qs.filter(confirmed__isnull=False, revised__isnull=True)
            else:
                qs = qs.filter(revised__isnull=False)
    return qs.order_by('-created_at', '-pk', 'line_id').values(*fields)


def _date(value):
    if not value:
        return ''
    if hasattr(value, 'utcoffset') and timezone.is_aware(value):
        return timezone.localtime(value).strftime('%Y-%m-%d %H:%M')
    return value.isoformat()


def _display_row(row, show_amounts, show_contracts):
    line = row['line_id']
    state = row['line_state']
    collaboration = ('' if not line else '有待确认草稿' if row['draft'] else '已改期' if row['revised'] else
                     '已确认' if row['confirmed'] else '待首次回复')
    cells = [row['customer_po_no'], row['source_no'], row['line_no'], collaboration]
    if show_contracts:
        cells.append('已上传' if row['contract_id'] else '未上传')
    cells.extend((dict(m.CustomerOrderLine.POState.choices).get(state, ''), row['customer_name'], row['seller_name'],
                  row['item_code'] or row['product_code'], row['legacy_code'], row['qty'], row['unit'],
                  _date(row['customer_po_date']), _date(row['requested']), _date(row['confirmed']),
                  _date(row['draft'] or row['confirmed']), _date(row['first_reply']), _date(row['revised']),
                  row['draft_cause'] if row['draft'] else row['cause'], row['model'],
                  dict(m.CustomerOrderStatus.choices)[row['status']], row['product_name'],
                  row['item_spec'] or m.format_material_specification(row['product_spec'], row['product_size'], row['product_technical_spec']), row['order_no'],
                  dict(m.CustomerOrder.DocumentType.choices)[row['document_type']], _date(row['created_at'])))
    if show_amounts:
        cells.extend((row['price'], row['line_amount']))
    return {**row, 'cells': cells, 'can_reply': bool(line and state == m.CustomerOrderLine.POState.OPEN and
            row['status'] not in INACTIVE), 'order_revision': row['updated_at'].isoformat(),
            'input_date': _date(row['draft']), 'input_reason': row['draft_cause'] or ''}


HEADERS = ('采购单号', '源单编号', '行号', '订单协同状态', '采购合同状态', '订单行状态', '客户', '供应商名称（我方）',
           '客户产品编码', '旧产品编码', '数量', '单位', 'PO 创建日期', '要求到货日期', '已确认交期', '当前回复交期',
           '首次回复日期', '修改日期', '延期／变更原因', '客户机型', '订单状态', '产品名称', '产品规格', '内部订单号', '单据类型', '创建日期')
INACTIVE = (m.CustomerOrderStatus.CANCELLED, m.CustomerOrderStatus.DELIVERED, m.CustomerOrderStatus.RECEIVED)


@login_required
@require_GET
def customer_po_list(request):
    _access(request.user)
    show_amounts = request.user.can_view_sales_amount()
    show_contracts = not request.user.is_factory_purchase_only
    form = POFilter(request.GET, contracts=show_contracts)
    qs = _matching_rows(form, show_amounts, show_contracts)
    headers = [name for name in HEADERS if show_contracts or name != '采购合同状态']
    if show_amounts:
        headers.extend(('单价（人民币）', '行金额（人民币）'))
    display = partial(_display_row, show_amounts=show_amounts, show_contracts=show_contracts)
    params = request.GET.copy()
    for key in ('page', 'format'):
        params.pop(key, None)
    metrics = {'count': Count('pk'), 'quantity': Sum('qty')}
    if show_amounts:
        metrics['total'] = Sum('line_amount')
    totals = qs.aggregate(**metrics)
    count = totals['count']
    fmt = request.GET.get('format')
    if fmt in ('xlsx', 'print') and form.is_valid():
        rows = map(display, qs.iterator(chunk_size=500))
        if fmt == 'xlsx':
            book = Workbook(write_only=True)
            sheet = book.create_sheet('客户订单')
            sheet.freeze_panes = 'D2'
            sheet.append(headers)
            for row in rows:
                # Imported codes or uploaded descriptions may begin with '='.
                cells = [WriteOnlyCell(sheet, value=value) for value in row['cells']]
                for cell in cells:
                    if isinstance(cell.value, str):
                        cell.data_type = 's'
                sheet.append(cells)
            sheet.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{count + 1}'
            summary = book.create_sheet('筛选汇总')
            summary.append(['符合条件记录', count])
            summary.append(['全部筛选数量（混合单位）', totals['quantity'] or 0])
            if show_amounts:
                summary.append(['全部筛选金额（人民币，未填价不计）', totals['total'] or 0])
            response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            response['Content-Disposition'] = 'attachment; filename="customer-orders.xlsx"'
            book.save(response)
            return response
        return render(request, 'inventory/sales/customer_po_print.html', {
            'rows': rows, 'headers': headers, 'totals': totals, 'count': count, 'show_amounts': show_amounts})
    sizes = (20, 50, 100)
    size = next((n for n in sizes if str(n) == request.GET.get('page_size')), 20)
    paginator = Paginator(qs, size)
    paginator.count = count
    page = paginator.get_page(request.GET.get('page'))
    rows = [display(row) for row in page]
    for row in rows:
        row['labelled_cells'] = zip(headers, row['cells'])
    pages = [None if n == paginator.ELLIPSIS else n for n in paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)]
    size_fields = [(key, value) for key, values in params.lists() if key != 'page_size' for value in values]
    return render(request, 'inventory/sales/customer_po_list.html', {
        'form': form, 'headers': headers, 'rows': rows, 'page': page, 'pages': pages, 'sizes': sizes,
        'params': params.urlencode(), 'size_fields': size_fields, 'totals': totals, 'show_amounts': show_amounts,
        'page_qty': sum(row['qty'] or 0 for row in rows),
        'page_total': sum(row.get('line_amount') or 0 for row in rows),
        'can_write': can_write(request.user, CATALOG['orders']), 'show_contracts': show_contracts,
    })


class ReplyInput(forms.Form):
    id = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    version = forms.IntegerField(min_value=0)
    revision = forms.CharField(max_length=40)
    date = forms.DateField(required=False, input_formats=['%Y-%m-%d'])
    reason = forms.CharField(max_length=240, required=False)


@login_required
@require_POST
def customer_po_reply(request):
    _access(request.user, write=True)
    raw = request.POST.get('rows', '')
    try:
        items = json.loads(raw) if len(raw) <= 150_000 else None
    except (ValueError, RecursionError):
        items = None
    action = request.POST.get('action')
    labels = {'draft': '保存交期草稿', 'first': '首次回复交期', 'change': '修改已确认交期'}
    if action not in labels or not isinstance(items, list) or not 1 <= len(items) <= 100:
        return JsonResponse({'error': '请选择本页 1 至 100 条明细。'}, status=400)
    data = {}
    for position, item in enumerate(items, 1):
        form = ReplyInput(item) if isinstance(item, dict) and all(isinstance(v, (str, int)) for v in item.values()) else None
        if not form or not form.is_valid():
            errors = '；'.join(f'{key}：{values[0]}' for key, values in form.errors.items()) if form else '格式无效'
            return JsonResponse({'error': f'选中第 {position} 行：{errors}'}, status=400)
        if form.cleaned_data['id'] in data:
            return JsonResponse({'error': '不能重复提交同一行。'}, status=400)
        data[form.cleaned_data['id']] = form.cleaned_data
    with transaction.atomic():
        order_ids = m.CustomerOrderLine.objects.filter(pk__in=data).values('order_id')
        orders = {order.pk: order for order in _orders().filter(pk__in=Subquery(order_ids)).order_by('pk').select_for_update()}
        lines = list(m.CustomerOrderLine.objects.filter(pk__in=data, order_id__in=orders).order_by('pk').select_for_update())
        if len(lines) != len(data):
            return JsonResponse({'error': '有选中明细已不存在，请刷新。'}, status=409)
        errors, changes = [], []
        stale = False
        now = timezone.now()
        for line in lines:
            row, order = data[line.pk], orders[line.order_id]
            label = f'{order.customer_po_no or order.order_no} · {line.customer_line_no or "#" + str(line.pk)}'
            value, reason = row['date'], row['reason']
            if row['version'] != line.reply_version or row['revision'] != order.updated_at.isoformat():
                errors.append(f'{label}：有其他人修改过，请刷新后再试。')
                stale = True
            elif line.po_state != m.CustomerOrderLine.POState.OPEN or order.status in INACTIVE:
                errors.append(f'{label}：该行不可再回复交期。')
            elif action != 'draft' and not value:
                errors.append(f'{label}：请填写当前回复交期。')
            elif value and order.customer_po_date and value < order.customer_po_date:
                errors.append(f'{label}：回复交期不能早于 PO 创建日期。')
            elif action == 'first' and line.confirmed_delivery:
                errors.append(f'{label}：已首次回复，请用修改已确认交期。')
            elif action == 'change' and (not line.confirmed_delivery or value == line.confirmed_delivery):
                errors.append(f'{label}：须有已确认交期且新日期不同。')
            elif action != 'draft' and (action == 'change' or (line.requested_arrival and value > line.requested_arrival)) and not reason:
                errors.append(f'{label}：请填写延期／变更原因。')
            else:
                changes.append({'line': line.pk, 'order_no': order.order_no, 'old_confirmed': _date(line.confirmed_delivery),
                                'old_draft': _date(line.draft_delivery), 'old_reason': line.draft_reason if action == 'draft' else line.delivery_reason,
                                'date': _date(value), 'reason': reason if value else ''})
                if action == 'draft':
                    line.draft_delivery, line.draft_reason = value, reason if value else ''
                else:
                    line.confirmed_delivery, line.delivery_reason = value, reason
                    line.draft_delivery, line.draft_reason = None, ''
                    if action == 'first':
                        line.first_reply_at = now
                    else:
                        line.revised_reply_at = now
                line.reply_version += 1
        if errors:
            return JsonResponse({'error': '\n'.join(errors)}, status=409 if stale else 400)
        m.CustomerOrderLine.objects.bulk_update(lines, ['draft_delivery', 'draft_reason', 'confirmed_delivery',
            'delivery_reason', 'first_reply_at', 'revised_reply_at', 'reply_version'])
        audit(request.user, 'orders', labels[action], sorted(orders), lines=changes)
    messages.success(request, f'{labels[action]}：已保存 {len(lines)} 行。')
    return JsonResponse({'ok': True})


@login_required
@require_http_methods(['GET', 'POST'])
def customer_po_contracts(request, pk):
    _access(request.user, write=request.method == 'POST', contracts=True)
    order = get_object_or_404(_orders(), pk=pk)
    error = ''
    if request.method == 'POST':
        upload = request.FILES.get('attachment')
        if not upload or not 0 < upload.size <= 50 * 1024 * 1024:
            error = '请选择大小在 0 到 50 MB 之间的合同文件。'
        else:
            record = m.CustomerOrderContract(order=order, uploaded_by=request.user,
                original_name=Path(upload.name).name[:255], file=upload)
            try:
                with transaction.atomic():
                    get_object_or_404(_orders().select_for_update(), pk=pk)
                    record.save()
                    audit(request.user, 'orders', '上传客户采购合同', [pk], attachment=record.pk, filename=record.original_name)
            except Exception:
                if record.file.name and record.file._committed:
                    record.file.delete(save=False)
                raise
            messages.success(request, '客户采购合同已上传。')
            return redirect('customer_po_contracts', pk=pk)
    return render(request, 'inventory/sales/customer_po_contracts.html', {'order': order, 'error': error,
        'files': order.customer_contracts.select_related('uploaded_by').order_by('-pk'),
        'can_write': can_write(request.user, CATALOG['orders'])}, status=400 if error else 200)


@login_required
@require_GET
def customer_po_contract_download(request, pk, contract_pk):
    _access(request.user, contracts=True)
    contract = get_object_or_404(m.CustomerOrderContract.objects.filter(order__in=_orders()), order_id=pk, pk=contract_pk)
    try:
        response = FileResponse(contract.file.open('rb'), as_attachment=True, filename=contract.original_name,
                                content_type='application/octet-stream')
    except FileNotFoundError as exc:
        raise Http404('合同文件不存在') from exc
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response
