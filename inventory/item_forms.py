"""公共：物料表单与基础视图（采购件 / 成品共用）"""
from copy import copy
from datetime import date

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render

from .catalog_attributes import ATTRIBUTES, attribute_datalists
from .models import (Category, Item, ItemKind, ItemPriceHistory, LedgerType,
                     StockLedger, Supplier)
from .item_duplicates import check_item_form


class ItemForm(forms.ModelForm):
    new_category = forms.CharField(
        label='新建分类名称', required=False, max_length=64,
        widget=forms.TextInput(attrs={
            'placeholder': '如：网线、显示器支架…',
            'class': 'new-cat-input',
        }),
    )
    stock_qty = forms.DecimalField(
        label='库存数量', required=False,
        max_digits=14, decimal_places=3,
        widget=forms.NumberInput(attrs={'placeholder': '留空表示不调整'}),
        help_text='直接改库存数量：填了就把库存改成这个数，差额记一笔'
                  '「盘点调整」流水（可追溯）；留空表示不动库存',
    )

    class Meta:
        model = Item
        fields = ('kind', 'category', 'new_category', 'code', 'name',
                  'model_no', 'size_spec', 'thermal_conductivity', 'brand', 'manufacturer', 'unit', 'supplier', 'min_stock',
                  'purchase_price', 'purchase_price_date',
                  'stock_qty', 'spec', 'note', 'is_active')
        labels = {
            'kind': '档案类型', 'category': '原料分类', 'code': '原料编码',
            'name': '原料名称', 'model_no': '型号规格', 'brand': '品牌',
            'unit': '单位', 'supplier': '默认供应商', 'min_stock': '安全库存',
            'purchase_price': '当前采购参考单价',
            'purchase_price_date': '单价日期',
            'stock_qty': '库存数量',
            'spec': '技术参数', 'note': '备注', 'is_active': '启用',
        }
        widgets = {
            'spec': forms.Textarea(attrs={'rows': 3}),
            'note': forms.Textarea(attrs={'rows': 2}),
            'purchase_price_date': forms.DateInput(attrs={'type': 'date'}),
        }
        error_messages = {
            'category': {
                'invalid_choice': '请选择与当前档案类型一致的分类。',
            },
            'name': {'required': '必须填写物料名称'},
            'code': {'required': '必须填写物料编码', 'unique': '该物料编码已存在'},
        }

    def __init__(self, *args, **kwargs):
        default_kind = kwargs.pop('default_kind', None)
        super().__init__(*args, **kwargs)
        self.category_kind = default_kind or self.instance.kind
        for name in ATTRIBUTES:
            self.fields[name].widget.attrs['list'] = f'catalog-{name}'
        label = '产品分类' if self.category_kind == ItemKind.FINISHED else '原料分类'
        self.fields['category'].queryset = Category.objects.filter(kind=self.category_kind)
        self.fields['category'].required = False
        # 字段本身放开必填（允许用「或新建分类」代替），但仍标星提示用户必须选一个
        self.fields['category'].label = label
        self.fields['category'].widget.attrs['data-quick-table'] = (
            'product-categories' if self.category_kind == ItemKind.FINISHED else 'categories')
        self.fields['supplier'].queryset = Supplier.objects.filter(is_active=True)
        self.fields['category'].empty_label = f'请选择{label}'
        self.fields['unit'].help_text = '如：台 / 个 / 米 / 卷'
        self.fields['category'].help_text = '分类里没有合适的，点下面的按钮现场新建'
        self.fields['purchase_price'].required = False
        self.fields['purchase_price'].help_text = '只影响后续参考和新领料成本，不回写已完成的领料单；修改会进入单价历史'
        self.fields['purchase_price_date'].required = False
        self.fields['purchase_price_date'].help_text = '手工参考价日期；入库同步后自动使用入库日期'

        # 库存数量：只有编辑已存在的物料时才出现。
        # 新建时库存必然是 0，应该走「物料入库」而不是直接填数。
        if self.instance.pk:
            self.fields['stock_qty'].initial = self.instance.current_stock
            self.fields['stock_qty'].label = (
                f'库存数量（当前 {self.instance.current_stock} '
                f'{self.instance.unit}）')
            self.fields['stock_qty'].min_value = 0
        else:
            self.fields.pop('stock_qty')

        if default_kind and not self.instance.pk:
            self.fields['kind'].initial = default_kind
            # 采购件默认供应商必填，成品可留空
            if default_kind == ItemKind.PURCHASED:
                self.fields['supplier'].label = '默认供应商'

    @property
    def attribute_options(self):
        return attribute_datalists(self.category_kind)

    def clean_name(self):
        name = (self.cleaned_data.get('name') or '').strip()
        if not name:
            raise forms.ValidationError('必须填写物料名称')
        return name

    def clean(self):
        cleaned = super().clean()
        category = cleaned.get('category')
        new_cat = (cleaned.get('new_category') or '').strip()
        if not category and not new_cat:
            self.add_error(
                'category',
                f'必须选择{self.fields["category"].label}，或填写新的分类名称。')
        elif new_cat:
            # 同名分类已存在就直接复用（不报错，用户不用再切一次下拉）
            existing = Category.objects.filter(name=new_cat, kind=self.category_kind).first()
            if existing:
                cleaned['category'] = existing
            elif category:
                # 既选了分类又填了新分类名 → 以新分类为准，避免歧义
                pass
        kind = cleaned.get('kind')
        # 成品如果已有配方，就不能改成采购件
        if self.instance.pk and kind == ItemKind.PURCHASED and \
                self.instance.bom_lines.exists():
            self.add_error('kind', '该产品已有配方（BOM），不能改为采购件')
        elif self.instance.pk and self.instance.kind == ItemKind.FINISHED and kind == ItemKind.PURCHASED and self.instance.completion_plans.exists():
            self.add_error('kind', '该产品已有完成计划，不能改为采购件')
        return cleaned

    def save(self, commit=True):
        new_cat = (self.cleaned_data.get('new_category') or '').strip()
        if new_cat:
            cat, created = Category.objects.get_or_create(name=new_cat, kind=self.category_kind)
            self.instance.category = cat
            self._new_category_name = new_cat if created else None
        return super().save(commit=commit)

def hide_item_prices(form, user):
    if not user.can_view_purchase_price():
        for name in ('purchase_price', 'purchase_price_date'):
            form.fields.pop(name, None)


def restrict_item_kind(form, kind):
    field = form.fields['kind']
    submitted_kind = form.data.get(form.add_prefix('kind')) if form.is_bound else None
    if submitted_kind and submitted_kind != kind:
        raise PermissionDenied('物料和产品必须在各自的档案中维护，不可更改类型。')
    form.instance.kind = kind
    form.initial['kind'] = kind
    field.disabled = True
    field.widget = forms.HiddenInput()


@login_required
@transaction.atomic
def item_create(request):
    if not request.user.can_manage_items():
        messages.error(request, '没有维护原料档案的权限')
        return redirect('/dashboard/')
    if request.GET.get('kind') == ItemKind.FINISHED:
        raise PermissionDenied('请在产品列表新建产品。')
    if request.method == 'POST':
        form = ItemForm(request.POST)
        restrict_item_kind(form, ItemKind.PURCHASED)
        hide_item_prices(form, request.user)
        if check_item_form(request, form):
            item = form.save()
            if item.purchase_price is not None:
                ItemPriceHistory.objects.create(
                    item=item, unit_price=item.purchase_price,
                    effective_date=item.purchase_price_date or date.today(),
                    source=ItemPriceHistory.Source.MANUAL,
                    changed_by=request.user, note='新建物料参考价',
                )
            msg = f'原料「{item.code} {item.name}」已创建'
            new_cat = getattr(form, '_new_category_name', None)
            if new_cat:
                msg += f'，同时新建了分类「{new_cat}」（全站已可用）'
            messages.success(request, msg)
            return redirect(request.POST.get('next') or '/dashboard/')
    else:
        form = ItemForm()
        restrict_item_kind(form, ItemKind.PURCHASED)
        hide_item_prices(form, request.user)
    return render(request, 'inventory/item_form.html', {
        'form': form,
        'title': '新建原料', 'reuse_key': 'items',
    })


@login_required
@transaction.atomic
def item_edit(request, pk):
    if not request.user.can_manage_items():
        messages.error(request, '没有维护原料档案的权限')
        return redirect('/dashboard/')
    queryset = Item.objects.select_for_update() if request.method == 'POST' else Item.objects.all()
    item = get_object_or_404(queryset, pk=pk, kind=ItemKind.PURCHASED)
    if request.method == 'POST':
        form = ItemForm(request.POST, instance=item)
        restrict_item_kind(form, ItemKind.PURCHASED)
        hide_item_prices(form, request.user)
        original = copy(item)
        if check_item_form(request, form, original=original):
            old_price = original.purchase_price
            target_qty = form.cleaned_data.get('stock_qty')
            current = item.current_stock
            with transaction.atomic():
                item = form.save()
                if item.purchase_price is not None and item.purchase_price != old_price:
                    ItemPriceHistory.objects.create(
                        item=item,
                        unit_price=item.purchase_price,
                        effective_date=item.purchase_price_date or date.today(),
                        source=ItemPriceHistory.Source.MANUAL,
                        changed_by=request.user,
                        note='物料档案手工调整',
                    )
                    from .models import refresh_item_purchase_price
                    refresh_item_purchase_price(item.pk)
                elif old_price is not None and item.purchase_price is None:
                    ItemPriceHistory.objects.filter(
                        item=item, source=ItemPriceHistory.Source.MANUAL,
                        active=True,
                    ).update(active=False, note='手工参考价已清除')
                    from .models import refresh_item_purchase_price
                    refresh_item_purchase_price(item.pk)
                note = ''
                if target_qty is not None and target_qty != current:
                    # 库存不是字段，靠台账流水记账：改多少就补一笔差额
                    StockLedger._post(
                        item=item,
                        change_qty=target_qty - current,
                        ledger_type=LedgerType.ADJUST,
                        ref_type='item',
                        ref_id=item.pk,
                        ref_no=item.code,
                        operator=request.user,
                        note=f'编辑物料时盘点：{current} → {target_qty}',
                    )
                    note = f'，库存 {current} → {target_qty}'
            msg = f'原料「{item.code} {item.name}」已更新{note}'
            new_cat = getattr(form, '_new_category_name', None)
            if new_cat:
                msg += f'，同时新建了分类「{new_cat}」（全站已可用）'
            messages.success(request, msg)
            return redirect(request.POST.get('next') or '/dashboard/')
    else:
        form = ItemForm(instance=item)
        restrict_item_kind(form, ItemKind.PURCHASED)
        hide_item_prices(form, request.user)
    return render(request, 'inventory/item_form.html', {
        'form': form, 'item': item,
        'title': f'编辑原料：{item.code} {item.name}',
    })
