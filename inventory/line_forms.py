"""明细行表单 —— 入库 / 出库 / 领料 / 送货 / 配方共用

统一做两件事：
  1. 物料下拉框显示「[分类] 编码 名称」，便于区分材料类别和规格；
  2. 物料和数量为必填，并给出看得懂的中文错误提示。
"""
from django import forms
from django.conf import settings

from .models import BomLine, InboundLine, Item, ItemKind, OutboundLine


def item_queryset(kinds=None):
    qs = Item.objects.select_related('category').filter(is_active=True)
    if kinds:
        qs = qs.filter(kind__in=kinds)
    return qs.order_by('category__name', 'code')


class ItemSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option=super().create_option(name,value,label,selected,index,subindex,attrs)
        if getattr(value,'instance',None):
            option['attrs']['data-unit'] = value.instance.unit
            option['attrs']['data-material-specification'] = value.instance.material_specification
        return option


class _LineFormMixin:
    """明细行的公共校验：物料必选、数量 > 0"""
    item_field = 'item'      # 关联物料的字段名（配方里叫 component）
    item_label = '物料'
    item_kinds = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        f = self.fields.get(self.item_field)
        if f is not None:
            f.widget = ItemSelect()
            f.queryset = item_queryset(self.item_kinds)
            f.empty_label = f'—— 请选择{self.item_label} ——'
            f.error_messages['required'] = (
                f'必须选择{self.item_label}：这次到底是哪种物料？'
                f'（如导热垫片 / 导热硅胶片 / 石墨片 / 散热器）')
            f.error_messages['invalid_choice'] = ('所选档案不存在、已停用或不属于此单据允许的类型'
                                                   if self.item_kinds else '所选物料不存在或已停用')
        q = self.fields.get('quantity')
        if q is not None:
            q.error_messages['required'] = '请填写数量'
            q.error_messages['min_value'] = '数量必须大于 0'
            q.error_messages['invalid'] = '数量请填数字'

    def clean_quantity(self):
        qty = self.cleaned_data.get('quantity')
        if qty is not None and qty <= 0:
            raise forms.ValidationError('数量必须大于 0')
        return qty

    def clean_unit_price(self):
        price = self.cleaned_data.get('unit_price')
        if price is not None and price < 0:
            raise forms.ValidationError('单价不能为负数')
        return price


class InboundLineForm(_LineFormMixin, forms.ModelForm):
    """采购入库明细：只能选采购件"""
    item_label = '入库物料'
    item_kinds = (ItemKind.PURCHASED,)

    class Meta:
        model = InboundLine
        fields = ('item', 'quantity', 'unit_price', 'remark')


class OutboundLineForm(_LineFormMixin, forms.ModelForm):
    """销售发货可使用成品或独立出售的原料。"""

    class Meta:
        model = OutboundLine
        fields = ('item', 'quantity', 'unit_price', 'remark')


class RawIssueLineForm(OutboundLineForm):
    def __init__(self, *args, **kwargs):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            self.item_kinds = (ItemKind.PURCHASED,)
            self.item_label = '原料'
        super().__init__(*args, **kwargs)


class BomLineForm(_LineFormMixin, forms.ModelForm):
    """配方用料：只能选采购件"""
    item_field = 'component'
    item_label = '配方用料'
    item_kinds = (ItemKind.PURCHASED,)

    class Meta:
        model = BomLine
        fields = ('component', 'quantity', 'remark')
