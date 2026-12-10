"""物料分类（类型）管理 —— 导热材料、石墨材料、散热器等。"""
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from decimal import Decimal

from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import Category, Item, ItemKind, StockLedger
from .pricing import inventory_value, item_purchase_price_map


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ('name', 'parent', 'sort_order', 'note')
        labels = {'name': '分类名称', 'parent': '上级分类',
                  'sort_order': '排序', 'note': '备注'}
        widgets = {'note': forms.TextInput()}

    def __init__(self, *args, **kwargs):
        self.kind = kwargs.pop('kind', ItemKind.PURCHASED)
        super().__init__(*args, **kwargs)
        self.instance.kind = self.kind
        self.fields['parent'].queryset = Category.objects.filter(kind=self.kind).exclude(pk=self.instance.pk)
        self.fields['parent'].required = False
        self.fields['parent'].empty_label = '（无上级，作为一级分类）'
        self.fields['sort_order'].required = False
        self.fields['name'].error_messages['required'] = '必须填写分类名称'
        self.fields['name'].error_messages['unique'] = '已有同名分类'

    def clean_name(self):
        name = self.cleaned_data['name']
        if Category.objects.filter(kind=self.kind, name=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('同一个分类库中已有同名分类。')
        return name

    def clean_sort_order(self):
        return self.cleaned_data['sort_order'] or 0


def _can_manage(request):
    if not request.user.can_manage_items():
        messages.error(request, '只有管理员和采购可以维护原料分类')
        return False
    return True


@login_required
def category_list(request):
    """分类列表：显示每类有多少物料、多少在库"""
    rows = list(Category.objects.filter(kind=ItemKind.PURCHASED)
                .annotate(item_count=Count('items', distinct=True))
                .order_by('sort_order', 'name'))
    stock_by_item = dict(StockLedger.objects.values('item_id').annotate(
        stock=Sum('change_qty')
    ).values_list('item_id', 'stock'))
    show_price = request.user.can_view_purchase_price()
    item_rows = list(Item.objects.filter(kind=ItemKind.PURCHASED, category__kind=ItemKind.PURCHASED).values_list(
        'category_id', 'id', 'purchase_price', 'purchase_price_date'))
    prices = item_purchase_price_map([item_id for _, item_id, _, _ in item_rows]) if show_price else {}

    for category in rows:
        category.stock_total = 0
        category.inventory_value = Decimal('0.00')
        category.has_unpriced_stock = False
        category.priced_quantity = 0
        category.priced_amount = Decimal('0.00')
        category.latest_price_date = None
    categories_by_id = {category.pk: category for category in rows}
    for category_id, item_id, item_price, item_price_date in item_rows:
        category = categories_by_id[category_id]
        item_stock = stock_by_item.get(item_id) or 0
        category.stock_total += item_stock
        if not show_price:
            continue
        price = prices.get(item_id, {})
        if not price.get('latest_date') and item_price_date:
            category.latest_price_date = max(
                category.latest_price_date or item_price_date, item_price_date)
        if price.get('average_price') is None and item_price is not None:
            price = {
                'average_price': item_price,
                'latest_date': item_price_date,
                'priced_quantity': max(item_stock, 0),
                'priced_amount': item_price * max(item_stock, 0),
            }
        if price.get('unpriced_quantity', 0) > 0:
            category.has_unpriced_stock = True
        if price.get('latest_date') and (
                category.latest_price_date is None or
                price['latest_date'] > category.latest_price_date):
            category.latest_price_date = price['latest_date']
        if price.get('average_price') is not None:
            category.priced_quantity += price.get('priced_quantity', 0)
            category.priced_amount += price.get('priced_amount', Decimal('0.00'))
            category.inventory_value += inventory_value(item_stock, price['average_price']) or Decimal('0.00')
        elif item_stock > 0:
            category.has_unpriced_stock = True

    for category in rows:
        category.average_price = (
            category.priced_amount / category.priced_quantity
        ).quantize(Decimal('0.01')) if category.priced_quantity else None

    return render(request, 'inventory/category_list.html', {
        'rows': rows, 'show_price': show_price,
    })


@login_required
def category_create(request):
    if not _can_manage(request):
        return redirect('category_list')
    form = CategoryForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        cat = form.save()
        messages.success(request, f'分类「{cat.name}」已创建，新建物料时即可选择')
        return redirect('category_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': '新建原料分类', 'back': 'category_list', 'reuse_key': 'categories',})


@login_required
def category_edit(request, pk):
    if not _can_manage(request):
        return redirect('category_list')
    cat = get_object_or_404(Category, pk=pk, kind=ItemKind.PURCHASED)
    form = CategoryForm(request.POST or None, instance=cat)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'分类「{cat.name}」已更新')
        return redirect('category_list')
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': f'编辑分类：{cat.name}', 'back': 'category_list'})


@login_required
@require_POST
def category_delete(request, pk):
    """删除分类 —— 只有管理员；分类下还有物料时不允许删除"""
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除分类')
        return redirect('category_list')
    cat = get_object_or_404(Category, pk=pk, kind=ItemKind.PURCHASED)
    if cat.items.exists():
        messages.error(
            request,
            f'分类「{cat.name}」下还有 {cat.items.count()} 个物料，不能删除；'
            f'请先把这些物料改到其他分类')
    else:
        name = cat.name
        cat.delete()
        messages.success(request, f'分类「{name}」已删除')
    return redirect('category_list')


@login_required
def product_category_list(request):
    from .views_tables import table_page
    return table_page(request, 'product-categories')
