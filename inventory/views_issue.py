"""领料模块：领料出库单（物料从仓库领出，装到项目/设备上，不归还）

和采购入库对应：入库是物料进来，领料是物料出去。
领料单上「使用项目」「客户」都是**选填** —— 知道给哪个项目、哪个客户做就填上，
临时领用、备件、研发试用不填也能出库。
"""
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.forms import inlineformset_factory
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from accounts.departments import can_edit_raw_issue

from .line_forms import ItemSelect, RawIssueLineForm
from .models import (
    BomLine, Customer, DocSequence, Item, ItemKind, LedgerType, OutboundKind,
    OutboundLine, OutboundOrder, StockLedger,
)


def _user_display(user):
    """经办人/领用人显示名，避免模板里链式 default 在 None 上炸"""
    if not user:
        return '-'
    return user.get_full_name() or user.username


# ======================================================================
# 表单
# ======================================================================
class IssueStockSelect(ItemSelect):
    def create_option(self, *args, **kwargs):
        option = super().create_option(*args, **kwargs)
        item = getattr(option['value'], 'instance', None)
        if item is not None:
            stock = format(item.issue_stock or Decimal(0), 'f')
            if '.' in stock:
                stock = stock.rstrip('0').rstrip('.')
            option['attrs']['data-stock'] = stock
            option['label'] = f'{option["label"]} · 库存 {stock} {item.unit}'
        return option


class IssueLineForm(RawIssueLineForm):
    def __init__(self, *args, show_price=True, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            field = self.fields['item']
            field.widget = IssueStockSelect(attrs={'data-quick-table': 'issue-raw'})
            field.queryset = field.queryset.annotate(issue_stock=Sum('ledger__change_qty'))
        if not show_price:
            self.fields['unit_price'].disabled = True


class IssueOrderForm(forms.ModelForm):
    """领料单抬头；可选关联历史履约档案，设备关联系统保留。"""

    class Meta:
        model = OutboundOrder
        fields = ('project', 'customer', 'receiver', 'outbound_date', 'operator_name', 'usage_note')
        labels = {
            'customer': '客户', 'receiver': '领用人',
            'outbound_date': '领料日期', 'usage_note': '用途说明',
        }
        widgets = {'usage_note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['project'].label = '历史履约档案（选填）'
        self.fields['project'].required = False
        self.fields['customer'].queryset = Customer.objects.filter(is_active=True)
        self.fields['customer'].required = False
        self.fields['customer'].empty_label = '（不指定客户）'
        self.fields['customer'].help_text = '选填：这批料是给哪个客户做的'

        self.fields['receiver'].required = False
        self.fields['receiver'].empty_label = '（不指定）'
        self.fields['usage_note'].required = False

    def clean(self):
        return super().clean()


IssueLineFormSet = inlineformset_factory(
    OutboundOrder, OutboundLine,
    form=IssueLineForm, extra=3, can_delete=True,
    labels={'item': '物料', 'quantity': '数量', 'unit_price': '成本单价',
            'remark': '备注'},
)


# ======================================================================
# 列表 / 新建 / 详情 / 改抬头
# ======================================================================
def _with_display(orders):
    for o in orders:
        o.operator_display = _user_display(o.operator)
        o.receiver_display = _user_display(getattr(o, 'receiver', None))
    return orders


@login_required
def issue_list(request):
    """领料出库单列表：可按项目、客户、日期、关键词筛选"""
    q = request.GET.get('q', '').strip()
    project_id = request.GET.get('project', '')
    customer_id = request.GET.get('customer', '')
    date_from = request.GET.get('from', '')
    date_to = request.GET.get('to', '')

    qs = (OutboundOrder.objects
          .filter(outbound_type=OutboundKind.PROJECT)
          .select_related('project', 'customer', 'device', 'operator', 'receiver')
          .prefetch_related(Prefetch(
              'lines', queryset=OutboundLine.objects.select_related('item')))
          .order_by('-outbound_date', '-id'))
    if q:
        qs = qs.filter(Q(order_no__icontains=q) |
                       Q(usage_note__icontains=q) |
                       Q(project__name__icontains=q) |
                       Q(project__code__icontains=q) |
                       Q(customer__name__icontains=q) |
                       Q(receiver__first_name__icontains=q) |
                       Q(receiver__username__icontains=q) |
                       Q(lines__item__code__icontains=q) |
                       Q(lines__item__name__icontains=q)).distinct()
    if project_id:
        qs = qs.filter(project_id=project_id)
    if customer_id:
        qs = qs.filter(customer_id=customer_id)
    if date_from:
        qs = qs.filter(outbound_date__gte=date_from)
    if date_to:
        qs = qs.filter(outbound_date__lte=date_to)

    from projects.models import Project
    orders = _with_display(list(qs[:500]))
    for order in orders:
        order.material_summary = '；'.join(
            f'{line.item.code} {line.item.name} × {line.quantity}'
            for line in order.lines.all()
        ) or '无明细'
    return render(request, 'inventory/issue_list.html', {
        'orders': orders,
        'projects': Project.objects.all(),
        'customers': Customer.objects.filter(is_active=True),
        'keyword': q, 'selected_project': project_id,
        'selected_customer': customer_id,
        'date_from': date_from, 'date_to': date_to,
        'count': qs.count(),
        'total_qty': sum((o.total_qty for o in orders), 0),
    })


@login_required
def issue_create(request):
    """新建领料单：选物料和数量，库存不足整单拒绝"""
    if not request.user.can_outbound():
        messages.error(request, '没有领料出库权限')
        return redirect('issue_list')

    from projects.models import Project
    selected_project = Project.objects.filter(
        pk=request.GET.get('project')).first() if request.method == 'GET' else None
    preset_product = None
    initial_lines = []
    preset_valid = False
    if request.method == 'GET' and request.GET.get('product'):
        preset_product = Item.objects.filter(
            pk=request.GET.get('product'), kind=ItemKind.FINISHED,
            is_active=True).first()
        if preset_product:
            try:
                factor = Decimal(request.GET.get('quantity', '1'))
            except (InvalidOperation, TypeError):
                factor = Decimal('0')
            if factor > 0:
                preset_valid = True
                initial_lines = [
                    {'item': row.component_id,
                     'quantity': row.quantity * factor,
                     'remark': row.remark}
                    for row in BomLine.objects.filter(
                        product=preset_product).order_by('id')
                ]
    order = OutboundOrder(operator=request.user,
                          outbound_type=OutboundKind.PROJECT,
                          project=selected_project)
    form = IssueOrderForm(request.POST or None, instance=order)
    show_price = request.user.can_view_purchase_price()
    formset = IssueLineFormSet(
        request.POST or None, instance=order, prefix='lines',
        form_kwargs={'show_price': show_price}, initial=initial_lines)

    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        order = form.save(commit=False)
        order.operator = request.user
        order.outbound_type = OutboundKind.PROJECT
        order.order_no = DocSequence.next_no('CK')
        order.save()
        formset.instance = order
        lines = [l for l in formset.save() if l.quantity]
        if not lines:
            order.delete()
            messages.error(request, '请至少添加一条领料明细')
        else:
            try:
                StockLedger.apply_outbound(order, lines, operator=request.user)
            except ValueError as e:
                order.delete()
                messages.error(request, str(e))
            else:
                messages.success(
                    request, f'领料单 {order.order_no} 已保存，库存已扣减')
                return redirect('issue_detail', pk=order.pk)

    return render(request, 'inventory/issue_form.html', {
        'form': form, 'formset': formset, 'title': '新建领料出库单',
        'show_price': show_price, 'preset_product': preset_product,
        'preset_line_count': len(initial_lines), 'preset_valid': preset_valid,
    })


@login_required
def issue_detail(request, pk):
    order = get_object_or_404(
        OutboundOrder.objects.select_related(
            'project', 'customer', 'device', 'operator', 'receiver'),
        pk=pk, outbound_type=OutboundKind.PROJECT)
    order.operator_display = _user_display(order.operator)
    order.receiver_display = _user_display(order.receiver)
    order.can_view_prices = request.user.can_view_material_cost()
    from .table_services import managed_purchase_record, production_record_guard
    can_edit = (can_edit_raw_issue(request.user, order) and not managed_purchase_record(order)
                and not production_record_guard(order))
    return render(request, 'inventory/issue_detail.html', {
        'order': order,
        'lines': order.lines.select_related('item'),
        'can_edit_issue': can_edit,
    })


@login_required
def issue_edit(request, pk):
    """改单抬头和明细，库存按净差额补记流水。"""
    if not request.user.can_outbound():
        messages.error(request, '没有领料出库权限')
        return redirect('issue_list')
    order = get_object_or_404(
        OutboundOrder.objects.select_related('project', 'customer', 'device',
                                             'operator', 'receiver'),
        pk=pk, outbound_type=OutboundKind.PROJECT)
    before = {}
    for line in order.lines.all():
        before[line.pk] = (line.item_id, line.quantity)
    form = IssueOrderForm(request.POST or None, instance=order)
    show_price = request.user.can_view_purchase_price()
    formset = IssueLineFormSet(
        request.POST or None, instance=order, prefix='lines',
        form_kwargs={'show_price': show_price})
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        changed = formset.save(commit=False)
        try:
            with transaction.atomic():
                form.save()
                for line in formset.deleted_objects:
                    line.delete()
                for line in changed:
                    line.order = order
                    line.save()
                if not order.lines.exists():
                    raise ValueError('请至少保留一条领料明细')
                after = {line.pk: (line.item_id, line.quantity)
                         for line in order.lines.all()}
                net = {}
                for key, (item_id, quantity) in before.items():
                    net[item_id] = net.get(item_id, 0) + quantity
                for key, (item_id, quantity) in after.items():
                    net[item_id] = net.get(item_id, 0) - quantity
                for item_id, stock_change in net.items():
                    if stock_change:
                        StockLedger._post(
                            item=Item.objects.get(pk=item_id),
                            change_qty=stock_change,
                            ledger_type=LedgerType.ADJUST,
                            ref_type='issue_edit', ref_id=order.pk,
                            ref_no=order.order_no, operator=request.user,
                            note='领料单明细更正',
                        )
        except ValueError as exc:
            messages.error(request, f'修改未保存：{exc}')
        else:
            messages.success(request, '领料单及明细已更新，库存已按差额调整')
            return redirect('issue_detail', pk=order.pk)
    return render(request, 'inventory/issue_form.html', {
        'form': form, 'formset': formset,
        'title': f'编辑领料单 {order.order_no}', 'is_edit': True,
        'order': order, 'show_price': show_price,
    })


@login_required
@require_POST
def issue_delete(request, pk):
    """
    删除（作废）领料单 —— 只有管理员。

    领料是出库，作废就是把料退回仓库：先按整单数量反记一笔正数流水，
    再删单据。台账里留一条「领料单作废」记录，可追溯。
    """
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除领料单')
        return redirect('issue_list')

    from .table_services import audit, delete_record
    try:
        with transaction.atomic():
            order = get_object_or_404(OutboundOrder.objects.select_for_update(), pk=pk,
                                      outbound_type=OutboundKind.PROJECT)
            no = order.order_no
            delete_record(order, request.user)
            audit(request.user, 'issues', 'void', [pk], order_no=no)
    except (ValidationError, ValueError) as exc:
        messages.error(request, exc.messages[0] if isinstance(exc, ValidationError) else str(exc))
        return redirect('issue_detail', pk=pk)

    messages.success(request, f'领料单 {no} 已删除，料已退回库存')
    return redirect('issue_list')


@login_required
def issue_export(request):
    """导出领料记录（含项目、客户、设备、用途）"""
    import io

    from openpyxl import Workbook

    from .views import _excel_response, _write_header, _today, THIN_BORDER

    wb = Workbook()
    ws = wb.active
    ws.title = '领料记录'
    headers = ['领料单号', '领料日期', '使用项目', '客户', '使用设备',
               '物料编码', '物料名称', '数量', '单位', '领用人', '经办人', '用途说明']
    widths = [20, 12, 28, 26, 22, 16, 24, 10, 8, 12, 12, 40]
    _write_header(ws, headers, widths)

    lines = (OutboundLine.objects
             .filter(order__outbound_type=OutboundKind.PROJECT)
             .select_related('order', 'item', 'order__project', 'order__customer',
                             'order__device', 'order__receiver', 'order__operator')
             .order_by('-order__outbound_date', '-id'))

    for row, ln in enumerate(lines, start=2):
        o = ln.order
        values = [
            o.order_no, o.outbound_date,
            f'{o.project.code} {o.project.name}' if o.project else '',
            o.customer.name if o.customer else '',
            o.device.name if o.device else '',
            ln.item.code, ln.item.name, ln.quantity, ln.item.unit,
            _user_display(o.receiver), _user_display(o.operator),
            o.usage_note,
        ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v).border = THIN_BORDER

    return _excel_response(wb, f'领料记录_{_today():%Y%m%d}.xlsx')
