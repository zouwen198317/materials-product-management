"""项目表单"""
from django import forms

from inventory.models import Customer
from .models import Project


class ProjectForm(forms.ModelForm):
    """新建 / 编辑项目（Web 端，不必再进 Django 后台）"""

    class Meta:
        model = Project
        fields = ('kind', 'code', 'name', 'description', 'customer', 'manager',
                  'status', 'start_date', 'end_date', 'progress', 'is_milestone',
                  'contract_amount', 'paid_amount', 'invoiced_amount', 'note')
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
            'note': forms.Textarea(attrs={'rows': 2}),
            'start_date': forms.DateInput(attrs={'type': 'date'}),
            'end_date': forms.DateInput(attrs={'type': 'date'}),
        }
        labels = {
            'kind': '档案类型',
            'code': '项目编号', 'name': '项目名称', 'description': '项目说明',
            'progress': '完成进度（%）', 'is_milestone': '里程碑',
            'customer': '客户', 'manager': '项目经理', 'status': '状态',
            'start_date': '开始日期', 'end_date': '结束日期',
            'contract_amount': '合同金额', 'paid_amount': '已收金额',
            'invoiced_amount': '已开票金额', 'note': '备注',
        }

    def __init__(self, *args, **kwargs):
        # 只有能看销售金额的人才显示合同/收款/开票字段
        self.user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        self.fields['description'].required = False
        self.fields['manager'].required = False
        self.fields['manager'].empty_label = '（未指定）'
        self.fields['note'].required = False
        self.fields['progress'].required = False
        self.fields['progress'].widget.attrs.update(
            {'min': 0, 'max': 100, 'placeholder': '0-100'})
        self.fields['is_milestone'].required = False
        self.fields['is_milestone'].help_text = (
            '甘特图上显示为菱形节点。里程碑只需要填开始日期')
        self.fields['customer'].queryset = Customer.objects.filter(is_active=True)
        self.fields['customer'].required = False
        self.fields['customer'].empty_label = '（不指定客户）'
        self.fields['contract_amount'].required = False
        self.fields['paid_amount'].required = False
        self.fields['invoiced_amount'].required = False
        self.fields['contract_amount'].help_text = (
            '和客户签的合同总价。填了之后项目列表才能算收款进度和欠款。')
        self.fields['paid_amount'].help_text = (
            '客户已付金额；项目详情页登记收款后会自动汇总到这里')
        self.fields['invoiced_amount'].help_text = (
            '已开给客户的发票金额；在项目详情页登记开票后自动汇总')

        if not (self.user and self.user.can_view_sales_amount()):
            for name in ('contract_amount', 'paid_amount', 'invoiced_amount'):
                self.fields.pop(name, None)
