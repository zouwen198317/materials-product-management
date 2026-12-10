"""Factory department labels, workspace access, and navigation."""
from django.urls import reverse
from django.conf import settings

from .models import PermissionGrant as Grant, Role

DEPARTMENTS = (
    ('production', '生产部'),
    ('engineering', '工程部'),
    ('procurement', '采购部'),
    ('business', '业务部'),
    ('warehouse', '仓库部'),
    ('shipping', '出货部'),
    ('finance', '财务部'),
    ('general_office', '总经办'),
)

DEPARTMENT_LABELS = dict(DEPARTMENTS)
LABEL_TO_CODE = {label: code for code, label in DEPARTMENTS}


def normalize_department(value):
    """Map legacy free-text departments without changing stored values."""
    text = (value or '').strip().lower().replace(' ', '')
    if not text:
        return None
    if text in LABEL_TO_CODE:
        return LABEL_TO_CODE[text]
    if text in DEPARTMENT_LABELS:
        return text
    if any(word in text for word in ('生产', '制造', '车间')):
        return 'production'
    if any(word in text for word in ('采购', '供应链')):
        return 'procurement'
    if any(word in text for word in ('仓库', '仓储')):
        return 'warehouse'
    if any(word in text for word in ('出货', '发货')):
        return 'shipping'
    if any(word in text for word in ('业务', '销售', '市场')):
        return 'business'
    if any(word in text for word in ('财务', '会计')):
        return 'finance'
    if any(word in text for word in ('总经办', '总经理办公室', '行政', '综合管理')):
        return 'general_office'
    if any(word in text for word in ('工程', '项目', '研发', '技术', 'r&d', 'r＆d')):
        return 'engineering'
    return None


def departments_for_user(user):
    if not user or not user.is_authenticated:
        return []
    if user.is_admin_role:
        return [code for code, _ in DEPARTMENTS]

    assigned = normalize_department(getattr(user, 'department', ''))
    if assigned:
        return [assigned]
    if getattr(user, 'department', '').strip():
        return []

    # Keep legacy role-based users usable until an administrator assigns a
    # standard department. Department membership does not grant write access.
    legacy_role_department = {
        Role.PURCHASER: 'procurement',
        Role.SALES: 'business',
        Role.FINANCE: 'finance',
        Role.ENGINEER: 'engineering',
        Role.PROJECT_MANAGER: 'engineering',
    }.get(user.role)
    if legacy_role_department:
        return [legacy_role_department]
    if user.is_high_position:
        return ['general_office']
    return []


def can_view_product_material_price(user):
    if is_engineering_account(user):
        return user.has_grant(Grant.PURCHASE) or user.has_grant(Grant.SALES)
    if user.is_finance_role or user.has_grant(Grant.SALES):
        return True
    department = (user.department or '').strip()
    return normalize_department(department) == 'business' or (not department and user.role == Role.SALES)


def workspace_departments_for_user(user):
    codes = departments_for_user(user)
    if not user or not user.is_authenticated:
        return codes
    for grant, code in ((Grant.PURCHASE, 'procurement'), (Grant.SALES, 'business'),
                        (Grant.PRODUCTION, 'production'), (Grant.ENGINEERING, 'engineering'),
                        (Grant.FINANCE, 'finance')):
        if code not in codes and user.has_grant(grant):
            codes.append(code)
    return codes


def can_manage_schedules(user):
    return user.is_admin_role or user.has_grant(Grant.PRODUCTION) or (
        'production' in departments_for_user(user) and user.can_outbound())


def can_issue_raw(user):
    if user.can_outbound():
        return True
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return False
    return user.has_grant(Grant.PURCHASE) or (user.role not in (Role.VIEWER, Role.FINANCE) and
        bool({'production', 'procurement', 'engineering'}.intersection(departments_for_user(user))))


def can_edit_raw_issue(user, order):
    return user.can_outbound() or (can_issue_raw(user) and order.operator_id == user.pk)


def can_access_finished_samples(user):
    return user.is_active and bool(workspace_departments_for_user(user))


def can_process_finished_samples(user):
    return user.is_active and (user.is_admin_role or
        (user.role != Role.VIEWER and 'warehouse' in departments_for_user(user)))


def is_engineering_account(user):
    return getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and not user.is_admin_role and (
        'engineering' in departments_for_user(user))


def can_manage_product_delivery(user):
    if is_engineering_account(user):
        return user.has_grant(Grant.SALES)
    return user.is_admin_role or user.has_grant(Grant.SALES) or (user.role not in (Role.VIEWER, Role.FINANCE, Role.PURCHASER) and (
        user.role == Role.SALES or normalize_department(user.department) == 'business'))


def can_create_products(user):
    return can_manage_product_delivery(user) or (getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and (
        user.has_grant(Grant.ENGINEERING) or (is_engineering_account(user) and
            user.role not in (Role.VIEWER, Role.FINANCE, Role.PURCHASER))))


def can_manage_products(user):
    return (can_create_products(user) or user.has_grant(Grant.ENGINEERING)
            or (user.role not in (Role.VIEWER, Role.FINANCE, Role.PURCHASER) and (
        user.role in (Role.ENGINEER, Role.PROJECT_MANAGER, Role.SALES)
        or normalize_department(user.department) in (
            'production', 'engineering', 'procurement', 'business', 'finance', 'general_office'))))


def can_view_quality_library(user):
    return user.is_admin_role or bool({'engineering', 'procurement', 'production', 'business', 'warehouse', 'shipping'}.intersection(
        workspace_departments_for_user(user)))


def can_edit_quality_library(user):
    return user.is_admin_role or user.has_grant(Grant.ENGINEERING) or (
        user.role != Role.VIEWER and 'engineering' in departments_for_user(user))


def can_print_engineering_labels(user):
    return getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and can_edit_quality_library(user)


def can_use_dispatch_tools(user):
    return user.is_sales or user.can_view_sales_amount() or user.is_finance_role or bool(
        {'warehouse', 'shipping', 'business'}.intersection(workspace_departments_for_user(user)))


def can_count_incoming(user):
    return user.can_inbound() or bool({'procurement', 'warehouse', 'engineering'}.intersection(
        workspace_departments_for_user(user)))


def can_view_supplier_delivery(user):
    return user.can_view_material_cost() or can_count_incoming(user)


def _can(user, permission):
    checks = {
        'manage_items': user.can_manage_items,
        'inbound': user.can_inbound,
        'outbound': user.can_outbound,
        'raw_issue': lambda: can_issue_raw(user),
        'finished_samples': lambda: can_access_finished_samples(user),
        'manage_projects': user.can_manage_projects,
        'purchase_amount': user.can_view_purchase_price,
        'sales_amount': user.can_view_sales_amount,
        'users': user.can_manage_users,
        'admin': lambda: user.is_admin_role,
        'finance': lambda: user.is_finance_role,
        'sales': lambda: user.is_sales,
        'production': user.can_run_production,
        'financial_summary': lambda: user.is_admin_role or user.can_view_purchase_price() or user.can_view_sales_amount(),
        'operational_cashflow': lambda: user.is_finance_role or user.can_view_purchase_price() or user.can_view_sales_amount(),
        'purchase_workflow': lambda: user.can_view_purchase_price() or user.is_finance_role,
        'purchase_shipments': lambda: user.is_sales and user.can_view_sales_amount(),
        'quality_library': lambda: can_view_quality_library(user),
        'engineering_labels': lambda: can_print_engineering_labels(user),
        'dispatch_tools': lambda: can_use_dispatch_tools(user),
        'incoming_count': lambda: can_count_incoming(user),
        'supplier_delivery': lambda: can_view_supplier_delivery(user),
        'supplier_reconcile': user.can_view_material_cost,
        'delivery_accounts': lambda: user.can_view_sales_amount() or user.is_finance_role,
    }
    return not permission or checks[permission]()


NAVIGATION = {
    'production': [
        ('生产作业', [
            ('生产看板', 'production_home', None),
            ('产品列表', 'product_list', None),
            ('生产记录', 'assembly_list', None),
        ]),
        ('物料协同', [
            ('原料列表', 'dashboard', None),
            ('库存总览（原料与成品）', 'stock_report', None),
            ('领料单', 'issue_list', 'raw_issue'),
        ]),
    ],
    'engineering': [
        ('产品管理', [
            ('产品列表', 'product_list', None),
            ('生产看板', 'production_home', None),
        ]),
        ('产品用料', [
            ('出库记录', 'issue_list', 'outbound'),
            ('原料列表', 'dashboard', None),
        ]),
    ],
    'procurement': [
        ('采购业务', [
            ('采购单列表', 'purchase_list', 'purchase_workflow'),
            ('采购首页', 'procurement_home', None),
            ('物料入库', 'inbound_list', None),
            ('领料单', 'issue_list', 'raw_issue'),
            ('供应商列表', 'supplier_list', None),
        ]),
        ('采购原料档案', [
            ('原料列表', 'dashboard', None),
            ('原料分类', 'category_list', None),
        ]),
        ('库存管理', [
            ('库存总览（原料与成品）', 'stock_report', None),
            ('库存流水', 'table:ledger', None),
        ]),
        ('产品查阅', [('产品列表', 'product_list', None)]),
    ],
    'business': [
        ('客户与销售', [
            ('销售首页 / 销售看板', 'sales_home', None),
            ('客户管理', 'customer_list', None),
            ('报价单', 'quotation_list', None),
            ('客户订单', 'customer_order_list', None),
            ('发货单列表', 'delivery_list', None),
            ('客户合同与金额', 'customer_business', 'sales_amount'),
        ]),
        ('产品管理与交付', [
            ('产品列表', 'product_list', None),
            ('产品分类', 'product_category_list', None),
            ('采购发货待办', 'purchase_shipments', 'purchase_shipments'),
            ('库存总览（原料与成品）', 'stock_report', None),
        ]),
    ],
    'warehouse': [
        ('库存与出入库', [
            ('原料列表', 'dashboard', None),
            ('库存总览（原料与成品）', 'stock_report', None),
            ('物料入库', 'inbound_list', None),
            ('领料记录', 'issue_list', None),
            ('库存流水', 'table:ledger', None),
        ]),
        ('产品查阅', [('产品列表', 'product_list', None)]),
    ],
    'shipping': [
        ('产品与发货', [
            ('发货单列表', 'delivery_list', None),
            ('产品列表', 'product_list', None),
        ]),
    ],
    'finance': [
        ('财务管理', [
            ('收支明细', 'finance_list', 'finance'),
            ('账户统计', 'account_statistics', 'finance'),
            ('发货单列表', 'delivery_list', 'finance'),
        ]),
        ('产品统计', [
            ('产品列表', 'product_list', None),
            ('产品分类', 'product_category_list', None),
            ('生产记录', 'assembly_list', None),
        ]),
        ('原料与库存统计', [
            ('原料列表', 'dashboard', None),
            ('原料分类', 'category_list', None),
            ('库存总览（原料与成品）', 'stock_report', None),
            ('库存流水', 'table:ledger', None),
            ('采购入库记录', 'inbound_list', None),
            ('领料记录', 'issue_list', None),
        ]),
    ],
    'general_office': [
        ('经营总览', [
            ('原料列表', 'dashboard', None),
            ('库存总览（原料与成品）', 'stock_report', None),
            ('产品列表', 'product_list', None),
            ('采购首页', 'procurement_home', None),
            ('销售首页', 'sales_home', None),
        ]),
        ('管理入口', [
            ('用户管理', 'user_list', 'users'),
        ]),
    ],
}


def department_navigation(user, department_code, current_url_name='', allow_shared=False):
    if department_code not in workspace_departments_for_user(user) and not allow_shared:
        return []

    groups = []
    seen_urls = set()
    for title, entries in NAVIGATION[department_code]:
        links = []
        for label, url_name, permission in entries:
            if not _can(user, permission):
                continue
            if url_name.startswith('table:'):
                url = reverse('table_page', args=[url_name.split(':', 1)[1]])
            elif url_name.startswith('stock_report:'):
                url = reverse('stock_report') + '?kind=' + url_name.split(':', 1)[1]
            else:
                url = reverse(url_name)
            if url in seen_urls:
                continue
            seen_urls.add(url)
            links.append({
                'label': label,
                'url': url,
                'active': current_url_name == url_name,
            })
        if links:
            groups.append({'title': title, 'links': links})
    return groups

NAVIGATION['procurement'].append(('采购与库存查询', [
    ('公司经营收支','company_cashflow_report','financial_summary'),
    ('进项发票','table:incoming-invoices','purchase_amount'),
    ('供应商付款记录','table:payments','purchase_amount'),
    ('时段报表','period_report','financial_summary'),
    ('年度汇总','annual_summary','financial_summary'),
]))
NAVIGATION['business'].append(('销售查询与统计', [
    ('公司经营收支','company_cashflow_report','financial_summary'),
    ('客户收款记录','table:receipts','sales_amount'),
    ('历史履约收款','table:project-receipts','sales_amount'),
    ('销项发票','table:outgoing-invoices','sales_amount'),
    ('客户对账 / 应收','receivable_report','sales_amount'),
    ('销售毛利估算','sales_profit_report','sales_amount'),
]))
NAVIGATION['finance'].append(('经营业务汇总', [
    ('公司经营收支','company_cashflow_report','operational_cashflow'),
    ('采购单列表','purchase_list','purchase_workflow'),
]))
NAVIGATION['engineering'].append(('历史履约档案', [
    ('历史履约档案','project_list',None),
    ('领料与用料查询','issue_list',None),
]))
NAVIGATION['finance'].append(('历史业务', [('历史履约档案', 'project_list', None)]))
NAVIGATION['finance'].append(('财务资料', [('财务账户','table:accounts','finance')]))
NAVIGATION['general_office'].append(('审计与报表', [
    ('盘点与调整','stocktake_report',None),
    ('系统操作日志','table:audit','admin'),
]))

if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
    NAVIGATION['production'][0][1][1:1] = [
        ('生产排单', 'production_schedule_list', None), ('成品批次仓', 'finished_batch_list', None)]
    NAVIGATION['business'][1][1].extend([
        ('生产排单', 'production_schedule_list', None), ('成品批次仓', 'finished_batch_list', None)])
    NAVIGATION['engineering'] = [
        ('产品研发', [('产品列表', 'product_list', None), ('产品分类', 'product_category_list', None)]),
        ('测试与报告', [('产品测试', 'product_test_list', None), ('工程送检待办', 'engineering_test_requests', None)]),
        ('标签', [('标签打印', 'engineering_label_list', 'engineering_labels')]),
        ('原料与库存', [
            ('原料列表', 'dashboard', None),
            ('原料库存', 'stock_report:purchased', None),
            ('产品库存', 'stock_report:finished', None),
            ('领料单', 'issue_list', 'raw_issue'),
        ]),
    ]
    NAVIGATION['production'].append(('测试与报告', [('生产送检申请', 'production_test_requests', None)]))
    for _groups in NAVIGATION.values():
        _groups.append(('成品样品', [('成品样品领用', 'finished_sample_list', 'finished_samples')]))
    NAVIGATION['procurement'].append(('测试与报告', [('材料承认申请', 'procurement_test_requests', None)]))
    for _department in ('finance', 'procurement', 'warehouse', 'shipping'):
        NAVIGATION[_department].append(('成品查阅', [('成品批次仓', 'finished_batch_list', None)]))
    NAVIGATION['shipping'][0][1].append(('库存总览（原料与成品）', 'stock_report', None))
    for groups in NAVIGATION.values():
        for _, entries in groups:
            for index, (_, route, permission) in enumerate(entries):
                if route == 'stock_report':
                    entries[index:index + 1] = [
                        ('原料库存', 'stock_report:purchased', permission),
                        ('产品库存', 'stock_report:finished', permission),
                    ]
                    break
    _incoming_tools = [('来料清点', 'incoming_count_report', 'incoming_count')]
    _supplier_delivery = ('送货单报表', 'delivery_detail_report', 'supplier_delivery')
    _dispatch_reports = [('客户送货明细', 'customer_delivery_detail_report', 'dispatch_tools'),
                         ('延期未交报表', 'overdue_delivery_report', 'dispatch_tools')]
    _supplier_reconcile = ('送货单对账', 'delivery_reconcile_report', 'supplier_reconcile')
    _purchase_month = ('月度对账单', 'delivery_monthly_report', 'supplier_reconcile')
    _delivery_accounts = [('客户送货对账', 'customer_delivery_reconcile_report', 'delivery_accounts'),
                          ('客户月度对账', 'customer_delivery_monthly_report', 'delivery_accounts')]
    _quality_docs = [('环保资料展示', 'table:environmental-documents', 'quality_library')]
    NAVIGATION['procurement'].append(('收货与退货', [*_incoming_tools, _supplier_delivery, _supplier_reconcile, _purchase_month,
        ('供应商退货', 'table:supplier-returns', 'purchase_workflow'), *_quality_docs]))
    NAVIGATION['warehouse'].append(('供应商送货', [*_incoming_tools, _supplier_delivery]))
    NAVIGATION['engineering'].append(('环保资料', _quality_docs))
    NAVIGATION['production'].append(('环保资料', _quality_docs))
    NAVIGATION['business'].append(('交付报表与采购计划', [
        ('客户采购计划', 'table:customer-purchase-plans', 'dispatch_tools'), *_dispatch_reports,
        *_delivery_accounts, *_quality_docs]))
    NAVIGATION['shipping'].append(('交付与箱码', [*_dispatch_reports,
        ('箱条码标签', 'delivery_carton_labels', 'dispatch_tools')]))
    NAVIGATION['warehouse'].append(('送货箱码', [
        ('箱条码标签', 'delivery_carton_labels', 'dispatch_tools')]))
    NAVIGATION['finance'].append(('送货对账', [_supplier_delivery, _supplier_reconcile, _purchase_month, *_delivery_accounts]))
