from django.contrib.admin import AdminSite
from django.contrib.admin.forms import AdminAuthenticationForm
from django.template.response import TemplateResponse
from django.urls import path, reverse

from accounts.forms import LoginNameMixin

MODEL_SECTIONS = (
    ('账号与访问控制', ('accounts.user', 'auth.group')),
    ('物料与客户资料', ('inventory.category', 'inventory.item',
                    'inventory.supplier', 'inventory.customer')),
    ('库存与业务单据', ('inventory.inboundorder', 'inventory.outboundorder',
                     'inventory.assemblyorder', 'inventory.stockledger',
                     'inventory.receipt', 'inventory.supplierpayment')),
    ('历史履约档案', ('projects.project', 'projects.projectdevice',
                  'projects.projectdocument', 'projects.projectinvoice')),
    ('系统维护', ('inventory.docsequence',)),
)


class FactoryAdminAuthenticationForm(LoginNameMixin, AdminAuthenticationForm):
    def confirm_login_allowed(self, user):
        if not user.can_access_backoffice:
            raise self.get_invalid_login_error()


class FactoryAdminSite(AdminSite):
    index_template = 'factory_admin/index.html'
    enable_nav_sidebar = False
    login_form = FactoryAdminAuthenticationForm

    def has_permission(self, request):
        return bool(request.user.is_authenticated and request.user.can_access_backoffice)

    def each_context(self, request):
        return {**super().each_context(request), 'factory_admin': True}

    def get_urls(self):
        return [path('data/', self.admin_view(self.data_directory), name='data_directory'), *super().get_urls()]

    def index(self, request, extra_context=None):
        return super().index(request, {
            'title': '后台管理',
            'management_links': [
                ('用户与权限', reverse('user_list')),
                ('系统操作日志', reverse('table_page', args=['audit'])),
                ('改善建议', reverse('suggestions')),
            ],
            'review_links': [
                ('采购单列表', reverse('purchase_list')),
                ('原料库存', reverse('stock_report') + '?kind=purchased'),
                ('产品库存', reverse('stock_report') + '?kind=finished'),
                ('销售送货单', reverse('delivery_list')),
                ('公司经营收支', reverse('company_cashflow_report')),
            ],
            **(extra_context or {}),
        })

    def data_directory(self, request):
        models = {
            m['model']._meta.label_lower: m
            for app in self.get_app_list(request)
            for m in app['models'] if m['admin_url']
        }
        sections = []
        for title, keys in MODEL_SECTIONS:
            entries = [models.pop(key) for key in keys if key in models]
            if entries:
                sections.append((title, entries))
        if models:
            sections.append(('其他数据', list(models.values())))
        request.current_app = self.name
        return TemplateResponse(request, 'factory_admin/data_directory.html', {
            **self.each_context(request), 'title': '数据模型', 'sections': sections,
        })
