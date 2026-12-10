"""生产模块：成品、配方（BOM）、组装单（生产入库）"""
from datetime import timedelta
from decimal import Decimal
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.forms import inlineformset_factory
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.departments import (can_create_products, can_manage_product_delivery, can_manage_products,
                                  can_view_product_material_price, is_engineering_account)

from .catalog_attributes import attribute_filter
from .line_forms import BomLineForm
from .models import (
    AssemblyOrder, BomLine, Category, DocSequence, Item, ItemKind, LedgerType,
    OutboundLine, StockLedger,
)
from .pricing import choose_estimated_cost, estimated_unit_cost, item_purchase_price_map, pricing_policy
from .product_shipping import (SHIPMENT_FILTERS, apply_shipment_filter, completion_plans,
                               plan_shipment_label, product_shipments, shipment_labels)


def _user_display(user):
    """经办人/领用人显示名，避免模板里链式 default 在 None 上炸"""
    if not user:
        return '-'
    return user.get_full_name() or user.username




def _today():
    return timezone.localdate() if timezone.is_aware(timezone.now()) else timezone.now().date()


def _perm(request, action):
    if not request.user.can_run_production():
        messages.error(request, f'没有{action}的权限')
        return False
    return True


def _stock_map():
    return {r['item_id']: r['s'] or 0 for r in
            StockLedger.objects.values('item_id').annotate(s=Sum('change_qty'))}


# ======================================================================
# 成品列表与详情
# ======================================================================
@login_required
def production_home(request):
    show_price = request.user.can_view_purchase_price()
    stock = _stock_map()
    products = list(Item.objects.select_related('category').filter(
        kind=ItemKind.FINISHED))
    for p in products:
        p.stock_now = stock.get(p.pk, 0)
        p.bom_lines_cached = list(p.bom_lines.select_related('component'))
    month = AssemblyOrder.objects.filter(
        assemble_date__year=_today().year, assemble_date__month=_today().month)
    today = _today()
    daily_totals = {
        row['assemble_date']: row['quantity']
        for row in AssemblyOrder.objects.filter(
            assemble_date__gte=today - timedelta(days=6),
            assemble_date__lte=today,
        ).values('assemble_date').annotate(quantity=Sum('quantity'))
    }
    production_week = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        production_week.append({
            'label': day.strftime('%m/%d'),
            'quantity': daily_totals.get(day, 0),
        })
    week_peak = max((row['quantity'] for row in production_week), default=0)
    for row in production_week:
        row['percent'] = int(row['quantity'] * 100 / week_peak) if week_peak else 0
    top_products = list(AssemblyOrder.objects.filter(
        assemble_date__gte=today - timedelta(days=30),
    ).values('product__name').annotate(quantity=Sum('quantity'))
        .order_by('-quantity')[:5])
    low_stock_count = sum(1 for p in products if p.min_stock > 0 and p.stock_now <= p.min_stock)
    return render(request, 'inventory/production/home.html', {
        'products': products,
        'product_count': len(products),
        'bom_count': sum(1 for p in products if p.bom_lines_cached),
        'month_orders': month.count(),
        'month_qty': month.aggregate(s=Sum('quantity'))['s'] or 0,
        'today_qty': daily_totals.get(today, 0),
        'production_week': production_week,
        'top_products': top_products,
        'low_stock_count': low_stock_count,
        'recent': _with_display(AssemblyOrder.objects.select_related(
            'product', 'operator').order_by('-id')[:10]),
        'show_price': show_price,
    })


@login_required
def product_list(request):
    keyword = request.GET.get('q', '').strip()
    code = request.GET.get('code', '').strip()
    category_id = request.GET.get('category', '')
    category_id = category_id if category_id.isascii() and category_id.isdecimal() and len(category_id) <= 18 else ''
    categories = Category.objects.filter(kind=ItemKind.FINISHED)
    shipping = request.GET.get('shipping', '')
    if shipping not in dict(SHIPMENT_FILTERS):
        shipping = ''
    show_completion = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    products = Item.objects.filter(kind=ItemKind.FINISHED).select_related('category').prefetch_related(
        Prefetch('bom_lines', queryset=BomLine.objects.select_related('component')))
    if code:
        products = products.filter(code=code)
    if category_id:
        products = products.filter(category_id=int(category_id), category__kind=ItemKind.FINISHED)
    if show_completion:
        products = apply_shipment_filter(product_shipments(products), shipping)
    if keyword:
        match = (Q(code__icontains=keyword) | Q(name__icontains=keyword) |
            Q(model_no__icontains=keyword) | Q(brand__icontains=keyword) | Q(manufacturer__icontains=keyword) |
            Q(spec__icontains=keyword) | Q(size_spec__icontains=keyword) | Q(thermal_conductivity__icontains=keyword) |
            Q(bom_lines__component__name__icontains=keyword) |
            Q(bom_lines__component__code__icontains=keyword))
        if show_completion:
            match |= (Q(completion_plans__customer__name__icontains=keyword) | Q(completion_plans__batch_name__icontains=keyword)
                      | Q(customer_order_lines__order__customer__name__icontains=keyword)
                      | Q(customer_order_lines__order__order_no__icontains=keyword))
        products = products.filter(match).distinct()
    products = products.order_by('code', 'pk')
    fmt = request.GET.get('format')
    products, attributes = attribute_filter(request, products, show_groups=fmt not in ('print', 'xlsx'))
    page = Paginator(products, 25).get_page(request.GET.get('page'))
    stock = _stock_map()
    rows = [{'item': product, 'stock': stock.get(product.pk, 0), 'materials': list(product.bom_lines.all()),
             'shipping': shipment_labels(product) if show_completion else ()}
            for product in (products if fmt in ('print', 'xlsx') else page)]
    show_cost = can_view_product_material_price(request.user)
    if show_cost:
        item_ids = {line.component_id for row in rows for line in row['materials']}
        prices = item_purchase_price_map(item_ids) if item_ids else {}
        policy, _ = pricing_policy()
        for row in rows:
            costs = []
            for line in row['materials']:
                line.estimate_price, line.estimate_source = choose_estimated_cost(
                    prices.get(line.component_id, {}).get('average_price'), line.component.purchase_price, policy)
                line.estimate_amount = ((line.estimate_price * line.quantity).quantize(Decimal('0.01'))
                                        if line.estimate_price is not None else None)
                if line.estimate_amount is not None:
                    costs.append(line.estimate_amount)
            row['estimated_cost'] = sum(costs, Decimal('0.00')) if costs else None
            row['unpriced_count'] = len(row['materials']) - len(costs)
    if fmt == 'xlsx':
        from openpyxl import Workbook
        from .views import _excel_response, _write_header
        from .views_tables import excel_value
        book = Workbook()
        sheet = book.active
        sheet.title = '产品列表'
        headers = ['成品编码', '产品名称', '型号', '单位', '库存', '用料种数']
        if show_completion:
            headers.extend(['正式出货状态', '最近待交客户', '交期'])
        if show_cost:
            headers.extend(['单件已计价物料合计', '缺价物料数'])
        headers.append('产品分类')
        _write_header(sheet, headers, [18] * len(headers))
        detail = book.create_sheet('产品用料')
        detail_headers = ['成品编码', '产品名称', '物料编码', '物料名称', '单位', '单件用量', '备注']
        if show_cost:
            detail_headers.extend(['估算单价', '计价来源', '单件用料金额'])
        _write_header(detail, detail_headers, [18] * len(detail_headers))
        variants = book.create_sheet('产品规格')
        _write_header(variants, ['成品编码', '产品名称', '规格型号', '品牌', '生产厂家', '技术参数', '尺寸规格', '导热系数'],
                      [18, 24, 24, 18, 24, 36, 25, 20])
        for row in rows:
            product = row['item']
            values = [product.code, product.name, product.model_no, product.unit, row['stock'], len(row['materials'])]
            if show_completion:
                values.extend([' / '.join(label for label, _ in row['shipping']), product.next_plan_customer, product.next_plan_date])
            if show_cost:
                values.extend([row['estimated_cost'], row['unpriced_count']])
            values.append(product.category.name)
            sheet.append([excel_value(value) for value in values])
            variants.append([excel_value(value) for value in (product.code, product.name, product.model_no,
                                                              product.brand, product.manufacturer, product.spec,
                                                              product.size_spec, product.thermal_conductivity)])
            for line in row['materials']:
                values = [product.code, product.name, line.component.code, line.component.name,
                          line.component.unit, line.quantity, line.remark]
                if show_cost:
                    values.extend([line.estimate_price, line.estimate_source, line.estimate_amount])
                detail.append([excel_value(value) for value in values])
        return _excel_response(book, '产品列表.xlsx')
    return render(request, 'inventory/production/product_list.html', {
        'rows': rows, 'page': page, 'keyword': keyword, 'can_edit': can_manage_products(request.user),
        'code': code, 'can_convert': show_completion and request.user.is_admin_role and fmt != 'print',
        'can_create': can_create_products(request.user),
        'shipping': shipping, 'shipping_options': SHIPMENT_FILTERS,
        'categories': categories, 'selected_category': category_id,
        'show_cost': show_cost,
        'show_completion': show_completion,
        'printing': fmt == 'print',
        **attributes,
    })


@login_required
def product_create(request):
    return _product_form(request)


@login_required
@transaction.atomic
def product_edit(request, pk):
    return _product_form(request, pk)


def _product_form(request, pk=None):
    from copy import copy
    from .item_duplicates import check_item_form
    from .item_forms import ItemForm, restrict_item_kind
    if not can_create_products(request.user):
        raise PermissionDenied('没有维护产品档案的权限。')
    items = Item.objects.select_for_update() if pk and request.method == 'POST' else Item.objects.all()
    product = get_object_or_404(items, pk=pk, kind=ItemKind.FINISHED) if pk else None
    form = ItemForm(request.POST if request.method == 'POST' else None, instance=product, default_kind=ItemKind.FINISHED)
    restrict_item_kind(form, ItemKind.FINISHED)
    for field in ('purchase_price', 'purchase_price_date', 'stock_qty', 'supplier'):
        form.fields.pop(field, None)
    for field, label in [('code', '成品编码'), ('name', '产品名称'), ('category', '产品分类')]:
        form.fields[field].label = label
    if request.method == 'POST':
        with transaction.atomic():
            if check_item_form(request, form, original=copy(product) if product else None):
                p = form.save()
                messages.success(request, f'产品「{p.code} {p.name}」已' + ('更新' if pk else '创建，接下来请维护配方'))
                return redirect('product_detail', pk=p.pk)
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': '编辑产品档案' if pk else '新建产品', 'back': 'product_list',
        'reuse_key': 'products' if not pk else ''})


BomFormSet = inlineformset_factory(
    Item, BomLine,
    fk_name='product',
    form=BomLineForm,
    extra=1, can_delete=True,
    labels={'component': '用料', 'quantity': '单件用量', 'remark': '备注'},
)


@login_required
def product_detail(request, pk):
    """产品详情 = 配方维护页；提交即保存配方"""
    show_completion = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    products = Item.objects.select_related('category')
    if show_completion:
        products = product_shipments(products)
    product = get_object_or_404(products, pk=pk, kind=ItemKind.FINISHED)
    can_edit = can_manage_products(request.user)
    show_price = can_view_product_material_price(request.user)
    formset = BomFormSet(instance=product, prefix='bom') if can_edit else None

    if request.method == 'POST':
        if not can_edit:
            raise PermissionDenied('没有修改产品用料的权限。')
        with transaction.atomic():
            locked_product = Item.objects.select_for_update().get(pk=product.pk, kind=ItemKind.FINISHED)
            formset = BomFormSet(request.POST, instance=locked_product, prefix='bom')
            if formset.is_valid():
                formset.save()
                messages.success(request, '产品用料已保存')
                return redirect('product_detail', pk=pk)

    stock = _stock_map()
    rows = []
    total = Decimal('0.00')
    missing = 0
    for b in product.bom_lines.select_related('component'):
        have = stock.get(b.component_id, 0)
        can_make = int(have // b.quantity) if b.quantity else 0
        price, source = estimated_unit_cost(b.component) if show_price else (None, '')
        cost = (price * b.quantity).quantize(Decimal('0.01')) if price is not None else None
        if show_price:
            if cost is None:
                missing += 1
            else:
                total += cost
        rows.append({'b': b, 'stock': have, 'can_make': max(can_make, 0), 'price': price, 'cost': cost, 'source': source})

    show_sale_price = show_price and not request.user.is_factory_purchase_only and (
        not is_engineering_account(request.user) or request.user.can_view_sales_amount())
    last_out = (OutboundLine.objects
                .filter(item=product, order__outbound_type='sale',
                        unit_price__isnull=False)
                .select_related('order').order_by('-id').first()) if show_sale_price else None
    plan_page = None
    recent_orders = ()
    if show_completion:
        from .models import CustomerOrder
        plan_page = Paginator(completion_plans().filter(product=product).select_related('customer', 'order')
                              .order_by('cancelled', 'signed', 'due_date', '-pk'), 15).get_page(request.GET.get('plan_page'))
        for plan in plan_page:
            plan.shipping_label, plan.shipping_badge = plan_shipment_label(plan)
        recent_orders = CustomerOrder.objects.filter(lines__product=product).select_related('customer').distinct()[:8]

    return render(request, 'inventory/production/product_detail.html', {
        'product': product,
        'formset': formset,
        'rows': rows,
        'stock': stock.get(product.pk, 0),
        'shipping': shipment_labels(product) if show_completion else (),
        'can_edit_product_profile': can_create_products(request.user),
        'can_edit': can_edit,
        'can_assemble': request.user.can_run_production(),
        'known_cost': total if show_price else None, 'missing_prices': missing,
        'assemblies': _with_display(product.assembly_orders.select_related(
            'operator').order_by('-id')[:10]),
        'last_sale_price': last_out.unit_price if last_out else None,
        'show_sale_price': show_sale_price,
        'show_completion': show_completion, 'plan_page': plan_page, 'recent_orders': recent_orders,
        'can_create_completion': can_manage_product_delivery(request.user) and product.is_active,
        'completion_today': _today(),
        'show_price': show_price,
    })


# ======================================================================
# 组装单
# ======================================================================
class AssemblyForm(forms.ModelForm):
    class Meta:
        model = AssemblyOrder
        fields = ('product', 'quantity', 'assemble_date',
                  'unit_cost', 'operator_name', 'note')
        labels = {'product': '成品', 'quantity': '生产数量',
                  'assemble_date': '生产日期', 'unit_cost': '单位成本',
                  'note': '备注'}
        widgets = {'note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, show_price=True, **kwargs):
        super().__init__(*args, **kwargs)
        if not show_price:
            self.fields.pop('unit_cost')
        self.fields['product'].queryset = Item.objects.filter(
            kind=ItemKind.FINISHED, is_active=True)
        if 'unit_cost' in self.fields:
            self.fields['unit_cost'].required = False
            self.fields['unit_cost'].help_text = '留空按配方物料最近入库单价自动估算'


@login_required
def assembly_list(request):
    qs = AssemblyOrder.objects.select_related('product', 'operator')
    return render(request, 'inventory/production/assembly_list.html',
                  {'orders': _with_display(qs[:500]),
                   'show_price': request.user.can_view_material_cost()})


@login_required
def assembly_create(request):
    if not _perm(request, '登记生产入库'):
        return redirect('/production/')
    show_price = request.user.can_view_purchase_price()
    form = AssemblyForm(request.POST or None, show_price=show_price)
    preview = None
    shortage = []
    if request.method == 'POST' and form.is_valid():
        order = form.save(commit=False)
        order.operator = request.user
        order.order_no = DocSequence.next_no('ZZ')
        if not show_price or order.unit_cost is None:
            order.unit_cost = order.calc_unit_cost()
        rows = order.material_rows()
        if not rows:
            messages.error(request, '该产品还没有配方，请先在产品详情里维护配方')
        else:
            try:
                with transaction.atomic():
                    order.save()
                    StockLedger.apply_assembly(order, operator=request.user)
            except (ValidationError, ValueError) as e:
                messages.error(request, '未记账：' + (e.messages[0] if isinstance(e, ValidationError) else str(e)))
            else:
                messages.success(
                    request,
                    f'组装单 {order.order_no} 已保存：成品 +{order.quantity}，原料已按配方扣减')
                return redirect('assembly_detail', pk=order.pk)
    elif request.GET.get('product'):
        try:
            product = Item.objects.get(pk=request.GET['product'],
                                       kind=ItemKind.FINISHED)
            tmp = AssemblyOrder(product=product, quantity=1)
            preview = tmp.material_rows()
        except (Item.DoesNotExist, ValueError):
            pass
    return render(request, 'inventory/production/assembly_form.html', {
        'form': form, 'preview': preview, 'title': '登记生产入库（组装单）',
        'action_url': '/production/assemblies/new/', 'show_price': show_price})


@login_required
def assembly_detail(request, pk):
    order = get_object_or_404(
        AssemblyOrder.objects.select_related('product', 'operator'), pk=pk)
    order.operator_display = _user_display(order.operator)
    batch = getattr(order, 'finished_batch', None) if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else None
    if batch:
        return redirect('finished_batch_detail', pk=batch.pk)
    return render(request, 'inventory/production/assembly_detail.html', {
        'order': order, 'rows': order.material_rows(),
        'show_price': request.user.can_view_material_cost()})


def _with_display(orders):
    for o in orders:
        o.operator_display = _user_display(o.operator)
    return orders


@login_required
@require_POST
def assembly_delete(request, pk):
    """
    删除（作废）组装单 —— 只有管理员。

    组装单记了两笔账：成品 +N、原料 -N×用量。作废就是反过来：
    成品 -N、原料 +N×用量。如果成品已经被领走/卖出、冲不回来，
    整单拒绝并说明原因。
    """
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除组装单')
        return redirect('assembly_list')

    from django.core.exceptions import ValidationError
    from .table_services import audit, delete_record
    try:
        with transaction.atomic():
            order = get_object_or_404(AssemblyOrder.objects.select_for_update(), pk=pk)
            no = order.order_no
            delete_record(order, request.user)
            audit(request.user, 'assemblies', 'void', [pk], order_no=no)
    except (ValidationError, ValueError) as exc:
        messages.error(request, exc.messages[0] if isinstance(exc, ValidationError) else str(exc))
        return redirect('assembly_list')

    messages.success(request, f'组装单 {no} 已删除，成品与原料库存已冲回')
    return redirect('assembly_list')
