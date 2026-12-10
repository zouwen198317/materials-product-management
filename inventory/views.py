"""Excel 导入导出与报表视图"""
import io
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Sum, Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side

from .models import (
    AssemblyOrder, Category, DocSequence, InboundLine, InboundOrder, Item, ItemKind,
    ItemPriceHistory, LedgerType, OutboundKind, OutboundLine, OutboundOrder,
    StockLedger, Supplier,
)
from .pricing import inventory_value, item_purchase_price_map
from .stock_scopes import stock_scope


# ======================================================================
# 通用样式
# ======================================================================
HEADER_FONT = Font(bold=True, color='FFFFFF', size=11)
HEADER_FILL = PatternFill('solid', fgColor='4472C4')
HEADER_ALIGN = Alignment(horizontal='center', vertical='center')
THIN_BORDER = Border(
    left=Side(style='thin'), right=Side(style='thin'),
    top=Side(style='thin'), bottom=Side(style='thin'),
)


def _write_header(ws, headers, widths=None):
    """写入表头"""
    for col, title in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=title)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = HEADER_ALIGN
        cell.border = THIN_BORDER
    if widths:
        for col, w in enumerate(widths, start=1):
            ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = w
    ws.freeze_panes = 'A2'


def _today():
    return timezone.localdate() if timezone.is_aware(timezone.now()) else date.today()


def _excel_response(wb, filename):
    """构造 Excel 下载响应"""
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


def _require_perm(request):
    """检查导出/导入权限"""
    return request.user.is_authenticated


def _stock_flow_map():
    """
    返回有效业务入库、出库和其他调整净额。

    入库/出库合计按仍然有效的单据明细统计，已删除单据及更正流水不会
    重复计入。库存仍由完整台账决定；两者差额单列为调整，供对账追溯。
    """
    flow = {}

    def add(item_id, inbound=0, outbound=0):
        totals = flow.setdefault(item_id, [0, 0, 0])
        totals[0] += inbound or 0
        totals[1] += outbound or 0

    for row in (InboundLine.objects.values('item_id')
                .annotate(total=Sum('quantity'))):
        add(row['item_id'], inbound=row['total'])
    for row in (OutboundLine.objects.values('item_id')
                .annotate(total=Sum('quantity'))):
        add(row['item_id'], outbound=row['total'])

    active_assemblies = AssemblyOrder.objects.values_list('pk', flat=True)
    production = (StockLedger.objects
                  .filter(ref_type='assembly', ref_id__in=active_assemblies)
                  .values('item_id', 'ledger_type')
                  .annotate(total=Sum('change_qty')))
    for row in production:
        if row['ledger_type'] == LedgerType.PRODUCTION_IN:
            add(row['item_id'], inbound=row['total'])
        elif row['ledger_type'] == LedgerType.PRODUCTION_OUT:
            add(row['item_id'], outbound=abs(row['total'] or 0))

    ledger_net = {
        row['item_id']: row['total'] or 0
        for row in StockLedger.objects.values('item_id').annotate(
            total=Sum('change_qty'))
    }
    for item_id in set(flow) | set(ledger_net):
        totals = flow.setdefault(item_id, [0, 0, 0])
        totals[2] = ledger_net.get(item_id, 0) - totals[0] + totals[1]

    flow = {item_id: tuple(totals) for item_id, totals in flow.items()}
    return flow


# ======================================================================
# 导出
# ======================================================================
@login_required
def export_items(request):
    """导出原料档案"""
    wb = Workbook()
    ws = wb.active
    ws.title = '原料档案'
    headers = ['原料编码', '原料名称', '原料分类', '型号规格', '品牌',
               '单位', '当前库存', '安全库存', '供应商', '联系人', '联系电话',
               '技术参数', '备注', '状态', '生产厂家', '尺寸规格', '导热系数']
    widths = [16, 24, 12, 24, 14, 8, 12, 12, 26, 12, 16, 36, 20, 8, 24, 25, 20]
    _write_header(ws, headers, widths)

    items = Item.objects.select_related('category', 'supplier').filter(kind=ItemKind.PURCHASED)
    for row, it in enumerate(items, start=2):
        sup = it.supplier
        values = [
            it.code, it.name, it.category.name, it.model_no, it.brand,
            it.unit, it.current_stock, it.min_stock,
            sup.name if sup else '',
            sup.contact_person if sup else '',
            sup.phone if sup else '',
            it.spec, it.note,
            '启用' if it.is_active else '停用', it.manufacturer, it.size_spec, it.thermal_conductivity,
        ]
        for col, v in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col, value=v)
            if isinstance(v, str):
                cell.data_type = 's'
            cell.border = THIN_BORDER
            # 低于安全库存标红
            if col == 7 and it.current_stock <= it.min_stock:
                cell.font = Font(color='C00000', bold=True)

    return _excel_response(wb, f'原料档案_{_today():%Y%m%d}.xlsx')


@login_required
def export_stock(request):
    """导出库存汇总"""
    try:
        kind, title = stock_scope(request.GET)
    except ValidationError as exc:
        return HttpResponse(exc.messages[0], status=400)
    wb = Workbook()
    ws = wb.active
    ws.title = title
    headers = ['档案编码', '名称', '分类', '型号规格', '尺寸规格', '技术参数', '品牌', '单位',
               '期初库存', '入库合计', '出库合计', '更正/盘点净调整',
               '当前库存', '安全库存',
               '供应商', '联系人', '联系电话', '状态', '库存类型']
    widths = [16, 24, 12, 22, 22, 32, 14, 8, 12, 12, 12, 18, 12, 12, 26, 12, 16, 12, 12]
    _write_header(ws, headers, widths)

    items = Item.objects.select_related('category', 'supplier').all()
    if kind:
        items = items.filter(kind=kind)
    flow = _stock_flow_map()
    for row, it in enumerate(items, start=2):
        in_sum, out_sum, net_adjustment = flow.get(it.pk, (0, 0, 0))
        cur = it.current_stock
        status = '库存不足' if cur <= it.min_stock else '正常'
        sup = it.supplier
        values = [
            it.code, it.name, it.category.name, it.model_no, it.size_spec, it.spec, it.brand, it.unit,
            cur - in_sum + out_sum - net_adjustment,
            in_sum, out_sum, net_adjustment, cur, it.min_stock,
            sup.name if sup else '',
            sup.contact_person if sup else '',
            sup.phone if sup else '',
            status, it.get_kind_display(),
        ]
        for col, v in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col, value=v)
            cell.border = THIN_BORDER
            if col == 18 and status == '库存不足':
                cell.font = Font(color='C00000', bold=True)
                cell.fill = PatternFill('solid', fgColor='FFE0E0')

    return _excel_response(wb, f'{title}_{_today():%Y%m%d}.xlsx')


@login_required
def export_inbound(request):
    """导出入库记录（含付款给供应商的情况）"""
    wb = Workbook()
    ws = wb.active
    ws.title = '入库记录'
    show_price = request.user.can_view_purchase_price()
    headers = ['入库单号', '入库日期', '供应商', '供应商联系人', '联系人电话',
               '物料编码', '物料名称', '物料规格', '数量']
    widths = [20, 12, 26, 14, 16, 16, 24, 26, 10]
    if show_price:
        headers += ['单价', '金额']
        widths += [12, 14]
    headers += ['经办人', '备注']
    widths += [12, 24]
    if show_price:
        headers += ['约定付款日', '本单应付', '本单已付', '本单未付', '付款状态']
        widths += [14, 14, 14, 14, 12]
    _write_header(ws, headers, widths)

    from .models import InboundLine
    lines = (InboundLine.objects
             .select_related('order', 'item', 'order__operator', 'order__supplier')
             .order_by('-order__inbound_date', '-id'))

    for row, ln in enumerate(lines, start=2):
        sup = ln.order.supplier
        values = [
            ln.order.order_no, ln.order.inbound_date,
            sup.name if sup else '',
            sup.contact_person if sup else '',
            sup.phone if sup else '',
            ln.item.code, ln.item.name, ln.item.material_specification, ln.quantity,
        ]
        if show_price:
            values += [
                float(ln.unit_price) if ln.unit_price is not None else '',
                float(ln.amount) if ln.amount is not None else '',
            ]
        values += [
            ln.order.operator.get_full_name() or ln.order.operator.username,
            ln.remark or ln.order.note,
        ]
        if show_price:
            o = ln.order
            values += [
                o.due_date.strftime('%Y-%m-%d') if o.due_date else '',
                float(o.total_amount), float(o.paid_amount),
                float(o.unpaid_amount), o.payment_status_label,
            ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v).border = THIN_BORDER

    return _excel_response(wb, f'入库记录_{_today():%Y%m%d}.xlsx')


@login_required
def export_outbound(request):
    """导出领料记录 —— 含项目、客户、设备、用途"""
    wb = Workbook()
    ws = wb.active
    ws.title = '领料记录'
    headers = ['领料单号', '领料日期', '使用项目', '客户', '使用设备',
               '物料编码', '物料名称', '物料规格', '数量', '领用人', '经办人', '用途说明']
    widths = [20, 12, 16, 26, 22, 16, 24, 26, 10, 12, 12, 40]
    _write_header(ws, headers, widths)

    lines = (__import__('inventory.models', fromlist=['OutboundLine'])
             .OutboundLine.objects
             .filter(order__outbound_type=OutboundKind.PROJECT)
             .select_related('order', 'item', 'order__project',
                             'order__customer', 'order__device',
                             'order__receiver', 'order__operator')
             .order_by('-order__outbound_date', '-id'))

    for row, ln in enumerate(lines, start=2):
        o = ln.order
        values = [
            o.order_no, o.outbound_date,
            (f'{o.project.code} {o.project.name}' if o.project else ''),
            (o.customer.name if o.customer else ''),
            (o.device.name if o.device else ''),
            ln.item.code, ln.item.name, ln.item.material_specification, ln.quantity,
            (o.receiver.get_full_name() or o.receiver.username) if o.receiver else '',
            o.operator.get_full_name() or o.operator.username,
            o.usage_note,
        ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v).border = THIN_BORDER

    return _excel_response(wb, f'领料记录_{_today():%Y%m%d}.xlsx')


@login_required
def export_ledger(request):
    """导出库存流水台账"""
    wb = Workbook()
    ws = wb.active
    ws.title = '库存流水'
    headers = ['时间', '物料编码', '物料名称', '物料规格', '变动数量', '变动后结存',
               '类型', '关联单号', '操作人', '说明']
    widths = [20, 16, 24, 26, 12, 14, 10, 20, 12, 30]
    _write_header(ws, headers, widths)

    ledgers = StockLedger.objects.select_related('item', 'operator').order_by('id')
    for row, lg in enumerate(ledgers, start=2):
        values = [
            lg.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            lg.item.code, lg.item.name, lg.item.material_specification, lg.change_qty, lg.balance_after,
            lg.get_ledger_type_display(), lg.ref_no,
            (lg.operator.get_full_name() or lg.operator.username) if lg.operator else '',
            lg.note,
        ]
        for col, v in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col, value=v)
            cell.border = THIN_BORDER
            if col == 4:
                cell.font = Font(color='008000' if lg.change_qty > 0 else 'C00000')

    return _excel_response(wb, f'库存流水_{_today():%Y%m%d}.xlsx')


@login_required
def export_project_usage(request):
    """导出项目用料统计"""
    wb = Workbook()
    ws = wb.active
    ws.title = '项目用料统计'
    headers = ['项目编号', '项目名称', '物料编码', '物料名称', '物料规格', '累计用量', '单位', '使用设备数']
    widths = [16, 28, 16, 24, 26, 12, 8, 12]
    _write_header(ws, headers, widths)

    from inventory.models import OutboundLine
    rows = (OutboundLine.objects
            .filter(order__outbound_type=OutboundKind.PROJECT)
            .values('order__project__code', 'order__project__name',
                    'item_id', 'item__code', 'item__name', 'item__unit', 'item__model_no', 'item__size_spec', 'item__spec')
            .annotate(total=Sum('quantity'),
                      devices=Count('order__device', distinct=True))
            .order_by('order__project__code', '-total'))

    r = 2
    from .models import format_material_specification
    for d in rows:
        values = [
            d['order__project__code'] or '（未指定项目）',
            d['order__project__name'] or '',
            d['item__code'], d['item__name'],
            format_material_specification(d['item__model_no'], d['item__size_spec'], d['item__spec']),
            d['total'], d['item__unit'],
            d['devices'],
        ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=r, column=col, value=v).border = THIN_BORDER
        r += 1

    return _excel_response(wb, f'项目用料统计_{_today():%Y%m%d}.xlsx')


# ======================================================================
# 导入
# ======================================================================
@login_required
def import_items(request):
    """从 Excel 批量导入原料档案"""
    if not request.user.can_manage_items():
        raise PermissionDenied('没有导入原料档案的权限。')
    if request.method == 'POST':
        f = request.FILES.get('file')
        if not f:
            messages.error(request, '请选择要上传的 Excel 文件')
            return redirect('import_items')

        if not f.name.endswith('.xlsx'):
            messages.error(request, '只支持 .xlsx 格式')
            return redirect('import_items')

        try:
            wb = load_workbook(f, data_only=True)
            ws = wb.active
        except Exception as e:
            messages.error(request, f'文件无法解析：{e}')
            return redirect('import_items')

        created = updated = skipped = sup_created = 0
        errors = []
        headers = {str(cell.value or '').strip().rstrip('*').strip(): i for i, cell in enumerate(ws[1])}

        def index(*names):
            return next((headers[name] for name in names if name in headers), None)

        def value(row, *names):
            col = index(*names)
            return str(row[col]).strip() if col is not None and row[col] is not None else ''

        if index('原料编码', '物料编码') is None or index('原料名称', '物料名称') is None:
            messages.error(request, '找不到原料编码或名称列，请使用当前导入模板或原料档案导出表。')
            return redirect('import_items')

        from copy import copy
        from .item_duplicates import duplicate_check, lock_identity

        # 第 1 行是表头，从第 2 行开始
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            code = value(row, '原料编码', '物料编码')
            name = value(row, '原料名称', '物料名称')
            if not code and not name:
                continue
            try:
                if not code or not name:
                    errors.append(f'第 {row_idx} 行：编码或名称为空')
                    skipped += 1
                    continue

                with transaction.atomic():
                    item = Item.objects.select_for_update().filter(code=code).first()
                    if item and item.kind != ItemKind.PURCHASED:
                        raise ValidationError(f'{code} 是产品编码，不能导入原料档案')
                    original = copy(item) if item else None
                    is_new = item is None
                    item = item or Item(code=code, kind=ItemKind.PURCHASED)
                    item.name = name
                    cat_name = value(row, '原料分类', '分类')
                    if cat_name or is_new:
                        item.category, _ = Category.objects.get_or_create(
                            name=cat_name or '其他', kind=ItemKind.PURCHASED, defaults={'sort_order': 50})
                    for field, column in (('model_no', '型号规格'), ('brand', '品牌'), ('manufacturer', '生产厂家'),
                                          ('size_spec', '尺寸规格'), ('thermal_conductivity', '导热系数'),
                                          ('spec', '技术参数'), ('note', '备注'), ('unit', '单位'), ('min_stock', '安全库存')):
                        if index(column) is not None:
                            incoming = value(row, column)
                            setattr(item, field, (incoming or '个') if field == 'unit' else
                                    int(incoming or 0) if field == 'min_stock' else incoming)
                    sup_new = False
                    if index('供应商', '默认供应商') is not None:
                        sup_name = value(row, '供应商', '默认供应商')
                        item.supplier = None
                        if sup_name:
                            item.supplier, sup_new = Supplier.objects.get_or_create(name=sup_name, defaults={
                                'code': lambda: DocSequence.next_no('GYS'),
                                'contact_person': value(row, '联系人'), 'phone': value(row, '联系电话', '电话')})
                    item.full_clean()
                    lock_identity(item)
                    match = duplicate_check(request, item, original=original, scope='import',
                                            batch_confirmed=request.POST.get('confirm_same_name') == 'on')
                    if match:
                        raise ValidationError(match['message'])
                    item.save()
                sup_created += sup_new
                if is_new:
                    created += 1
                else:
                    updated += 1
            except Exception as e:
                errors.append(f'第 {row_idx} 行：{e}')
                skipped += 1

        msg = (f'导入完成：新增物料 {created} 条，更新 {updated} 条，'
               f'跳过 {skipped} 条，新建供应商 {sup_created} 个')
        messages.success(request, msg)
        if errors:
            for e in errors[:10]:
                messages.warning(request, e)
        return redirect('import_items')

    # GET 请求显示上传页面
    return render(request, 'inventory/import_items.html')


@login_required
def download_import_template(request):
    """下载导入模板"""
    wb = Workbook()
    ws = wb.active
    ws.title = '物料导入模板'
    headers = ['物料编码*', '物料名称*', '分类', '型号规格', '品牌',
               '单位', '当前库存(留空)', '安全库存', '技术参数',
               '供应商', '联系人', '联系电话', '备注', '生产厂家', '尺寸规格', '导热系数']
    widths = [18, 26, 14, 24, 14, 8, 16, 12, 36, 26, 12, 16, 24, 24, 25, 20]
    _write_header(ws, headers, widths)

    # 示例行
    sample = ['TIM-001', '导热硅胶片', '导热材料', '1.0mm / 6W/(m·K)', settings.SITE_NAME,
              '片', '', 2, '尺寸：100×100mm，硬度：Shore 00 50',
              '示例供应商', '示例联系人', '', '示例数据，可删除', '', '100×100×1 mm', '6 W/(m·K)']
    for col, v in enumerate(sample, start=1):
        cell = ws.cell(row=2, column=col, value=v)
        cell.border = THIN_BORDER
        cell.font = Font(color='808080', italic=True)

    tips = wb.create_sheet('导入说明')
    tips.cell(row=1, column=1, value='说明：').font = Font(bold=True)
    notes = [
        '1. 带 * 的列必填：物料编码、物料名称',
        '2. 分类不存在时会自动创建',
        '3. 「当前库存」列请留空 —— 库存必须通过入库单产生，不能直接导入',
        '4. 编码已存在时会更新该物料信息（不会覆盖库存）',
        '5. 供应商填写名称即可，不存在会自动创建；联系人/电话会一并写入该供应商档案',
        '6. 第 2 行是示例，导入前请删除',
    ]
    for i, n in enumerate(notes, start=5):
        tips.cell(row=i, column=1, value=n)

    return _excel_response(wb, '物料导入模板.xlsx')


# ======================================================================
# 报表页面
# ======================================================================
@login_required
def dashboard(request):
    """原料列表、汇总和最近库存变动。"""
    # 筛选
    category_id = request.GET.get('category', '')
    keyword = request.GET.get('q', '').strip()

    items_qs = Item.objects.select_related('category', 'supplier').filter(kind=ItemKind.PURCHASED)
    if category_id:
        items_qs = items_qs.filter(category_id=category_id)
    if keyword:
        items_qs = items_qs.filter(
            Q(code__icontains=keyword) | Q(name__icontains=keyword) |
            Q(model_no__icontains=keyword) | Q(brand__icontains=keyword) |
            Q(manufacturer__icontains=keyword) | Q(spec__icontains=keyword)
        )

    # 一次查出全部库存流水，按物料汇总，避免逐行查库
    stock_map = {}
    for row in (StockLedger.objects.values('item_id')
                .annotate(s=Sum('change_qty'))):
        stock_map[row['item_id']] = row['s'] or 0

    show_price = request.user.can_view_purchase_price()
    price_map = item_purchase_price_map(items_qs.values_list('pk', flat=True)) if show_price else {}
    rows = []
    low_count = 0
    total_inventory_value = Decimal('0.00')
    has_unpriced_stock = False
    for it in items_qs:
        stock = stock_map.get(it.pk, 0)
        low = stock <= it.min_stock
        if low:
            low_count += 1
        row = {'item': it, 'stock': stock, 'low': low}
        if show_price:
            prices = price_map.get(it.pk, {}).copy()
            row.update(prices)
            row['reference_price'] = (it.purchase_price if it.purchase_price is not None
                                      else prices.get('latest_price'))
            row['reference_date'] = (it.purchase_price_date or
                                     prices.get('latest_date'))
            valuation_price = (prices.get('average_price')
                               if prices.get('average_price') is not None
                               else row['reference_price'])
            row['inventory_value'] = inventory_value(stock, valuation_price)
            row['price_warning'] = bool(
                stock > 0 and prices.get('price_warning'))
            if prices.get('unpriced_quantity', 0) > 0:
                row['has_unpriced_inbound'] = True
                has_unpriced_stock = has_unpriced_stock or stock > 0
            else:
                row['has_unpriced_inbound'] = False
            if row['inventory_value'] is None:
                has_unpriced_stock = has_unpriced_stock or stock > 0
            else:
                total_inventory_value += row['inventory_value']
        rows.append(row)

    # 不分筛选条件时的总览数字
    all_stock = list(stock_map.values())
    total_items = Item.objects.count()
    low_all = sum(
        1 for it in Item.objects.only('id', 'min_stock')
        if (stock_map.get(it.pk, 0)) <= it.min_stock
    )

    total_inbound = InboundOrder.objects.count()
    total_outbound = OutboundOrder.objects.count()
    issue_count = OutboundOrder.objects.filter(
        outbound_type=OutboundKind.PROJECT).count()

    # 最近活动
    recent_ledger = list(StockLedger.objects.select_related('item', 'operator')
                         .order_by('-id')[:10])
    for lg in recent_ledger:
        lg.operator_display = ((lg.operator.get_full_name() or lg.operator.username)
                               if lg.operator else '-')

    # 本月出入库统计
    today = _today()
    month_start = today.replace(day=1)
    month_in = (StockLedger.objects
                .filter(created_at__date__gte=month_start, change_qty__gt=0)
                .aggregate(s=Sum('change_qty'))['s'] or 0)
    month_out = (StockLedger.objects
                 .filter(created_at__date__gte=month_start, change_qty__lt=0)
                 .aggregate(s=Sum('change_qty'))['s'] or 0)
    total_stock = sum(all_stock)
    purchased_count = Item.objects.filter(kind=ItemKind.PURCHASED).count()
    finished_count = Item.objects.filter(kind=ItemKind.FINISHED).count()
    sales_unpaid = sum(
        (o.unpaid_amount for o in OutboundOrder.objects.filter(
            outbound_type=OutboundKind.SALE)),
        Decimal('0.00')
    )

    ctx = {
        'rows': rows,
        'categories': Category.objects.filter(kind=ItemKind.PURCHASED),
        'selected_category': category_id,
        'keyword': keyword,
        'filtered': bool(category_id or keyword),
        'total_items': total_items,
        'total_stock': total_stock,
        'purchased_count': purchased_count,
        'finished_count': finished_count,
        'sales_unpaid': sales_unpaid,
        'low_stock_count': low_all,
        'shown_low_count': low_count,
        'total_inbound': total_inbound,
        'total_outbound': total_outbound,
        'issue_count': issue_count,
        'recent_ledger': recent_ledger,
        'month_in': month_in,
        'month_out': abs(month_out),
        'show_price': show_price,
        'total_inventory_value': total_inventory_value,
        'has_unpriced_stock': has_unpriced_stock,
    }
    return render(request, 'inventory/dashboard.html', ctx)


@login_required
def stock_report(request):
    """库存报表页"""
    if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
        from .views_tables import table_page
        return table_page(request, 'stock')
    category_id = request.GET.get('category')
    keyword = request.GET.get('q', '').strip()

    items = Item.objects.select_related('category', 'supplier').all()
    if category_id:
        items = items.filter(category_id=category_id)
    if keyword:
        items = items.filter(
            Q(code__icontains=keyword) | Q(name__icontains=keyword) |
            Q(model_no__icontains=keyword) | Q(brand__icontains=keyword) |
            Q(size_spec__icontains=keyword) | Q(spec__icontains=keyword) |
            Q(supplier__name__icontains=keyword) |
            Q(supplier__contact_person__icontains=keyword)
        )

    # 附上汇总数字
    flow = _stock_flow_map()
    show_price = request.user.can_view_purchase_price()
    item_ids = list(items.values_list('pk', flat=True))
    price_map = item_purchase_price_map(item_ids) if show_price else {}
    rows = []
    total_inventory_value = Decimal('0.00')
    has_unpriced_stock = False
    for it in items:
        in_sum, out_sum, net_adjustment = flow.get(it.pk, (0, 0, 0))
        stock = it.current_stock
        prices = price_map.get(it.pk, {}).copy()
        reference_price = (it.purchase_price if it.purchase_price is not None
                           else prices.get('latest_price'))
        reference_date = it.purchase_price_date or prices.get('latest_date')
        valuation_price = (prices.get('average_price')
                           if prices.get('average_price') is not None
                           else reference_price)
        value = inventory_value(stock, valuation_price) if show_price else None
        if show_price:
            has_unpriced_stock = has_unpriced_stock or prices.get('unpriced_quantity', 0) > 0
            if value is None:
                has_unpriced_stock = has_unpriced_stock or stock > 0
            else:
                total_inventory_value += value
        rows.append({
            'item': it,
            'in_sum': in_sum,
            'out_sum': out_sum,
            'net_adjustment': net_adjustment,
            'stock': stock,
            'low': it.is_low_stock,
            **(prices if show_price else {}),
            'reference_price': reference_price,
            'reference_date': reference_date,
            'inventory_value': value,
            'price_warning': bool(
                show_price and stock > 0 and prices.get('price_warning')),
        })

    ctx = {
        'rows': rows,
        'categories': Category.objects.all(),
        'selected_category': category_id or '',
        'keyword': keyword,
        'show_price': show_price,
        'total_inventory_value': total_inventory_value,
        'has_unpriced_stock': has_unpriced_stock,
    }
    return render(request, 'inventory/stock_report.html', ctx)


@login_required
def item_price_history(request, pk):
    item = get_object_or_404(Item.objects.select_related('category', 'supplier'), pk=pk, kind=ItemKind.PURCHASED)
    if not request.user.can_view_material_cost():
        messages.error(request, '没有查看采购单价历史的权限')
        return redirect('dashboard')
    events = list(item.price_history.select_related(
        'changed_by', 'inbound_line__order', 'inbound_line__order__supplier'))
    recent = []
    seen = set()
    for event in events:
        if event.unit_price not in seen:
            recent.append(event)
            seen.add(event.unit_price)
            if len(recent) == 5:
                break
    for event in events:
        event.order_no = (
            event.inbound_line.order.order_no if event.inbound_line_id else '')
        event.supplier_name = (
            event.inbound_line.order.supplier.name
            if event.inbound_line_id and event.inbound_line.order.supplier_id
            else '')
        event.changed_by_name = (
            event.changed_by.get_full_name() or event.changed_by.username
            if event.changed_by_id else '系统记录')
    return render(request, 'inventory/item_price_history.html', {
        'item': item, 'events': events, 'recent_prices': recent,
    })


# ======================================================================
# 供应商
# ======================================================================
@login_required
def supplier_list(request):
    """供应商列表（含联系人信息）"""
    keyword = request.GET.get('q', '').strip()
    sups = Supplier.objects.all()
    if keyword:
        sups = sups.filter(
            Q(name__icontains=keyword) | Q(short_name__icontains=keyword) |
            Q(contact_person__icontains=keyword) |
            Q(phone__icontains=keyword) | Q(mobile__icontains=keyword) |
            Q(address__icontains=keyword)
        )
    rows = []
    for s in sups:
        rows.append({
            'sup': s,
            'item_count': s.items.count(),
        })
    return render(request, 'inventory/supplier_list.html', {
        'rows': rows, 'keyword': keyword,
    })


@login_required
def export_suppliers(request):
    """导出供应商名录"""
    wb = Workbook()
    ws = wb.active
    ws.title = '供应商名录'
    headers = ['供应商编号', '供应商名称', '简称', '联系人', '联系电话',
               '手机', '邮箱', '地址', '网址', '开户行及账号', '税号',
               '供应物料数', '状态', '备注']
    widths = [16, 30, 18, 12, 18, 16, 24, 36, 24, 28, 20, 12, 8, 24]
    _write_header(ws, headers, widths)

    for row, s in enumerate(Supplier.objects.all(), start=2):
        values = [
            s.code, s.name, s.short_name, s.contact_person, s.phone,
            s.mobile, s.email, s.address, s.website, s.bank_info, s.tax_no,
            s.items.count(), '启用' if s.is_active else '停用', s.note,
        ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v).border = THIN_BORDER

    return _excel_response(wb, f'供应商名录_{_today():%Y%m%d}.xlsx')
