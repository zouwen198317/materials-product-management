from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from accounts.models import User
from . import models as m, monthly_purchase as month_service
from .views import _today
from .views_supplier_delivery import PAGE_SIZES


S = month_service.Statement
Status = S.Status
FIELDS = ('供应商编码', '供应商名称', '月份', '账期', '统计金额', '付款金额', '供应商附件金额', '开始时间', '结束时间',
          '当前状态', '供应商确认状态', '供应商意见', '采购员', '采购员是否确认', '采购员意见', '采购主管',
          '采购主管确认状态', '采购主管意见', '财务是否确认', '财务意见', '修改付款金额原因')
STAGE_INDEX = {Status.BUYER: 0, Status.SUPERVISOR: 1, Status.FINANCE: 2, Status.CONFIRMED: 3}


class Filters(forms.Form):
    supplier = forms.CharField(label='供应商', required=False, max_length=200)
    month = forms.DateField(label='月份', input_formats=['%Y-%m'], widget=forms.DateInput(attrs={'type': 'month'}, format='%Y-%m'))
    operator = forms.ChoiceField(label='状态条件', choices=(('eq', '等于'), ('ne', '不等于')), required=False)
    status = forms.ChoiceField(label='状态', choices=[('', '全部'), *Status.choices], required=False)
    buyer = forms.CharField(label='采购员', required=False, max_length=150)
    terms = forms.CharField(label='账期', required=False, max_length=200)

    def clean_month(self):
        month = self.cleaned_data['month']
        if month.year < 1900 or month.year > 9998:
            raise forms.ValidationError('月份超出查询范围。')
        return month


def allowed_month(value):
    try:
        month = date.fromisoformat(value + '-01')
    except ValueError as exc:
        raise Http404 from exc
    if not 1900 <= month.year <= 9998:
        raise Http404
    return month


def access(user):
    if not month_service.can_read(user):
        raise PermissionDenied


def opinion_map(record):
    decisions = {}
    if record.pk:
        for step in record.actions.all():
            if step.action == 'submit':
                decisions.clear()
            if step.action == 'confirm':
                decisions[step.from_stage] = step.note
    return decisions


def report_row(supplier, record, lines, order_terms):
    start, end = month_service.period(record.month)
    terms = record.terms if record.status in STAGE_INDEX else month_service.current_terms(supplier, lines, order_terms)
    _, _, total, missing = month_service.totals(record.snapshot if record.status in STAGE_INDEX else lines)
    stage = STAGE_INDEX.get(record.status, -1)
    notes = opinion_map(record) if stage >= 0 else {}
    cells = (supplier.code, supplier.name, record.month.strftime('%Y-%m'), terms, None if missing else total,
             record.payable if stage >= 0 else None, record.supplier_amount if stage >= 0 else None, start, end,
             record.get_status_display(), '已确认' if stage >= 0 else '未确认', record.supplier_note if stage >= 0 else '',
             str(record.buyer) if record.buyer_id else '', '已确认' if stage >= 1 else '未确认', notes.get(Status.BUYER, ''),
             str(record.supervisor) if record.supervisor_id else '', '已确认' if stage >= 2 else '未确认',
             notes.get(Status.SUPERVISOR, ''), '已确认' if stage == 3 else '未确认', notes.get(Status.FINANCE, ''),
             record.payable_reason if stage >= 0 else '')
    return list(zip(FIELDS, cells)), terms


def excel(rows):
    book = Workbook(write_only=True)
    sheet = book.create_sheet('采购月度对账单')
    sheet.freeze_panes = 'E2'
    sheet.append(FIELDS)
    for _, _, values in rows:
        cells = [WriteOnlyCell(sheet, value=value) for _, value in values]
        for cell in cells:
            if isinstance(cell.value, str):
                cell.data_type = 's'
        sheet.append(cells)
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return FileResponse(output, as_attachment=True, filename='采购月度对账单.xlsx',
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@login_required
@require_GET
def listing(request):
    access(request.user)
    params = request.GET.copy()
    for key in tuple(params):
        if key not in Filters.base_fields:
            del params[key]
    previous = _today().replace(day=1) - timedelta(days=1)
    params.setdefault('month', previous.strftime('%Y-%m'))
    params.setdefault('operator', 'eq')
    form = Filters(params)
    rows = []
    size = next((n for n in PAGE_SIZES if str(n) == request.GET.get('size')), 10)
    if form.is_valid():
        data = form.cleaned_data
        month = data['month']
        live = month_service.monthly_lines(month)
        saved = {row.supplier_id: row for row in S.objects.filter(month=month).select_related('buyer', 'supervisor')
                 .prefetch_related(forms_prefetch_actions())}
        suppliers = m.Supplier.objects.filter(pk__in=set(live) | set(saved)).order_by('code', 'pk')
        if data['supplier']:
            suppliers = suppliers.filter(Q(code__icontains=data['supplier']) | Q(name__icontains=data['supplier']))
        order_ids = {line['purchase_id'] for lines in live.values() for line in lines} - {None}
        order_terms = dict(m.PurchaseOrder.objects.filter(pk__in=order_ids).values_list('pk', 'terms'))
        for supplier in suppliers:
            row = saved.get(supplier.pk) or S(supplier=supplier, month=month)
            if data['status'] and (row.status == data['status']) != (data['operator'] != 'ne'):
                continue
            cells, terms = report_row(supplier, row, live.get(supplier.pk, []), order_terms)
            if data['terms'].casefold() not in terms.casefold():
                continue
            if data['buyer'] and (not row.buyer_id or data['buyer'].casefold() not in (
                    row.buyer.username + ' ' + row.buyer.get_full_name()).casefold()):
                continue
            url = month_service.detail_url(supplier.pk, month)
            rows.append((supplier.pk, url, cells))
        if request.GET.get('fmt') == 'xlsx':
            picked = set(request.GET.getlist('selected'))
            return excel(row for row in rows if not picked or str(row[0]) in picked)
    page = Paginator(rows, size).get_page(request.GET.get('page'))
    values = list(params.items())
    params['size'] = str(size)
    pages = [None if n == page.paginator.ELLIPSIS else n for n in
             page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)]
    return render(request, 'inventory/procurement/monthly_purchase_list.html', {
        'form': form, 'headers': FIELDS, 'fields': values, 'params': params.urlencode(), 'page': page,
        'pages': pages, 'sizes': PAGE_SIZES, 'size': size, 'colspan': len(FIELDS) + 2,
    })


def forms_prefetch_actions():
    from django.db.models import Prefetch
    from django.db.models.fields.json import KeyTextTransform
    return Prefetch('actions', queryset=m.MonthlyPurchaseAction.objects.defer('evidence').annotate(
        from_stage=KeyTextTransform('from', 'evidence')).order_by('pk'))


class ActionForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    note = forms.CharField(label='意见 / 原因', max_length=500, required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, action, record, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['revision'].initial = record.revision
        self.fields['note'].required = action in ('return', 'reopen', 'assign')
        money = dict(max_digits=20, decimal_places=2)
        if action == 'submit':
            self.fields['supplier_amount'] = forms.DecimalField(label='供应商附件金额', **money)
            self.fields['attachment'] = forms.FileField(label='供应商确认附件')
            self.fields['note'].label = '供应商意见'
        if action == 'confirm' and record.status == Status.FINANCE:
            self.fields['payable'] = forms.DecimalField(label='确认付款金额', min_value=0, initial=record.payable, **money)
            self.fields['payable_reason'] = forms.CharField(label='修改付款金额原因 / 对账差异说明', max_length=500, required=False)
        roles = {'buyer': month_service.can_buy, 'supervisor': month_service.can_supervise, 'finance': month_service.can_finance}
        if action in ('submit', 'assign'):
            users = User.objects.filter(is_active=True).order_by('username')
            labels = {'buyer': '采购员', 'supervisor': '采购主管', 'finance': '财务确认人'}
            for key in (roles if action == 'submit' else [record.status]):
                ids = [user.pk for user in users if roles[key](user)]
                self.fields[key if action == 'submit' else 'replacement'] = forms.ModelChoiceField(
                    label=labels[key], queryset=users.filter(pk__in=ids), initial=getattr(record, f'{key}_id'))

    def clean(self):
        data = super().clean()
        people = [data.get(key) for key in ('buyer', 'supervisor', 'finance')]
        if all(people) and len({user.pk for user in people}) != 3:
            self.add_error('finance', '采购员、采购主管和财务确认人必须是不同账号。')
        upload = data.get('attachment')
        if upload:
            suffix = Path(upload.name).suffix.lower()
            if suffix not in ('.pdf', '.xlsx', '.xls', '.jpeg', '.jpg', '.png', '.webp', '.docx', '.doc'):
                self.add_error('attachment', '请上传 PDF、表格、Word 或图片。')
            elif not 0 < upload.size <= 25 * 1024 * 1024:
                self.add_error('attachment', '单个附件最大 25 MB。')
        return data


def source_link(key):
    kind, pk = key.split(':', 1)
    if kind == 'return':
        return ''
    return reverse('delivery_reconcile_detail', args=[kind, pk])


@login_required
@require_http_methods(['GET', 'POST'])
def detail(request, supplier_id, month):
    access(request.user)
    supplier = get_object_or_404(m.Supplier, pk=supplier_id)
    month = allowed_month(month)
    query = S.objects.filter(supplier=supplier, month=month)
    record = query.first() or S(supplier=supplier, month=month)
    live = month_service.monthly_lines(month, supplier.pk).get(supplier.pk, [])
    if not record.pk and not live:
        raise Http404
    failed = None
    actions = month_service.available_actions(request.user, record)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action not in actions:
            raise PermissionDenied
        form = ActionForm(request.POST, request.FILES, action=action, record=record)
        if form.is_valid():
            try:
                with transaction.atomic():
                    if action == 'submit':
                        S.objects.get_or_create(supplier=supplier, month=month)
                    locked = query.select_for_update().get()
                    fresh = month_service.monthly_lines(month, supplier.pk).get(supplier.pk, []) if action in ('submit', 'confirm') else []
                    if action == 'submit':
                        upload = form.cleaned_data['attachment']
                        form.cleaned_data['attachment_name'] = upload.name[:255]
                        upload.name = uuid4().hex + Path(upload.name).suffix.lower()
                    month_service.apply(request.user, locked, action, form.cleaned_data, fresh)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, '对账状态已更新。')
                return redirect(month_service.detail_url(supplier.pk, month))
        failed = (action, form)
    lines = [row.copy() for row in (record.snapshot if record.status in STAGE_INDEX else live)]
    returns = {row.pk: row.return_record_id for row in m.SupplierReturnShipment.objects.filter(
        pk__in=[int(row['key'].split(':')[1]) for row in lines if row['key'].startswith('return:')])}
    for row in lines:
        key = row['key']
        row['url'] = (reverse('supplier_return_detail', args=[returns[int(key.split(':')[1])]])
                      if key.startswith('return:') and int(key.split(':')[1]) in returns else source_link(key))
        row['purchase_url'] = reverse('purchase_detail', args=[row['purchase_id']]) if row['purchase_id'] else ''
    payments = list(month_service.actual_payments(supplier, month)) if month_service.can_finance(request.user) else None
    forms = [(action, month_service.LABELS[action], failed[1] if failed and failed[0] == action else
              ActionForm(action=action, record=record)) for action in actions]
    history = list(record.actions.select_related('actor').order_by('-pk')[:50]) if record.pk else []
    for step in history:
        step.label = month_service.LABELS.get(step.action, step.action) + ' · ' + dict(Status.choices).get(step.evidence.get('to'), '')
    return render(request, 'inventory/procurement/monthly_purchase_detail.html', {
        'supplier': supplier, 'record': record, 'lines': lines, 'forms': forms, 'month': month,
        'back': reverse('delivery_monthly_report') + '?month=' + month.strftime('%Y-%m'),
        'totals': month_service.totals(lines), 'payments': payments,
        'paid': sum((row.amount for row in payments), month_service.ZERO) if payments is not None else None,
        'changed': record.status in STAGE_INDEX and record.snapshot != live,
        'undated': month_service.undated_returns(supplier, month), 'failed': failed,
        'history': history,
    }, status=400 if failed else 200)


@login_required
@require_GET
def attachment(request, pk):
    access(request.user)
    row = get_object_or_404(S, pk=pk)
    if not row.attachment:
        raise Http404
    try:
        stream = row.attachment.open('rb')
    except OSError as exc:
        raise Http404 from exc
    response = FileResponse(stream, as_attachment=True, filename=row.attachment_name, content_type='application/octet-stream')
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
