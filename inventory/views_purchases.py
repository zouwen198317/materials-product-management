from collections import defaultdict
from decimal import Decimal
import logging
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.views.decorators.http import require_http_methods, require_POST
from openpyxl import Workbook
from accounts.models import InternalDecision, Role, User

from . import models as m
from .purchase_contract import ContractPrintError, contract_print_response, contract_response
from .issue_purchasing import purchase_key, visible_requests
from .production_workflow import lock_items
from .table_services import audit
from .order_department_work import document_states, may_create_purchase, purchase_requirements
from .purchase_services import (CUSTOMER_SHIPMENT_KINDS, Kind, State, ZERO, MAX_MONEY, amount, has_activity,
    may_retry_move, orders_with_activity, post_move, pristine_draft, purchase_read, purchase_write, retry_move_key, sales_confirm,
    summarize, verify_move, visible_purchase_evidence, void_move)
from .views import _excel_response, _today, _write_header
from .views_tables import excel_value

DATE = forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')
MAX_UPLOAD = 25 * 1024 * 1024
logger = logging.getLogger(__name__)


def signer_field(actor, *, sales=False, required=False):
    queryset = User.active_administrators()
    if sales:
        queryset = queryset | User.objects.filter(Q(role=Role.SALES) | Q(grant_sales=True), is_active=True)
    queryset = queryset.exclude(pk=actor.pk)
    return forms.ModelChoiceField(label='待签核人', queryset=queryset, required=required,
                                  empty_label='请选择签核人' if required else '不指定（按原流程办理）')


def movement_signer(user, move):
    eligible = user.is_active and (
        user.is_admin_role if move.kind in (Kind.RECEIVE, Kind.INTERNAL)
        else sales_confirm(user)
    )
    return eligible and (move.approver_id == user.pk if move.approver_id else move.kind in CUSTOMER_SHIPMENT_KINDS)


def movement_withdraw(user, move):
    return user.is_admin_role or (move.state == State.PENDING and purchase_write(user) and
                                  (not move.approver_id or move.actor_id == user.pk))


def check(allowed):
    if not allowed:
        raise PermissionDenied('没有办理该采购业务的权限。')


def locked_order(pk):
    return get_object_or_404(m.PurchaseOrder.objects.select_for_update(), pk=pk)


class PurchaseForm(forms.ModelForm):
    supplier = forms.ModelChoiceField(m.Supplier.objects.none(), label='供应商', required=False)
    supplier_new = forms.CharField(label='＋新增供应商名称', max_length=200, required=False)
    key = forms.UUIDField(widget=forms.HiddenInput)
    revision_check = forms.IntegerField(widget=forms.HiddenInput, min_value=1)

    class Meta:
        model = m.PurchaseOrder
        fields = ('supplier', 'supplier_new', 'order_date', 'expected_date', 'due_date',
                  'terms', 'invoice_required', 'operator_name', 'note')
        widgets = {'order_date': DATE, 'expected_date': DATE, 'due_date': DATE,
                   'note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['supplier'].queryset = m.Supplier.objects.filter(
            Q(is_active=True) | Q(pk=self.instance.supplier_id)).order_by('name')

    def clean(self):
        data = super().clean()
        existing, new = data.get('supplier'), data.get('supplier_new')
        if not existing and not new:
            self.add_error('supplier', '请选择供应商或填写新供应商名称。')
        elif existing and new:
            self.add_error('supplier_new', '请选择现有供应商或新建其中一种。')
        elif new:
            duplicate = m.Supplier.objects.filter(name__iexact=new).first()
            if duplicate:
                self.add_error('supplier_new', f'供应商「{duplicate.name}」已存在，请在供应商列表选择。')
        return data


class PurchaseLineForm(forms.ModelForm):
    class Meta:
        model = m.PurchaseLine
        fields = ('item', 'spec', 'unit', 'quantity', 'unit_price', 'product', 'project', 'purpose', 'note')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['item'].queryset = m.Item.objects.filter(
            Q(is_active=True, kind=m.ItemKind.PURCHASED) | Q(pk=self.instance.item_id)).order_by('code')
        self.fields['product'].queryset = m.Item.objects.filter(kind=m.ItemKind.FINISHED).order_by('code')

    def clean(self):
        data = super().clean()
        if not any(data.get(f) for f in ('product', 'project', 'purpose')):
            self.add_error('purpose', '请选择产品、关联历史履约档案或填写用途事项。')
        if data.get('item'):
            item = data['item']
            data['unit'] = data.get('unit') or item.unit
            data['spec'] = data.get('spec') or item.material_specification[:200]
            if data['unit'] != item.unit:
                self.add_error('unit', f'库存按「{item.unit}」计量，请先换算数量和单价。')
        return data


class PurchaseLines(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        total = sum((amount(form.cleaned_data['quantity'], form.cleaned_data['unit_price'])
                     for form in self.forms if form.cleaned_data and not self._should_delete_form(form)), ZERO)
        if total > MAX_MONEY:
            raise ValidationError('采购金额超过单据允许的上限。')


Lines = inlineformset_factory(m.PurchaseOrder, m.PurchaseLine, form=PurchaseLineForm,
    formset=PurchaseLines, extra=1, min_num=1, validate_min=True, max_num=100, validate_max=True)


class OrderFilter(forms.Form):
    scope = forms.ChoiceField(label='范围', choices=[('all','全部采购单'), ('waiting','待入库'),
        ('stocked','有入库记录'), ('open','待处理'), ('closed','已完成'), ('due','待付款')], required=False)
    q = forms.CharField(label='物料 / 采购或客户订单号 / 用途', required=False, max_length=120)
    supplier = forms.ModelChoiceField(m.Supplier.objects.all(), label='供应商', required=False)
    start = forms.DateField(label='采购日期从', widget=DATE, required=False)
    end = forms.DateField(label='至', widget=DATE, required=False)
    due = forms.DateField(label='付款截止日期', widget=DATE, required=False)
    status = forms.ChoiceField(label='审批', choices=[('', '全部审批')] + m.PurchaseStatus.choices, required=False)
    receipt = forms.ChoiceField(label='履约', choices=[('', '全部履约')] + [(s,s) for s in ('待到货','部分履约','已完成','已取消')], required=False)
    payment = forms.ChoiceField(label='付款', choices=[('', '全部付款')] + [(s,s) for s in ('未付款','部分付款','已付清','已预付','全额预付','无需付款')], required=False)
    invoice = forms.ChoiceField(label='发票', choices=[('', '全部发票')] + [(s,s) for s in ('未收票','部分收票','已收票','不需发票')], required=False)
    view = forms.ChoiceField(label='展示', choices=[('order','按采购单'), ('item','按物料行')], required=False)

    def clean(self):
        data = super().clean()
        if data.get('start') and data.get('end') and data['start'] > data['end']:
            self.add_error('end', '结束日期不得早于开始日期。')
        return data


def order_rows(data):
    qs = m.PurchaseOrder.objects.all()
    if data.get('supplier'):
        qs = qs.filter(supplier=data['supplier'])
    if data.get('status'):
        qs = qs.filter(status=data['status'])
    for key, lookup in [('start', 'order_date__gte'), ('end', 'order_date__lte'), ('due', 'due_date__lte')]:
        if data.get(key):
            qs = qs.filter(**{lookup: data[key]})
    if data.get('q'):
        query = Q()
        for field in ('order_no', 'customer_order__order_no', 'supplier__name', 'note', 'lines__item__code', 'lines__item__name',
                      'lines__item__model_no', 'lines__item__size_spec', 'lines__spec',
                      'lines__product__name', 'lines__project__name', 'lines__purpose'):
            query |= Q(**{f'{field}__icontains': data['q']})
        qs = qs.filter(query).distinct()
    scope = data.get('scope') or 'all'
    rows = []
    for order in orders_with_activity(qs):
        stats = summarize(order)
        if scope == 'open' and (stats['complete'] or stats['cancelled']):
            continue
        if scope == 'closed' and not stats['complete']:
            continue
        if scope == 'due' and not stats['owed']:
            continue
        if scope == 'waiting' and (stats['cancelled'] or not any(line.remaining > 0 for line in order.lines.all())):
            continue
        if scope == 'stocked' and not any(line.received_qty > 0 for line in order.lines.all()):
            continue
        if any(data.get(field) and data[field] != stats[field] for field in ('receipt','payment','invoice')):
            continue
        rows.append((order, stats))
    return rows


TOTAL_KEYS = ('ordered', 'fulfilled', 'paid', 'owed', 'prepaid', 'invoiced')
TOTAL_LABELS = ('采购金额', '已履约金额', '已付款', '应付余额', '预付款余额', '已收票金额')


def totals(rows):
    return [sum((stats[key] for _, stats in rows), ZERO) for key in TOTAL_KEYS]


def material_totals(rows):
    grouped = {}
    units = defaultdict(lambda: {'ordered': ZERO, 'received': ZERO, 'direct': ZERO, 'remaining': ZERO})
    for order, stats in rows:
        if stats['cancelled']:
            continue
        for line in order.lines.all():
            key = (line.item_id, line.unit or line.item.unit)
            row = grouped.setdefault(key, {'item': line.item, 'unit': key[1], 'ordered': ZERO,
                'received': ZERO, 'direct': ZERO, 'remaining': ZERO, 'amount': ZERO,
                'price_sum': ZERO, 'weighted_base': ZERO})
            for field, value in [('ordered', line.quantity), ('received', line.received_qty),
                                 ('direct', line.direct_qty), ('remaining', line.remaining)]:
                row[field] += value
                units[key[1]][field] += value
            row['amount'] += line.amount
            row['price_sum'] += line.unit_price
            row['weighted_base'] += line.quantity * line.unit_price
    for row in grouped.values():
        row['average'] = (row['weighted_base'] / row['ordered']).quantize(Decimal('0.01')) if row['ordered'] else None
    return sorted(grouped.values(), key=lambda row: (row['item'].code, row['unit'])), sorted(units.items())


def purchase_excel(rows, filename, supplier=None):
    wb = Workbook()
    ws = wb.active
    ws.title = '采购单'
    headers = ('采购单号', '采购日期', '供应商', '审批', '履约', '付款', '发票状态', '经办人') + TOTAL_LABELS
    _write_header(ws, headers, [18] * len(headers))
    detail = wb.create_sheet('采购物料明细')
    _write_header(detail, ('采购单号','供应商','物料编码','物料名称','规格','单位','数量','单价','行金额',
                           '产品','历史履约档案','事项','已入库','已直发','待履约','备注'), [18]*16)
    movements = wb.create_sheet('履约明细')
    _write_header(movements, ('采购单号','业务日期','类型','状态','来源批次','单据号','物料名称','物料规格','数量','仓库','客户','运单号','签收','备注'), [18]*14)
    financial = wb.create_sheet('付款与发票')
    _write_header(financial, ('采购单号','供应商','类型','日期','金额','方式或发票号','关联入库单','备注'), [18]*8)
    for order, s in rows:
        ws.append([excel_value(v) for v in [order.order_no, order.order_date, order.supplier.name,
                   order.get_status_display(), s['receipt'], s['payment'], s['invoice'], order.operator_name,
                   *(s[key] for key in TOTAL_KEYS)]])
        for line in order.lines.all():
            detail.append([excel_value(v) for v in [order.order_no, order.supplier.name, line.item.code,
                line.item.name, line.material_specification, line.unit, line.quantity, line.unit_price, line.amount,
                str(line.product or ''), str(line.project or ''), line.purpose, line.received_qty,
                line.direct_qty, line.remaining, line.note]])
        for move in s['movements']:
            movements.append([excel_value(v) for v in (order.order_no, move.event_date, move.get_kind_display(),
                move.get_state_display(), move.batch.document_no if move.batch_id else '', move.document_no,
                move.line.item.name, move.line.material_specification, move.quantity, move.warehouse, str(move.customer or ''), move.source_reference,
                move.signed_by, move.void_reason or move.note)])
        for p in order.payments.all():
            financial.append([excel_value(v) for v in (order.order_no, order.supplier.name, '付款', p.pay_date, p.amount, p.method, '', p.note)])
        for i in order.invoices.all():
            financial.append([excel_value(v) for v in (order.order_no, order.supplier.name, '发票', i.invoice_date, i.amount,
                i.invoice_no, str(i.inbound_order or ''), i.note)])
    ws.append(['筛选合计', len(rows)] + ['']*6 + totals(rows))
    material_sheet = wb.create_sheet('采购物料汇总')
    _write_header(material_sheet, ('物料编码','物料名称','物料规格','单位','订购数量','已入库','已直发','待履约',
        '行单价之和','加权均价','采购总价'), [18]*11)
    summary, units = material_totals(rows)
    for row in summary:
        material_sheet.append([excel_value(value) for value in (row['item'].code, row['item'].name, row['item'].material_specification, row['unit'],
            row['ordered'], row['received'], row['direct'], row['remaining'], row['price_sum'], row['average'], row['amount'])])
    for unit, values in units:
        material_sheet.append(['数量分单位合计', '', '', excel_value(unit), *(values[field] for field in ('ordered','received','direct','remaining'))])
    material_sheet.append(['总价合计（不含已取消）', *['']*9, sum((row['amount'] for row in summary), ZERO)])
    if supplier:
        historical = wb.create_sheet('历史入库')
        _write_header(historical, ('单号','日期','物料名称','物料规格','数量','单位','单价','行金额','备注'), [18]*9)
        for inbound in supplier.inbound_orders.filter(purchase_movement__isnull=True).prefetch_related('lines__item','payments','invoices'):
            for line in inbound.lines.all():
                historical.append([excel_value(v) for v in (inbound.order_no, inbound.inbound_date,
                    line.item.name, line.item.material_specification, line.quantity, line.item.unit, line.unit_price, line.amount, line.remark)])
            for p in inbound.payments.all():
                financial.append([excel_value(v) for v in ('历史入库', supplier.name, '付款', p.pay_date, p.amount, p.method, inbound.order_no, p.note)])
            for i in inbound.invoices.all():
                financial.append([excel_value(v) for v in ('历史入库', supplier.name, '发票', i.invoice_date, i.amount, i.invoice_no, inbound.order_no, i.note)])
    return _excel_response(wb, filename)


@login_required
def purchase_list(request):
    check(purchase_read(request.user))
    form = OrderFilter(request.GET)
    valid = form.is_valid()
    data = form.cleaned_data if valid else {}
    rows = order_rows(data) if valid else []
    query = request.GET.copy()
    for key in ('page', 'format'):
        query.pop(key, None)
    fmt = request.GET.get('format')
    if fmt == 'xlsx' and valid:
        return purchase_excel(rows, f'采购汇总_{_today():%Y%m%d}.xlsx')
    page = Paginator(rows, 25).get_page(request.GET.get('page'))
    selected = rows if fmt == 'print' else list(page)
    materials, units = material_totals(rows)
    scope_query = query.copy()
    scope_query.pop('scope', None)
    scope_links = []
    for scope, label in (('all','全部采购单'), ('waiting','待入库'), ('stocked','有入库记录')):
        scope_query['scope'] = scope
        scope_links.append((label, scope_query.urlencode(), scope == (data.get('scope') or 'all')))
    return render(request, 'inventory/purchases/list.html', dict(
        form=form, rows=selected, page=page, page_totals=zip(TOTAL_LABELS, totals(selected)),
        all_totals=zip(TOTAL_LABELS, totals(rows)), count=len(rows), query=query.urlencode(),
        printing=fmt == 'print', can_write=purchase_write(request.user), item_view=data.get('view') == 'item',
        materials=materials, units=units, scope_links=scope_links,
        issue_requests_enabled=getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory',
        contract_print_enabled=getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory',
        material_amount=sum((row['amount'] for row in materials), ZERO)))


@login_required
@require_http_methods(['GET', 'POST'])
def purchase_delete(request, pk):
    check(request.user.is_admin_role)
    with transaction.atomic():
        order = locked_order(pk) if request.method == 'POST' else get_object_or_404(m.PurchaseOrder, pk=pk)
        if not pristine_draft(order):
            messages.error(request, '只有未提交且没有后续业务或凭证的草稿可以删除；已提交的单据请退回或取消。')
            return redirect('purchase_detail', pk=pk)
        if request.method == 'POST':
            form = DecisionForm(request.POST)
            if not form.is_valid() or form.cleaned_data['revision'] != order.revision:
                messages.error(request, '单据已变化，请核对后重新操作。')
                return redirect('purchase_detail', pk=pk)
            number = order.order_no
            try:
                with transaction.atomic():
                    order.delete()
            except (ProtectedError, IntegrityError):
                messages.error(request, '采购单有关联凭证或历史记录，不能删除。')
                return redirect('purchase_detail', pk=pk)
            messages.success(request, f'采购单 {number} 已删除。')
            return redirect('purchase_list')
    return render(request, 'inventory/purchases/delete.html', {'order': order})


@login_required
def purchase_form(request, pk=None):
    check(purchase_write(request.user))
    data = request.POST if request.method == 'POST' else None
    source_id = request.GET.get('customer_order') if not pk and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else None
    issue_id = request.GET.get('issue_request') if not pk and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else None
    with transaction.atomic():
        order = (locked_order(pk) if data is not None else get_object_or_404(m.PurchaseOrder, pk=pk)) if pk else m.PurchaseOrder(operator=request.user)
        if pk and (order.status not in (m.PurchaseStatus.DRAFT, m.PurchaseStatus.RETURNED) or has_activity(order)):
            raise PermissionDenied('已提交或已有下游业务，请先退回或走冲销。')
        initial = {'key': order.request_key,
            'operator_name': (request.user.get_full_name() or request.user.username) if not pk else order.operator_name,
            'revision_check': order.revision}
        initial_lines = []
        if issue_id is not None:
            group_id = request.GET.get('group', '')
            if source_id is not None or not all(value.isascii() and value.isdecimal() and len(value) <= 18
                                                for value in (issue_id, group_id)):
                raise PermissionDenied('领料需求来源无效。')
            sources = visible_requests(request.user)
            issue = get_object_or_404(sources.select_for_update() if data is not None else sources, pk=issue_id)
            group_index = int(group_id)
            if group_index >= len(issue.payload['groups']):
                raise PermissionDenied('领料需求分组不存在。')
            existing = issue.purchase_orders.filter(issue_group=group_index).first()
            if existing:
                return redirect('purchase_detail', pk=existing.pk)
            order.issue_request, order.issue_group = issue, group_index
            group = issue.payload['groups'][group_index]
            header = issue.payload['header']
            initial.update(key=purchase_key(issue, group_index), supplier=group['supplier'],
                note=f'来源领料需求 {issue.number}\n{header["usage_note"]}')
            if data is None:
                for row in group['rows']:
                    initial_lines.append({**row, 'purpose': header['usage_note'][:240], 'project': header['project']})
        if source_id is not None:
            check(may_create_purchase(request.user))
            if not source_id.isascii() or not source_id.isdecimal() or len(source_id) > 18:
                raise PermissionDenied('来源订单无效。')
            source = m.CustomerOrder.objects.all() if data is None else m.CustomerOrder.objects.select_for_update()
            order.customer_order = get_object_or_404(source, pk=source_id, status__in=document_states('procurement'))
            if data is None:
                supplier_id = request.GET.get('supplier', '0')
                if not supplier_id.isascii() or not supplier_id.isdecimal() or len(supplier_id) > 18:
                    raise PermissionDenied('供应商无效。')
                rows, _, _ = purchase_requirements(order.customer_order)
                group = [r for r in rows if r['can_buy'] and r['shortage'] and r['supplier_id'] == int(supplier_id)]
                if not group:
                    messages.info(request, '该组已没有建议补购的原料。')
                    return redirect('order_department_document', pk=source_id, department='procurement')
                initial['supplier'] = int(supplier_id) or None
                for row in group[:100]:
                    item = row['item']
                    initial_lines.append({'item': item.pk, 'spec': item.material_specification[:200], 'unit': item.unit,
                        'quantity': row['shortage'], 'purpose': f'客户订单 {order.customer_order.order_no}',
                        'product': row['products'][0].pk if len(row['products']) == 1 else None})
        form = PurchaseForm(data, instance=order, initial=initial)
        formset = Lines(data, instance=order, prefix='lines', initial=initial_lines)
        if initial_lines:
            formset.extra = len(initial_lines) - (1 if issue_id is not None else 0)
        if data is not None and form.is_valid() and formset.is_valid():
            supplier = form.cleaned_data['supplier']
            try:
                with transaction.atomic():
                    if pk and form.cleaned_data['revision_check'] != order.revision:
                        raise ValidationError('单据已被他人修改，请重新打开后编辑。')
                    if not pk:
                        if issue_id is not None and form.cleaned_data['key'] != initial['key']:
                            raise ValidationError('领料需求提交凭据无效，请重新打开采购单。')
                        duplicate = m.PurchaseOrder.objects.filter(request_key=form.cleaned_data['key']).first()
                        if duplicate:
                            return redirect('purchase_detail', pk=duplicate.pk)
                        order.request_key = form.cleaned_data['key']
                        order.order_no = m.DocSequence.next_no('CG')
                    else:
                        order.revision += 1
                    if supplier is None:
                        supplier = m.Supplier.objects.create(name=form.cleaned_data['supplier_new'],
                            code=m.DocSequence.next_no('GYS'))
                    order.supplier = supplier
                    if not order.terms:
                        order.terms = supplier.payment_terms
                    if issue_id is not None:
                        item_ids = {line.cleaned_data['item'].pk for line in formset.forms
                                    if line.cleaned_data and not line.cleaned_data.get('DELETE')}
                        items = lock_items(item_ids)
                        if any(i not in items or not items[i].is_active or items[i].kind != m.ItemKind.PURCHASED
                               for i in item_ids):
                            raise ValidationError('原料已停用或转类，请重新选择后保存。')
                    order.save()
                    formset.save()
                    if issue_id is not None:
                        audit(request.user, 'purchases', 'create_from_issue', [order.pk], order_no=order.order_no,
                              issue_request=order.issue_request.number, group=order.issue_group,
                              supplier=supplier.pk, lines=[{'item': line.item_id, 'quantity': str(line.quantity),
                                  'unit_price': str(line.unit_price), 'purpose': line.purpose} for line in order.lines.all()])
                messages.success(request, f'采购单 {order.order_no} 已保存。')
                return redirect('purchase_detail', pk=order.pk)
            except ProtectedError:
                form.add_error(None, '物料行已有历史出入库记录，不能删除，请保留该行。')
            except (ValidationError, IntegrityError) as exc:
                if not pk and isinstance(exc, IntegrityError):
                    duplicate = m.PurchaseOrder.objects.filter(request_key=form.cleaned_data['key']).first()
                    if duplicate:
                        return redirect('purchase_detail', pk=duplicate.pk)
                form.add_error(None, exc if isinstance(exc, ValidationError) else '供应商或提交记录已存在，请重新选择。')
    return render(request, 'inventory/purchases/edit.html', dict(form=form, formset=formset, order=order))


@login_required
def purchase_detail(request, pk):
    check(purchase_read(request.user))
    contract_print_enabled = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    fmt = request.GET.get('format')
    if fmt == 'print' and contract_print_enabled:
        # Use the same data and workbook as XLSX, without loading payment or shipment details.
        order = get_object_or_404(m.PurchaseOrder.objects.select_related('supplier').prefetch_related('lines__item'), pk=pk)
        try:
            return contract_print_response(order)
        except (ContractPrintError, OSError) as exc:
            logger.warning('Purchase contract PDF unavailable (order pk=%s): %s', order.pk, exc)
            response = render(request, 'inventory/purchases/print_error.html', {'order': order}, status=503)
            add_never_cache_headers(response)
            return response
    order = get_object_or_404(orders_with_activity(), pk=pk)
    if fmt == 'xlsx':
        return contract_response(order)
    stats = summarize(order)
    user = request.user
    evidence = visible_purchase_evidence(user, order.evidence.select_related('movement'))
    evidence_moves = [move for move in stats['movements'] if not (
        user.is_factory_purchase_only and move.kind in CUSTOMER_SHIPMENT_KINDS)]
    for move in stats['movements']:
        move.line = move.purchase_line
        move.can_confirm = move.state == State.PENDING and movement_signer(user, move)
        move.can_withdraw = movement_withdraw(user, move)
        move.can_retry = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and may_retry_move(user, move)
    submit_form = forms.Form()
    submit_form.fields['approver'] = signer_field(user, required=True)
    return render(request, 'inventory/purchases/detail.html', dict(order=order, s=stats,
        contract_print_enabled=contract_print_enabled,
        summary=zip(TOTAL_LABELS, (stats[key] for key in TOTAL_KEYS)),
        can_write=purchase_write(user), can_finance=user.is_finance_role,
        can_sales=user.can_view_sales_amount() or user.is_finance_role, approve=user.is_admin_role,
        editable=stats['editable'], submit_form=submit_form,
        can_sign=user.is_admin_role and (not order.approver_id or order.approver_id == user.pk),
        decisions=order.decisions.select_related('actor', 'approver'), evidence=evidence, evidence_moves=evidence_moves))


class ReasonForm(forms.Form):
    note = forms.CharField(label='意见 / 原因', max_length=200, required=False)


class DecisionForm(ReasonForm):
    revision = forms.IntegerField(min_value=1)


@login_required
@require_POST
def purchase_decide(request, pk, action):
    actor = request.user
    with transaction.atomic():
        order = locked_order(pk)
        old = order.status
        status = m.PurchaseStatus
        transitions = {
            'submit': ((status.DRAFT, status.RETURNED), status.PENDING, purchase_write(actor) or actor.is_admin_role),
            'approve': ((status.PENDING,), status.APPROVED, actor.is_admin_role),
            'return': ((status.PENDING, status.APPROVED), status.RETURNED, actor.is_admin_role),
            'cancel': ((status.DRAFT, status.RETURNED, status.PENDING, status.APPROVED), status.CANCELLED, actor.is_admin_role),
        }
        starts, target, allowed = transitions.get(action, ((), None, False))
        if action in ('approve', 'return') and old == status.PENDING and order.approver_id:
            allowed = allowed and actor.pk == order.approver_id and actor.is_active
        check(allowed)
        form = DecisionForm(request.POST)
        if action == 'submit':
            form.fields['approver'] = signer_field(actor, required=True)
        if not form.is_valid() or form.cleaned_data['revision'] != order.revision:
            messages.error(request, '单据版本、待签核人或意见无效，请打开最新单据核对后提交。')
            return redirect('purchase_detail', pk=pk)
        note = form.cleaned_data['note']
        if old not in starts or (action in ('return','cancel') and (not note or has_activity(order))):
            messages.error(request, '当前状态不能进行此操作；退回或取消须填写原因且没有有效下游业务。')
        elif not order.lines.exists():
            messages.error(request, '采购单没有物料明细。')
        else:
            if action == 'submit':
                order.approver = form.cleaned_data['approver']
            order.status = target
            order.revision += 1
            order.save(update_fields=['status', 'revision', 'approver'])
            m.PurchaseDecision.objects.create(order=order, status=target, revision=order.revision, actor=actor,
                                              note=note, approver=order.approver)
            from .internal_notices import purchase_decided
            purchase_decided(order, actor, note)
            messages.success(request, f'采购单状态：{order.get_status_display()}。')
    return redirect('purchase_detail', pk=pk)


class MoveForm(forms.Form):
    key = forms.UUIDField(widget=forms.HiddenInput)
    line = forms.ModelChoiceField(m.PurchaseLine.objects.none(), label='采购物料行')
    kind = forms.ChoiceField(label='办理方式')
    quantity = forms.DecimalField(label='实际数量', min_value=Decimal('0.001'), max_digits=14, decimal_places=3)
    event_date = forms.DateField(label='实际业务日期', widget=DATE)
    batch = forms.ModelChoiceField(m.PurchaseMovement.objects.none(), label='出库来源批次', required=False)
    warehouse = forms.CharField(label='仓库 / 库位备注', max_length=120, required=False)
    customer = forms.ModelChoiceField(m.Customer.objects.filter(is_active=True), label='直发或销售客户', required=False)
    customer_order = forms.ModelChoiceField(m.CustomerOrder.objects.all(), label='关联客户订单', required=False)
    source_reference = forms.CharField(label='供应商送货单号 / 运单号', max_length=64, required=False)
    note = forms.CharField(label='备注', max_length=200, required=False)

    def __init__(self, *args, order, action, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['line'].queryset = order.lines.select_related('item')
        self.fields['kind'].choices = [(Kind.RECEIVE, Kind.RECEIVE.label)] if action == 'receive' else [
            (k, k.label) for k in (Kind.INTERNAL, Kind.SALE, Kind.DIRECT)]
        batches = m.PurchaseMovement.objects.filter(line__order=order, kind=Kind.RECEIVE).select_related('line__item')
        self.fields['batch'].queryset = batches if self.is_bound else batches.filter(state=State.POSTED, stock_left__gt=0)
        self.fields['batch'].label_from_instance = lambda obj: f'{obj.document_no} · {obj.line.item} · 可用 {obj.stock_left}'
        if action == 'receive':
            self.fields['confirmed'] = forms.BooleanField(label='已核对供应商、实收数量和仓库，确认入库',
                error_messages={'required': '请确认已经收到货物，再登记入库。'})
            for key in ('kind','batch','customer','customer_order'):
                self.fields[key].widget = forms.HiddenInput()
        else:
            self.fields['warehouse'].widget = forms.HiddenInput()


def render_form(request, order, form, title, **extra):
    return render(request, 'inventory/purchases/action.html', dict(order=order, form=form, title=title, **extra))


@login_required
@require_http_methods(['GET', 'POST'])
def purchase_move_retry(request, pk):
    check(getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and purchase_write(request.user))
    move = get_object_or_404(m.PurchaseMovement.objects.select_related('line__order'), pk=pk)
    check(may_retry_move(request.user, move))
    return purchase_move(request, move.line.order_id, 'out', retry=move)


@login_required
def purchase_move(request, pk, action, *, retry=None):
    check(purchase_write(request.user) and action in ('receive', 'out'))
    order = get_object_or_404(m.PurchaseOrder, pk=pk, status=m.PurchaseStatus.APPROVED)
    title = '确认采购入库' if action == 'receive' else '采购出库 / 供应商直发'
    data = request.POST if request.method == 'POST' else None
    prefill = {'line': None}
    receive = action == 'receive'
    if retry:
        successor = m.PurchaseMovement.objects.filter(request_key=retry_move_key(retry), line=retry.line).first()
        if successor:
            return redirect(f'{reverse("purchase_detail", args=[order.pk])}#purchase-move-{successor.pk}')
        prefill = {field: getattr(retry, field) for field in (
            'line_id', 'batch_id', 'customer_id', 'customer_order_id', 'source_reference', 'quantity', 'note')}
        prefill = {field.removesuffix('_id'): value for field, value in prefill.items()}
    elif data is None:
        order = orders_with_activity().get(pk=order.pk)
        summarize(order)
        candidates = [line for line in order.lines.all() if not receive or line.to_allocate > 0]
        suggested = request.GET.get('line', '')
        line = next((line for line in candidates if str(line.pk) == suggested), None)
        if not receive and request.GET.get('batch'):
            found = next(((row, batch) for row in candidates for batch in row.batches
                          if str(batch.pk) == request.GET['batch']), None)
            if not found:
                messages.error(request, '该来源批次没有可用库存，请核对原采购单。')
                return redirect('purchase_detail', pk=pk)
            line, batch = found
            reserved = sum((row.quantity for row in batch.warehouse_issues.filter(state=State.PENDING)), ZERO)
            prefill.update(batch=batch, quantity=max(ZERO, batch.stock_left - reserved) or None)
        if line is None and len(candidates) == 1:
            line = candidates[0]
        if line is not None:
            prefill['line'] = line
            if receive:
                prefill['quantity'] = line.to_allocate
    form = MoveForm(data, order=order, action=action, initial=dict(key=uuid4(), **prefill,
        event_date=_today(), kind=retry.kind if retry else Kind.RECEIVE if receive else Kind.INTERNAL,
        warehouse='公司仓库' if action == 'receive' else ''))
    form.fields['approver'] = signer_field(request.user, sales=not receive, required=True)
    form.fields['approver'].help_text = ('采购入库由管理员签核后才能增加原料库存。' if receive else
        '内部领料选管理员；销售出库或直发选业务人员或管理员。')
    if retry:
        form.fields['line'].disabled = form.fields['kind'].disabled = True
    if data is not None and form.is_valid():
        try:
            with transaction.atomic():
                order = locked_order(pk)
                values = form.cleaned_data.copy()
                key = values.pop('key')
                values.pop('confirmed', None)
                if retry:
                    retry = m.PurchaseMovement.objects.select_related('line__order').get(pk=retry.pk)
                    check(may_retry_move(request.user, retry))
                    key = retry_move_key(retry)
                existing = m.PurchaseMovement.objects.filter(request_key=key, line__order=order).first()
                if existing:
                    if retry:
                        return redirect(f'{reverse("purchase_detail", args=[order.pk])}#purchase-move-{existing.pk}')
                    return redirect('purchase_detail', pk=pk)
                field_line = values.pop('line')
                field_batch = values.pop('batch')
                values['line'] = get_object_or_404(order.lines.select_related('item'), pk=field_line.pk)
                values['batch'] = m.PurchaseMovement.objects.get(pk=field_batch.pk) if field_batch else None
                move = m.PurchaseMovement(**values, request_key=key, actor=request.user)
                if move.kind in (Kind.RECEIVE, Kind.DIRECT) and move.batch_id:
                    raise ValidationError('入库或供应商直发不能指定公司库存批次。')
                if move.kind in (Kind.RECEIVE, Kind.INTERNAL) and (move.customer_id or move.customer_order_id):
                    raise ValidationError('入库或内部领料不能填写销售客户。')
                verify_move(move)
                if not movement_signer(move.approver, move):
                    raise ValidationError('待签核人不具备该办理方式的签核权限。')
                if move.event_date > _today():
                    raise ValidationError('实际业务日期不能晚于今天。')
                move.save()
                from .internal_notices import shipment_notice
                shipment_notice(move, request.user, replaces=retry)
            if retry:
                messages.success(request, '已重新提交签核，尚未出库或扣库存。')
                return redirect(f'{reverse("purchase_detail", args=[order.pk])}#purchase-move-{move.pk}')
            messages.success(request, '已提交签核，库存尚未变动。')
            return redirect('purchase_detail', pk=pk)
        except (ValidationError, ValueError, IntegrityError) as exc:
            form.add_error(None, exc if not isinstance(exc, IntegrityError) else '记录冲突，请重新核对后提交。')
    return render_form(request, order, form, '带原单重提采购出库 / 直发' if retry else title,
                       receipt_confirmation=receive, retry=retry)


class ConfirmForm(forms.Form):
    event_date = forms.DateField(label='实际发货日期', widget=DATE)
    sale_price = forms.DecimalField(label='实际销售单价', min_value=ZERO, max_digits=12, decimal_places=2)
    source_reference = forms.CharField(label='运单号 / 发货凭证编号', max_length=64, required=False)
    confirmed = forms.BooleanField(label='确认此批货物已实际发出')


@login_required
def purchase_shipments(request):
    check(sales_confirm(request.user) or purchase_write(request.user) or request.user.is_finance_role)
    moves = m.PurchaseMovement.objects.filter(kind__in=(Kind.SALE, Kind.DIRECT)).select_related(
        'line__item', 'line__order', 'customer', 'outbound')
    scope = request.GET.get('scope', 'pending')
    if scope not in (*State.values, 'all'):
        scope = State.PENDING
    if scope in State.values:
        moves = moves.filter(state=scope)
    page = Paginator(moves, 30).get_page(request.GET.get('page'))
    for move in page:
        move.can_confirm = move.state == State.PENDING and movement_signer(request.user, move)
    return render(request, 'inventory/purchases/shipments.html', dict(page=page, scope=scope, query=urlencode({'scope': scope}),
        can_confirm=sales_confirm(request.user), can_purchase=purchase_read(request.user),
        can_sales=request.user.can_view_sales_amount() or request.user.is_finance_role))


@login_required
@require_http_methods(['GET', 'POST'])
def purchase_ship_confirm(request, pk):
    move = get_object_or_404(m.PurchaseMovement.objects.select_related(
        'line__item', 'line__order', 'customer', 'customer_order'),
        pk=pk)
    check(movement_signer(request.user, move))
    receive = move.kind == Kind.RECEIVE
    internal = move.kind in (Kind.RECEIVE, Kind.INTERNAL)
    route = 'inbound_detail' if receive else 'issue_detail' if internal else 'delivery_detail'
    if move.state == State.POSTED:
        return redirect(route, pk=move.inbound_id if receive else move.outbound_id)
    if move.state == State.VOID:
        return redirect('purchase_detail', pk=move.line.order_id) if internal else redirect('purchase_shipments')
    returning = request.method == 'POST' and request.POST.get('action') == 'return'
    data = request.POST if request.method == 'POST' else None
    if returning or internal:
        form = ReasonForm(data)
        form.fields['note'].required = returning
    else:
        form = ConfirmForm(data, initial={'event_date': _today(), 'source_reference': move.source_reference})
        if move.approver_id:
            form.fields['note'] = ReasonForm.base_fields['note']
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                locked_order(move.line.order_id)
                move = m.PurchaseMovement.objects.select_for_update().get(pk=pk)
                check(movement_signer(request.user, move))
                if move.state == State.POSTED:
                    return redirect(route, pk=move.inbound_id if receive else move.outbound_id)
                if move.state != State.PENDING:
                    raise ValidationError('此业务申请已经撤回。')
                from .internal_notices import purchase_received, shipment_changed, shipment_notice
                move.approval_note = form.cleaned_data.get('note', '')
                if returning:
                    check(bool(move.approver_id))
                    void_move(move, request.user, move.approval_note)
                    shipment_notice(move, request.user, decision=InternalDecision.RETURNED)
                    messages.success(request, '已退回，库存未变动。')
                    return redirect('purchase_detail', pk=move.line.order_id) if internal else redirect('purchase_shipments')
                if not internal:
                    for field in ('event_date','sale_price','source_reference'):
                        setattr(move, field, form.cleaned_data[field])
                if move.event_date > _today():
                    raise ValidationError('实际业务日期不能晚于今天。')
                post_move(move, request.user)
                shipment_notice(move, request.user)
                if receive:
                    purchase_received(move, request.user)
                elif not internal:
                    shipment_changed(move.outbound, request.user, 'posted', related_users=(move.actor_id,))
            return redirect(route, pk=move.inbound_id if receive else move.outbound_id)
        except (ValidationError, ValueError, IntegrityError) as exc:
            form.add_error(None, exc if not isinstance(exc, IntegrityError) else '记录冲突，请重新核对后提交。')
    title = '签核采购入库' if receive else '签核采购领料出库' if internal else '确认实际发货'
    return render_form(request, move.line.order, form, title, move=move, sales_only=not internal,
                       named_approval=bool(move.approver_id), returning=returning, approve_receipt=receive)


class SignatureForm(forms.Form):
    signed_by = forms.CharField(label='客户签收人', max_length=100)


@login_required
@require_POST
def purchase_ship_sign(request, pk):
    from .internal_notices import shipment_changed
    from .production_workflow import refresh_order_stage
    from .table_services import audit

    revoke = request.POST.get('action') == 'revoke'
    enabled = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    check((enabled and request.user.is_admin_role) if revoke else sales_confirm(request.user))
    move = get_object_or_404(m.PurchaseMovement, pk=pk, kind__in=(Kind.SALE, Kind.DIRECT))
    form = SignatureForm(request.POST)
    with transaction.atomic():
        locked_order(move.line.order_id)
        move = m.PurchaseMovement.objects.select_for_update().get(pk=pk)
        if move.state != State.POSTED or not move.outbound_id:
            return redirect('purchase_shipments')
        delivery = m.OutboundOrder.objects.select_for_update().get(pk=move.outbound_id)
        parent = None
        if enabled and delivery.sales_order_no:
            parent = m.CustomerOrder.objects.select_for_update().filter(order_no=delivery.sales_order_no,
                                                                         customer_id=delivery.customer_id).first()
        if revoke and move.signed_at:
            reason = request.POST.get('reason', '').strip()
            if not reason or len(reason) > 200:
                messages.error(request, '请填写撤销签收的原因，最多 200 字。')
                return redirect('delivery_detail', pk=delivery.pk)
            audit(request.user, 'deliveries', '撤销签收', [delivery.pk], reason=reason, signed_by=move.signed_by,
                  signed_at=move.signed_at.isoformat())
            move.signed_at, move.signed_by = None, ''
            move.save(update_fields=['signed_at', 'signed_by'])
            shipment_changed(delivery, request.user, 'signature_revoked', related_users=(move.actor_id,))
        elif not revoke and not move.signed_at:
            if not form.is_valid():
                messages.error(request, '请输入签收人（最多 100 字）。')
                return redirect('delivery_detail', pk=delivery.pk)
            move.signed_at = timezone.now()
            move.signed_by = form.cleaned_data['signed_by']
            move.save(update_fields=['signed_at', 'signed_by'])
            if enabled:
                audit(request.user, 'deliveries', '登记签收', [delivery.pk], signed_by=move.signed_by,
                      signed_at=move.signed_at.isoformat())
            shipment_changed(delivery, request.user, 'signed', related_users=(move.actor_id,))
        else:
            return redirect('delivery_detail', pk=delivery.pk)
        if parent:
            refresh_order_stage(parent)
    return redirect('delivery_detail', pk=delivery.pk)


@login_required
@require_http_methods(['GET', 'POST'])
def purchase_move_void(request, pk):
    move = get_object_or_404(m.PurchaseMovement, pk=pk)
    check(movement_withdraw(request.user, move))
    if request.method == 'GET':
        form = ReasonForm()
        form.fields['note'].required = True
        receipt_void = move.kind == Kind.RECEIVE and move.state == State.POSTED
        return render_form(request, move.line.order, form, '冲销入库并退回待入库' if receipt_void else '撤回或冲销',
                           move=move, receipt_void=receipt_void)
    with transaction.atomic():
        order = locked_order(move.line.order_id)
        # The header lock serializes postings for this order; only batched stock
        # changes also require the Item lock, which _post takes before allocation.
        move = m.PurchaseMovement.objects.get(pk=pk)
        check(movement_withdraw(request.user, move))
        form = ReasonForm(request.POST)
        if not form.is_valid() or not form.cleaned_data['note']:
            messages.error(request, '撤回或冲销必须填写原因。')
        else:
            try:
                with transaction.atomic():
                    void_move(move, request.user, form.cleaned_data['note'])
                    from .internal_notices import shipment_notice
                    shipment_notice(move, request.user)
                messages.success(request, '记录已冲销或撤回，保留原单号及操作记录。')
            except (ValidationError, ValueError) as exc:
                messages.error(request, '；'.join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
    return redirect('purchase_detail', pk=order.pk)


class PaymentForm(forms.ModelForm):
    key = forms.UUIDField(widget=forms.HiddenInput)
    prepay = forms.BooleanField(label='超出已确认应付的部分，确认为预付款', required=False)

    class Meta:
        model = m.SupplierPayment
        fields = ('pay_date', 'amount', 'method', 'note')
        widgets = {'pay_date': DATE}


class InvoiceForm(forms.ModelForm):
    class Meta:
        model = m.SupplierInvoice
        fields = ('inbound_order', 'invoice_no','invoice_date','invoice_type','amount','tax_amount','note')
        widgets = {'invoice_date': DATE}

    def __init__(self, *args, order, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['invoice_no'].required = True
        self.fields['inbound_order'].queryset = m.InboundOrder.objects.filter(purchase_movement__line__order=order,
                                                                             purchase_movement__state=State.POSTED)
        self.fields['inbound_order'].empty_label = '登记至整张采购单'
        self.fields['amount'].min_value = Decimal('0.01')

    def clean(self):
        data = super().clean()
        amount_value, tax = data.get('amount'), data.get('tax_amount')
        if amount_value is not None and amount_value <= ZERO:
            self.add_error('amount', '发票金额必须大于零。')
        if tax is not None and amount_value is not None and not ZERO <= tax <= amount_value:
            self.add_error('tax_amount', '税额须在 0 与价税合计之间。')
        return data


@login_required
def purchase_financial(request, pk, kind):
    check(request.user.is_finance_role and kind in ('payment', 'invoice'))
    order = get_object_or_404(m.PurchaseOrder, pk=pk, status=m.PurchaseStatus.APPROVED)
    data = request.POST if request.method == 'POST' else None
    payment = kind == 'payment'
    invoice_initial = {'invoice_date': _today()}
    batch = request.GET.get('inbound', '')
    if not payment and data is None and batch.isascii() and batch.isdecimal() and len(batch) <= 18:
        invoice_initial['inbound_order'] = m.InboundOrder.objects.filter(pk=int(batch),
            purchase_movement__line__order=order, purchase_movement__state=State.POSTED).first()
    form = (PaymentForm(data, initial={'key': uuid4(), 'pay_date': _today()}) if payment else
            InvoiceForm(data, order=order, initial=invoice_initial))
    if data is not None and form.is_valid():
        try:
            with transaction.atomic():
                order = locked_order(pk)
                if order.status != m.PurchaseStatus.APPROVED:
                    raise ValidationError('只有已签字的采购单可以登记财务凭证。')
                stats = summarize(order)
                obj = form.save(commit=False)
                obj.purchase_order = order
                obj.operator = request.user
                if payment:
                    obj.request_key = form.cleaned_data['key']
                    if order.payments.filter(request_key=obj.request_key).exists():
                        return redirect('purchase_detail', pk=pk)
                    if obj.pay_date > _today():
                        raise ValidationError({'pay_date': '实际付款日期不能晚于今天。'})
                    if obj.amount + stats['paid'] > stats['ordered']:
                        raise ValidationError({'amount': '累计付款不能超过采购单金额。'})
                    if obj.amount > stats['owed'] and not form.cleaned_data['prepay']:
                        raise ValidationError({'prepay': '超出已确认应付的部分，请明确确认为预付款。'})
                else:
                    if not order.invoice_required:
                        raise ValidationError('该采购单标记为不需发票。')
                    m.Supplier.objects.select_for_update().get(pk=order.supplier_id)
                    obj.supplier_id = order.supplier_id
                    if m.SupplierInvoice.objects.filter(supplier_id=order.supplier_id,
                                                        invoice_no__iexact=obj.invoice_no).exists():
                        raise ValidationError({'invoice_no': '该供应商已登记同一发票号码，请勿重复。'})
                    if obj.amount + stats['invoiced'] > stats['ordered']:
                        raise ValidationError({'amount': '累计发票金额不能超过采购单金额。'})
                    if obj.inbound_order_id:
                        batch = get_object_or_404(m.InboundOrder, pk=obj.inbound_order_id,
                            purchase_movement__line__order=order, purchase_movement__state=State.POSTED)
                        allocated = sum((i.amount for i in batch.invoices.all()), ZERO)
                        if obj.amount + allocated > batch.total_amount.quantize(Decimal('0.01')):
                            raise ValidationError({'amount': '累计发票金额不能超过本入库批次金额。'})
                obj.save()
            messages.success(request, '已登记付款。' if payment else '已登记进项发票。')
            return redirect('purchase_detail', pk=pk)
        except ValidationError as exc:
            if hasattr(exc, 'message_dict'):
                for field, errors in exc.message_dict.items():
                    form.add_error(field, errors)
            else:
                form.add_error(None, exc)
        except IntegrityError:
            form.add_error(None, '此凭证已提交，请刷新采购单核对。')
    return render_form(request, order, form, '登记供应商付款' if payment else '登记供应商发票')


@login_required
@require_POST
def purchase_financial_correct(request, pk, kind, entry):
    check(request.user.is_finance_role and kind in ('payment', 'invoice'))
    with transaction.atomic():
        order = locked_order(pk)
        form = ReasonForm(request.POST)
        if not form.is_valid() or not form.cleaned_data['note']:
            messages.error(request, '更正必须填写原因。')
        else:
            obj = get_object_or_404(order.payments if kind == 'payment' else order.invoices, pk=entry)
            from .table_services import audit
            audit(request.user, '采购财务凭证', '更正撤销', [obj.pk],
                  purchase=order.order_no, kind=kind, reason=form.cleaned_data['note'])
            obj.delete()
            messages.success(request, '已撤销误录凭证，原记录与原因已记入审计日志。')
    return redirect('purchase_detail', pk=pk)


@login_required
@require_POST
def purchase_attachment(request, pk):
    order = get_object_or_404(m.PurchaseOrder, pk=pk)
    movement = None
    movement_id = request.POST.get('movement')
    if movement_id:
        if not movement_id.isascii() or not movement_id.isdigit():
            raise PermissionDenied('无效附件归属。')
        movement = get_object_or_404(m.PurchaseMovement, pk=movement_id, line__order=order)
    customer_shipment = bool(movement and movement.kind in CUSTOMER_SHIPMENT_KINDS)
    check(not (customer_shipment and request.user.is_factory_purchase_only))
    sales_access = customer_shipment and sales_confirm(request.user)
    check(purchase_write(request.user) or request.user.is_finance_role or sales_access)
    upload = request.FILES.get('file')
    if not upload or not 0 < upload.size <= MAX_UPLOAD:
        messages.error(request, '请选择有效文件，单个附件最多 25 MB。')
    else:
        m.PurchaseEvidence.objects.create(order=order, movement=movement, file=upload,
            original_name=Path(upload.name).name[:255], actor=request.user)
        messages.success(request, '凭证已上传。')
    if sales_access and not purchase_read(request.user):
        return redirect('delivery_detail', pk=movement.outbound_id) if movement.outbound_id else redirect('purchase_shipments')
    return redirect('purchase_detail', pk=pk)


@login_required
def purchase_attachment_download(request, pk):
    evidence = get_object_or_404(m.PurchaseEvidence.objects.select_related('movement'), pk=pk)
    customer_shipment = bool(evidence.movement and evidence.movement.kind in CUSTOMER_SHIPMENT_KINDS)
    check(not (customer_shipment and request.user.is_factory_purchase_only))
    check(purchase_read(request.user) or (customer_shipment and sales_confirm(request.user)))
    try:
        stream = evidence.file.open()
    except FileNotFoundError:
        from django.http import Http404
        raise Http404('附件文件不存在。') from None
    response = FileResponse(stream, as_attachment=True, filename=evidence.original_name)
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
def purchase_legacy(request):
    check(purchase_read(request.user))
    scope = request.GET.get('scope', '')
    orders = m.InboundOrder.objects.filter(purchase_movement__isnull=True).select_related('supplier').prefetch_related('lines__item')
    if scope == 'missing':
        orders = orders.filter(supplier__isnull=True)
    supplier_id = request.GET.get('supplier', '')
    if supplier_id.isascii() and supplier_id.isdigit():
        orders = orders.filter(supplier_id=supplier_id)
    page = Paginator(orders, 25).get_page(request.GET.get('page'))
    return render(request, 'inventory/purchases/legacy.html', dict(page=page, scope=scope, supplier=supplier_id,
        query=urlencode({'scope': scope, 'supplier': supplier_id})))
