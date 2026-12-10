"""采购模块：供应商、采购入库单"""
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Prefetch, Q, Sum
from django.forms import inlineformset_factory
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .line_forms import InboundLineForm, OutboundLineForm
from .purchase_services import purchase_read
from .models import (
    AssemblyOrder, DocSequence, InboundLine, InboundOrder, Item, ItemKind,
    LedgerType, OutboundKind, OutboundLine, OutboundOrder, StockLedger, Supplier, SupplierReturnRecord,
    inbound_stock_delta,
)


def _user_display(user):
    """经办人/领用人显示名，避免模板里链式 default 在 None 上炸"""
    if not user:
        return '-'
    return user.get_full_name() or user.username




def _today():
    return timezone.localdate() if timezone.is_aware(timezone.now()) else timezone.now().date()


def _perm(request, action):
    """采购相关操作权限：管理员、采购"""
    if not request.user.can_manage_items():
        messages.error(request, f'只有管理员和采购可以{action}')
        return False
    return True


# ======================================================================
# 供应商
# ======================================================================
class SupplierForm(forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ('code', 'name', 'short_name', 'contact_person', 'phone',
                  'mobile', 'email', 'address', 'website', 'bank_info',
                  'tax_no', 'payment_terms', 'note', 'is_active')
        widgets = {'note': forms.Textarea(attrs={'rows': 2})}


@login_required
def procurement_home(request):
    """采购首页：采购件库存 + 最近入库"""
    stock_map = {r['item_id']: r['s'] or 0 for r in
                 StockLedger.objects.values('item_id').annotate(s=Sum('change_qty'))}
    items = Item.objects.select_related('category', 'supplier').filter(
        kind=ItemKind.PURCHASED)
    low = [it for it in items if stock_map.get(it.pk, 0) <= it.min_stock]
    recent = list(InboundOrder.objects.select_related('supplier', 'operator')
                  .prefetch_related(Prefetch('lines', queryset=InboundLine.objects.select_related('item')))
                  .order_by('-id')[:10])
    for order in recent:
        order.operator_display = _user_display(order.operator)
        items_on_receipt = {line.item_id: line.item for line in order.lines.all()}
        order.material_count = len(items_on_receipt)
        if order.material_count == 1:
            order.preview_material = next(iter(items_on_receipt.values()))

    # 应付账款概览（仅管理员/采购可见）
    payable = None
    if request.user.can_view_purchase_price():
        from .models import PurchaseOrder, PurchaseStatus
        from .purchase_services import orders_with_activity, summarize
        all_orders = list(InboundOrder.objects.filter(purchase_movement__isnull=True).prefetch_related('lines'))
        overdue = [o for o in all_orders if o.is_overdue]
        purchase_stats = [(o, summarize(o)) for o in orders_with_activity(PurchaseOrder.objects.filter(status=PurchaseStatus.APPROVED))]
        new_overdue = [s['owed'] for o, s in purchase_stats if s['owed'] and o.due_date and o.due_date < _today()]
        payable = {
            'unpaid': sum((o.unpaid_amount for o in all_orders), Decimal('0')) + sum((s['owed'] for _, s in purchase_stats), Decimal('0')),
            'overdue_amount': sum((o.unpaid_amount for o in overdue),
                                  Decimal('0')) + sum(new_overdue, Decimal('0')),
            'overdue_count': len(overdue) + len(new_overdue),
        }

    return render(request, 'inventory/procurement/home.html', {
        'item_count': items.count(),
        'low_count': len(low),
        'low_items': low[:10],
        'supplier_count': Supplier.objects.filter(is_active=True).count(),
        'inbound_count': InboundOrder.objects.count(),
        'month_inbound': InboundOrder.objects.filter(
            inbound_date__year=_today().year,
            inbound_date__month=_today().month).count(),
        'purchase_qty': StockLedger.objects.filter(
            ledger_type=LedgerType.INBOUND).aggregate(s=Sum('change_qty'))['s'] or 0,
        'recent': recent,
        'payable': payable,
        'can_read_purchases': purchase_read(request.user),
    })


@login_required
def supplier_list(request):
    keyword = request.GET.get('q', '').strip()
    sups = Supplier.objects.all()
    if keyword:
        sups = sups.filter(
            Q(name__icontains=keyword) | Q(short_name__icontains=keyword) |
            Q(contact_person__icontains=keyword) | Q(phone__icontains=keyword) |
            Q(mobile__icontains=keyword) | Q(address__icontains=keyword))
    show_amounts = request.user.can_view_purchase_price()
    rows = []
    for s in sups.prefetch_related('items', 'inbound_orders__lines'):
        orders = list(s.inbound_orders.all())
        row = {
            'sup': s,
            'item_count': s.items.count(),
            'order_count': len(orders),
        }
        if show_amounts:
            amount = sum((line.quantity * (line.unit_price or Decimal('0.00'))
                          for order in orders for line in order.lines.all()),
                         Decimal('0.00'))
            paid = sum((order.paid_amount or Decimal('0.00') for order in orders),
                       Decimal('0.00'))
            row.update({'amount': amount, 'unpaid': amount - paid})
        rows.append(row)
    return render(request, 'inventory/procurement/supplier_list.html',
                  {'rows': rows, 'keyword': keyword,
                   'show_amounts': show_amounts})


@login_required
def supplier_create(request):
    if not _perm(request, '维护供应商'):
        return redirect('/procurement/')
    form = SupplierForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        s = form.save()
        messages.success(request, f'供应商「{s.name}」已创建')
        return redirect('supplier_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': '新建供应商', 'back': 'supplier_list', 'reuse_key': 'suppliers',})


@login_required
def supplier_edit(request, pk):
    if not _perm(request, '维护供应商'):
        return redirect('/procurement/')
    sup = get_object_or_404(Supplier, pk=pk)
    form = SupplierForm(request.POST or None, instance=sup)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'供应商「{sup.name}」已更新')
        return redirect('supplier_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': f'编辑供应商：{sup.name}', 'back': 'supplier_list'})


@login_required
@require_POST
def supplier_delete(request, pk):
    """删除供应商 —— 只有管理员；被入库单或物料引用过则改为停用"""
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除供应商')
        return redirect('supplier_list')
    sup = get_object_or_404(Supplier, pk=pk)
    label = f'「{sup.name}」'

    usage = []
    if sup.inbound_orders.exists():
        usage.append(f'{sup.inbound_orders.count()} 张入库单')
    if sup.items.exists():
        usage.append(f'{sup.items.count()} 个物料的默认供应商')
    if usage:
        if sup.is_active:
            sup.is_active = False
            sup.save(update_fields=['is_active'])
            messages.warning(
                request,
                f'供应商{label}已被 {"、".join(usage)} 引用，不能删除，'
                f'已改为「停用」：新建单据时下拉框不再出现，历史单据照常可查。')
        else:
            messages.info(request, f'供应商{label}已经是停用状态')
    else:
        sup.delete()
        messages.success(request, f'供应商{label}已删除')
    return redirect('supplier_list')


# ======================================================================
# 入库单（采购收货）
# ======================================================================
InboundLineFormSet = inlineformset_factory(
    InboundOrder, InboundLine,
    form=InboundLineForm,
    extra=3, can_delete=True,
    labels={'item': '物料', 'quantity': '数量', 'unit_price': '单价',
            'remark': '备注'},
)


class InboundOrderForm(forms.ModelForm):
    supplier_new = forms.CharField(
        label='新增供应商', required=False, max_length=200,
        help_text='没有合适选项时填写名称，将自动加入供应商列表')

    class Meta:
        model = InboundOrder
        fields = ('supplier', 'purchase_no', 'receipt_no', 'inbound_date', 'operator_name', 'note')
        labels = {'supplier': '供应商', 'purchase_no': '采购单号',
                  'receipt_no': '送货单号', 'inbound_date': '入库日期',
                  'note': '备注'}
        widgets = {'note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['supplier'].required = False
        self.fields['supplier'].queryset = Supplier.objects.filter(is_active=True)
        self.fields['supplier'].empty_label = '选择已有供应商'

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('supplier') and cleaned.get('supplier_new', '').strip():
            raise forms.ValidationError('请选择已有供应商，或填写新供应商名称，不能同时填写。')
        return cleaned


@login_required
def inbound_list(request):
    q = request.GET.get('q', '').strip()
    sup = request.GET.get('supplier', '')
    date_from = request.GET.get('from', '')
    date_to = request.GET.get('to', '')
    qs = (InboundOrder.objects.select_related('supplier', 'operator')
          .prefetch_related('lines__item'))
    if q:
        qs = qs.filter(Q(order_no__icontains=q) | Q(purchase_no__icontains=q) |
                       Q(receipt_no__icontains=q) | Q(supplier__name__icontains=q) |
                       Q(note__icontains=q) |
                       Q(lines__item__name__icontains=q) |
                       Q(lines__item__code__icontains=q))
    if sup:
        qs = qs.filter(supplier_id=sup)
    if date_from:
        qs = qs.filter(inbound_date__gte=date_from)
    if date_to:
        qs = qs.filter(inbound_date__lte=date_to)
    if q:
        qs = qs.distinct()

    orders = list(_with_display(qs[:500]))
    # 给每张单补上「物料名称」摘要，列表里一眼能看出进了什么
    for o in orders:
        lines = list(o.lines.all())
        names = [f'{l.item.name}×{l.quantity}' for l in lines]
        o.item_summary = '、'.join(names[:3])
        if len(names) > 3:
            o.item_summary += f' 等 {len(names)} 种'
        o.item_count = len(names)
        o.price_lines = lines

    show_price = request.user.can_view_purchase_price()
    if show_price:
        for o in orders:
            o.display_price_lines = o.price_lines

    def _totals(ids):
        """按给定单据 id 列表算合计（数量/金额/已付/未付）"""
        agg = InboundLine.objects.filter(order_id__in=ids).aggregate(
            qty=Sum('quantity'),
            amount=Sum(ExpressionWrapper(
                F('quantity') * F('unit_price'),
                output_field=DecimalField(max_digits=16, decimal_places=2))))
        t = {
            'count': len(ids),
            'qty': agg['qty'] or 0,
            'amount': agg['amount'] or Decimal('0.00'),
        }
        if show_price:
            paid = (InboundOrder.objects.filter(id__in=ids)
                    .aggregate(s=Sum('paid_amount'))['s'] or Decimal('0'))
            t['paid'] = paid
            t['unpaid'] = (t['amount'] - paid).quantize(Decimal('0.01'))
        return t

    # 两个合计：本页（当前显示的这些）+ 全部（所有筛选结果，给对账用）
    page_ids = [o.pk for o in orders]
    all_ids = list(qs.values_list('id', flat=True))
    totals = _totals(page_ids)
    totals_all = _totals(all_ids)

    return render(request, 'inventory/procurement/inbound_list.html', {
        'orders': orders,
        'suppliers': Supplier.objects.filter(is_active=True),
        'keyword': q, 'selected_supplier': sup,
        'date_from': date_from, 'date_to': date_to,
        'count': len(all_ids),
        'total_amount': totals_all['amount'],
        'totals': totals,
        'totals_all': totals_all,
    })


def _line_items_queryset():
    return Item.objects.select_related('category').all()


@login_required
def inbound_create(request):
    if not _perm(request, '录入入库单'):
        return redirect('/procurement/')
    order = InboundOrder(operator=request.user)
    form = InboundOrderForm(request.POST or None, instance=order)
    formset = InboundLineFormSet(request.POST or None, instance=order,
                                 prefix='lines')
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        try:
            with transaction.atomic():
                new_name = form.cleaned_data.get('supplier_new', '').strip()
                supplier = form.cleaned_data.get('supplier')
                if new_name:
                    supplier, _ = Supplier.objects.get_or_create(name=new_name)
                order = form.save(commit=False)
                order.supplier = supplier
                order.operator = request.user
                order.order_no = DocSequence.next_no('RK')
                order.save()
                formset.instance = order
                lines = [l for l in formset.save() if l.quantity]
                if not lines:
                    raise ValueError('请至少添加一条入库明细')
                StockLedger.apply_inbound(order, lines, operator=request.user)
        except ValueError as e:
            messages.error(request, str(e))
        else:
            messages.success(
                request, f'物料入库单 {order.order_no} 已保存，库存已增加')
            return redirect('inbound_detail', pk=order.pk)
    return render(request, 'inventory/procurement/inbound_form.html', {
        'form': form, 'formset': formset, 'title': '新建物料入库单',
    })


@login_required
def supplier_detail(request, pk):
    supplier = get_object_or_404(Supplier, pk=pk)
    from .purchase_services import orders_with_activity, purchase_read, summarize
    purchase_rows = []
    if purchase_read(request.user):
        from .views_purchases import purchase_excel
        purchase_rows = [(o, summarize(o)) for o in orders_with_activity(supplier.purchase_orders.all())]
        if request.GET.get('format') == 'xlsx':
            return purchase_excel(purchase_rows, f'{supplier.name}-采购明细.xlsx', supplier=supplier)
    orders = list(supplier.inbound_orders.filter(purchase_movement__isnull=True).select_related('operator').prefetch_related(
        'lines__item', 'lines__item__category'))
    item_ids = {line.item_id for order in orders for line in order.lines.all()}
    issues = (OutboundLine.objects.filter(
        item_id__in=item_ids, order__outbound_type=OutboundKind.PROJECT)
        .select_related('item', 'order__project', 'order__device',
                        'order__operator', 'order__receiver')
        .order_by('-order__outbound_date', '-order_id'))
    for line in issues:
        line.operator_display = _user_display(line.order.operator)
        line.receiver_display = _user_display(line.order.receiver)
    assembly_ledgers = list(StockLedger.objects.filter(
        item_id__in=item_ids, ledger_type='production_out',
        ref_type='assembly').select_related('item', 'operator')
        .order_by('-created_at'))
    assembly_ids = {row.ref_id for row in assembly_ledgers if row.ref_id}
    assemblies = {
        row.pk: row for row in AssemblyOrder.objects.filter(pk__in=assembly_ids)
        .select_related('product', 'project', 'operator')
    }
    for row in assembly_ledgers:
        row.assembly = assemblies.get(row.ref_id)
        row.operator_display = _user_display(row.operator)
        row.used_quantity = abs(row.change_qty)
    show_price = purchase_read(request.user)
    total_amount = sum((order.total_amount for order in orders), Decimal('0.00'))
    return render(request, 'inventory/procurement/supplier_detail.html', {
        'supplier': supplier, 'orders': orders, 'issues': issues,
        'assembly_ledgers': assembly_ledgers,
        'show_price': show_price, 'total_amount': total_amount,
        'item_count': len(item_ids),
        'purchase_rows': purchase_rows,
    })


class _NoLinesLeft(Exception):
    """改单后一条明细都不剩，用来回滚整个事务"""


@login_required
def inbound_edit(request, pk):
    """
    编辑入库单：抬头和明细都能改。

    数量对不上的部分按差额补记台账（`inbound_fix` 类型），原来那笔
    `inbound` 流水保持不动 —— 台账是流水账，改历史会破坏对账。
    所以只改单价、备注时库存完全不受影响，改了数量才动库存。
    """
    if not _perm(request, '修改入库单'):
        return redirect('/procurement/')
    order = get_object_or_404(
        InboundOrder.objects.select_related('supplier', 'operator'), pk=pk)

    # 改动前的各明细数量，用来算差额
    before = {l.pk: (l.item_id, l.quantity) for l in order.lines.all()}

    def _render(form, formset):
        return render(request, 'inventory/procurement/inbound_form.html', {
            'form': form, 'formset': formset, 'order': order,
            'title': f'编辑物料入库单 {order.order_no}', 'is_edit': True,
        })

    form = InboundOrderForm(request.POST or None, instance=order)
    formset = InboundLineFormSet(request.POST or None, instance=order,
                                 prefix='lines')
    if request.method != 'POST' or not (form.is_valid() and formset.is_valid()):
        return _render(form, formset)

    # 注意：formset.save(commit=False) 只返回「有改动」的行，没动过的行不在里面，
    # 所以不能拿它判断明细是否为空，要看保存后数据库里还剩几条。
    changed = formset.save(commit=False)
    delta = {}
    try:
        with transaction.atomic():
            order = InboundOrder.objects.select_for_update().get(pk=order.pk)
            payments = order.payments.aggregate(
                total=Sum('amount'))['total'] or Decimal('0.00')
            if order.payments.exists() and form.cleaned_data['supplier'] != order.supplier:
                form.add_error(
                    'supplier',
                    '本单已有付款记录，不能更换供应商；请先核对并处理付款记录。')
                return _render(form, formset)

            updated_amount = Decimal('0.00')
            for line_form in formset.forms:
                line_data = getattr(line_form, 'cleaned_data', {})
                if line_data and not line_data.get('DELETE', False):
                    quantity = line_data.get('quantity') or 0
                    unit_price = line_data.get('unit_price') or Decimal('0.00')
                    updated_amount += quantity * unit_price
            if payments > updated_amount:
                form.add_error(
                    None,
                    f'本单已有付款 {payments}，修改后的入库金额 {updated_amount} 不能低于已付款；'
                    '请先核对付款或按退款流程处理。',
                )
                return _render(form, formset)

            form.instance = order
            form.save()
            for l in formset.deleted_objects:
                l.delete()
            for l in changed:
                l.order = order
                l.save()
            if not order.lines.exists():
                raise _NoLinesLeft

            after = {l.pk: (l.item_id, l.quantity) for l in order.lines.all()}
            delta = inbound_stock_delta(before, after)
            StockLedger.apply_inbound_fix(order, delta, operator=request.user)
    except _NoLinesLeft:
        messages.error(request, '请至少保留一条入库明细')
        return _render(form, formset)
    except ValueError as e:
        # 调小数量时可能把库存冲成负数（这批料后来已经被领走了）
        messages.error(
            request, f'库存调整失败，单据未改动：{e}。'
                     f'如果这批料已经被领用，请先处理领料单再来修改。')
        return _render(form, formset)

    if delta:
        messages.success(
            request,
            f'物料入库单 {order.order_no} 已更新，'
            f'库存已按差额调整（{_delta_text(delta)}）')
    else:
        messages.success(
            request, f'物料入库单 {order.order_no} 已更新（只改了价格/备注，库存不变）')
    return redirect('inbound_detail', pk=order.pk)


def _delta_text(delta):
    """把 {物料 id: 差额} 转成易读的物料数量变更摘要。"""
    names = dict(Item.objects.filter(pk__in=delta).values_list('pk', 'name'))
    parts = []
    for item_id, change in delta.items():
        name = names.get(item_id, f'物料#{item_id}')
        parts.append(f'{name} {change:+g}')
    return '、'.join(parts)


@login_required
@require_POST
def inbound_delete(request, pk):
    """
    删除（作废）入库单 —— 只有管理员。

    库存不能凭空消失：先按整单数量反记一笔「入库单作废」流水把库存冲回，
    再删单据。如果这批料已经被领走/卖出、冲不回来，就整单拒绝。
    """
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除入库单')
        return redirect('inbound_list')

    order = get_object_or_404(InboundOrder, pk=pk)
    if getattr(order, 'purchase_movement', None):
        messages.error(request, '请在原采购单办理冲销。')
        return redirect('inbound_detail', pk=pk)
    if order.payments.exists():
        messages.error(
            request,
            f'入库单 {order.order_no} 已有关联供应商付款记录，不能直接删除。'
            '请先核对并按实际情况处理付款记录。')
        return redirect('inbound_list')
    lines = list(order.lines.select_related('item'))
    if not lines:
        order.delete()
        messages.success(request, f'入库单 {order.order_no}（无明细）已删除')
        return redirect('inbound_list')

    try:
        with transaction.atomic():
            order = get_object_or_404(InboundOrder.objects.select_for_update(), pk=pk)
            from .table_services import guard_receipt_returns
            guard_receipt_returns(order)
            for l in lines:
                StockLedger._post(
                    item=l.item,
                    change_qty=-l.quantity,
                    ledger_type=LedgerType.INBOUND_FIX,
                    ref_type='inbound_void',   # 单据已删，流水保留为「作废」记录
                    ref_id=order.pk,
                    ref_no=order.order_no,
                    operator=request.user,
                    note='入库单作废',
                )
            order.delete()
    except ValidationError as exc:
        messages.error(request, '；'.join(exc.messages))
        return redirect('inbound_detail', pk=pk)
    except ValueError as e:
        messages.error(
            request,
            f'不能删除入库单 {order.order_no}：{e}。'
            f'这批物料已经被领用或卖出，先处理相关单据再删除。')
        return redirect('inbound_list')

    messages.success(
        request, f'入库单 {order.order_no} 已删除，库存已冲回')
    return redirect('inbound_list')


@login_required
def inbound_detail(request, pk):
    order = get_object_or_404(
        InboundOrder.objects.select_related('supplier', 'operator'), pk=pk)
    from .purchase_services import orders_with_activity, purchase_read, purchase_write, summarize
    move = getattr(order, 'purchase_movement', None)
    show_price = purchase_read(request.user)
    show_returns = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and show_price and order.supplier_id
    has_returns = bool(show_returns and SupplierReturnRecord.objects.filter(receipt_line__order=order).exists())
    stats = summarize(orders_with_activity().get(pk=move.line.order_id)) if move and show_price else None
    order.operator_display = _user_display(order.operator)
    payments = []
    if request.user.can_view_purchase_price():
        payments = list(order.payments.select_related('operator')
                        .order_by('-pay_date', '-id'))
        for p in payments:
            p.operator_display = _user_display(p.operator)
    return render(request, 'inventory/procurement/inbound_detail.html', {
        'order': order,
        'lines': order.lines.select_related('item'),
        'payments': payments,
        'purchase_move': move, 'purchase_stats': stats, 'show_price': show_price,
        'show_supplier_returns': show_returns, 'has_supplier_returns': has_returns,
        'can_create_supplier_return': show_returns and purchase_write(request.user) and (not move or move.state == 'posted'),
    })


# 领料出库（项目 / 客户均可选填）已独立到 views_issue.py —— 见「领料」导航分组


def _with_display(orders):
    """给单据列表补上经办人 / 领用人显示名"""
    for o in orders:
        o.operator_display = _user_display(o.operator)
        o.receiver_display = _user_display(getattr(o, 'receiver', None))
    return orders
