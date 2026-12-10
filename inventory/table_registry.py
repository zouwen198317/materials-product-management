"""Explicit Factory table catalog. No arbitrary model or field access."""
from dataclasses import dataclass, field
from django import forms
from django.conf import settings
from accounts.departments import (
    can_create_products, can_issue_raw, can_use_dispatch_tools,
    can_view_quality_library, can_edit_quality_library,
)
from . import models as m
from .catalog_attributes import ATTRIBUTES
from projects.models import Project, ProjectReceipt, ProjectInvoice
from finance.models import FinanceAccount, FinanceEntry

@dataclass
class Table:
    model: object
    title: str
    columns: tuple
    search: tuple
    fields: tuple = ()
    department: str = 'procurement'
    write: str = 'items'
    read: str = ''
    filters: dict = field(default_factory=dict)
    groups: tuple = ()
    date: str = ''
    defaults: dict = field(default_factory=dict)
    create_url: str = ''
    edit_url: str = ''
    detail_url: str = ''
    readonly: bool = False
    zero_fields: tuple = ()

# column: (field/property, visible heading, amount permission [purchase/sales/finance])
C=lambda key,label,permission='': (key,label,permission)
CATALOG = {
 'customers': Table(m.Customer,'客户资料',tuple(C(x,y) for x,y in [('code','客户编号'),('name','客户名称'),('contact_person','联系人'),('phone','电话'),('address','地址'),('payment_terms','结算方式'),('note','备注')]),('code','name','short_name','contact_person','phone','note'),
   ('code','name','short_name','contact_person','phone','mobile','email','address','delivery_address','payment_terms','bank_info','tax_no','note','is_active'), 'business','sales'),
 'suppliers': Table(m.Supplier,'供应商资料',tuple(C(x,y) for x,y in [('code','供应商编号'),('name','供应商名称'),('contact_person','联系人'),('phone','电话'),('address','地址'),('payment_terms','付款条件'),('note','备注')]),('code','name','short_name','contact_person','phone','note'),
   ('code','name','short_name','contact_person','phone','mobile','email','address','payment_terms','bank_info','tax_no','note','is_active')),
 'categories': Table(m.Category,'原料分类',(C('name','分类名称'),C('parent','上级分类'),C('sort_order','排序'),C('note','备注')),('name','note'),('name','parent','sort_order','note'),defaults={'kind':m.ItemKind.PURCHASED}),
 'product-categories': Table(m.Category,'产品分类',(C('name','分类名称'),C('parent','上级分类'),C('sort_order','排序'),C('note','备注')),('name','note'),('name','parent','sort_order','note'),department='business',write='product_categories',defaults={'kind':m.ItemKind.FINISHED}),
 'items': Table(m.Item,'原料列表',(C('code','原料编码'),C('name','原料名称'),C('category','原料分类'),*(C(k,v) for k,v in ATTRIBUTES.items()),C('brand','品牌'),C('manufacturer','生产厂家'),C('spec','技术参数'),C('supplier','默认供应商'),C('unit','单位'),C('stock','现存量'),C('purchase_price','原料参考价','purchase'),C('purchase_price_date','参考价日期','purchase'),C('latest_price','最近采购成交价','purchase'),C('latest_date','最近成交日期','purchase'),C('price_warning','价格提醒','purchase'),C('note','备注')),('code','name',*ATTRIBUTES,'brand','manufacturer','spec','supplier__name','note'),
   defaults={'kind':m.ItemKind.PURCHASED},filters={'category':'原料分类','supplier':'默认供应商','code':'精确编码',**ATTRIBUTES},groups=('category','supplier',*ATTRIBUTES),detail_url='item_price_history',zero_fields=('min_stock',)),
 'products': Table(m.Item,'产品列表',(C('code','成品编码'),C('name','产品名称'),C('category','分类'),*(C(k,v) for k,v in ATTRIBUTES.items()),C('brand','品牌'),C('manufacturer','生产厂家'),C('spec','技术参数'),C('unit','单位'),C('stock','现存量'),C('note','备注')),('code','name',*ATTRIBUTES,'brand','manufacturer','spec','note'),department='business',write='production_specs',defaults={'kind':m.ItemKind.FINISHED},filters={'category':'分类',**ATTRIBUTES},groups=('category',*ATTRIBUTES),detail_url='product_detail',zero_fields=('min_stock',)),
 'stock': Table(m.Item,'库存总览（原料与成品）',(C('code','档案编码'),C('name','名称'),C('kind','库存类型'),C('category','分类'),C('model_no','型号规格'),C('size_spec','尺寸规格'),C('spec','技术参数'),C('unit','单位'),C('stock','现存量'),C('valid_in','有效采购入库'),C('valid_out','有效领料/销售出库'),C('production_in','有效生产入库'),C('production_out','有效生产用料'),C('adjustments','冲销/更正/盘点净变动'),C('average_price','库存计价单价','purchase'),C('inventory_value','库存估值','purchase')),('code','name','model_no','size_spec','spec'),filters={'kind':'库存类型','category':'分类','supplier':'默认供应商','code':'精确编码'},groups=('category','supplier','kind'),readonly=True),
 'projects': Table(Project,'历史履约档案',(C('code','档案编号'),C('name','档案名称'),C('customer','客户'),C('manager','负责人'),C('status','状态'),C('start_date','开始日期'),C('end_date','交付日期'),C('progress','进度（%）'),C('contract_amount','合同金额','sales'),C('paid_amount','已收金额','sales'),C('note','备注')),('code','name','customer__name','description','note'),department='engineering',write='projects',filters={'customer':'客户','status':'状态','kind':'类型'},groups=('customer','status'),date='start_date',detail_url='project_detail'),
 'orders': Table(m.CustomerOrder,'客户订单',(C('order_no','客户订单号'),C('customer','客户'),C('status','打样/送样/交付阶段'),C('order_date','下单日期'),C('material_names','产品名称'),C('material_specs','产品规格'),C('quantity','产品数量'),C('amount','订单金额','sales'),C('operator_name','经办人'),C('note','备注')),('order_no','customer__name','note','lines__product__code','lines__product__name','lines__product__model_no','lines__product__size_spec','lines__product__spec'),department='business',write='sales',filters={'customer':'客户','status':'订单阶段'},groups=('customer','status'),date='order_date',create_url='customer_order_create',edit_url='customer_order_detail',detail_url='customer_order_detail'),
 'quotations': Table(m.CustomerOrder,'客户报价单',(C('order_no','报价单号'),C('customer','客户'),C('status','状态'),C('order_date','报价日期'),C('material_names','产品名称'),C('material_specs','产品规格'),C('quantity','产品数量'),C('amount','报价金额','sales'),C('operator_name','经办人'),C('note','备注')),('order_no','customer__name','note','lines__product__code','lines__product__name','lines__product__model_no','lines__product__size_spec','lines__product__spec'),department='business',write='sales',read='sales',filters={'customer':'客户'},groups=('customer',),date='order_date',defaults={'status':'quotation'},create_url='quotation_create',edit_url='customer_order_detail',detail_url='customer_order_detail'),
 'inbound': Table(m.InboundOrder,'采购入库单',(C('order_no','入库单号'),C('purchase_no','采购单号'),C('supplier','供应商'),C('inbound_date','入库日期'),C('material_names','物料名称'),C('material_specs','物料规格'),C('quantity','数量'),C('amount','单据总额','purchase'),C('paid_amount','已付款','purchase'),C('operator_name','经办人'),C('note','备注')),('order_no','purchase_no','receipt_no','supplier__name','note','lines__item__code','lines__item__name','lines__item__model_no','lines__item__size_spec','lines__item__spec'),write='inbound',filters={'supplier':'供应商'},groups=('supplier',),date='inbound_date',create_url='inbound_create',edit_url='inbound_edit',detail_url='inbound_detail'),
 'issues': Table(m.OutboundOrder,'实际领料单',(C('order_no','领料单号'),C('project','历史履约档案'),C('customer','客户'),C('outbound_date','领料日期'),C('material_names','物料名称'),C('material_specs','物料规格'),C('quantity','实际领用数量'),C('amount','领料成本','purchase'),C('operator_name','经办人'),C('usage_note','用途')),('order_no','project__code','project__name','customer__name','usage_note','lines__item__code','lines__item__name','lines__item__model_no','lines__item__size_spec','lines__item__spec'),department='production',write='raw_issue',filters={'project':'历史履约档案','customer':'客户'},groups=('project','customer'),date='outbound_date',defaults={'outbound_type':m.OutboundKind.PROJECT},create_url='issue_create',edit_url='issue_edit',detail_url='issue_detail'),
 'deliveries': Table(m.OutboundOrder,'发货单列表',(
     C('delivery_no','发货单号'),C('outbound_date','发货日期'),C('sales_order_no','客户订单号'),
     C('shipment_purpose','发货类型'),C('signature_status','签收进度'),C('material_names','产品名称'),C('material_specs','产品规格'),C('customer','收货客户'),C('quantity','发货数量'),
     C('amount','应收金额','delivery_amount'),C('received_amount','已收金额','delivery_amount'),
     C('unpaid_amount','未收金额','delivery_amount'),C('collection_progress','回款进度','delivery_amount'),C('operator_name','经办人')),
     ('order_no','delivery_no','sales_order_no','customer__name','operator_name','usage_note','lines__item__code','lines__item__name','lines__item__model_no','lines__item__size_spec','lines__item__spec'),
     department='business',write='sales',filters={'customer':'客户'},groups=('customer',),date='outbound_date',
     defaults={'outbound_type':m.OutboundKind.SALE},create_url='delivery_create',edit_url='delivery_edit',detail_url='delivery_detail'),
 'assemblies': Table(m.AssemblyOrder,'生产记录',(C('order_no','生产单号'),C('product','产品名称'),C('product_specification','产品规格'),C('quantity','完工数量'),C('assemble_date','生产日期'),C('operator_name','经办人'),C('note','备注')),('order_no','product__code','product__name','product__model_no','product__size_spec','product__spec','note'),department='production',write='production',filters={'product':'产品'},groups=('product',),date='assemble_date',create_url='assembly_create',edit_url='assembly_edit',detail_url='assembly_detail'),
 'incoming-invoices': Table(m.SupplierInvoice,'进项发票',(C('invoice_no','发票号码'),C('supplier','供应商'),C('purchase_order','采购单'),C('inbound_order','入库单'),C('invoice_date','开票日期'),C('amount','价税合计','purchase_finance'),C('tax_amount','税额','purchase_finance'),C('note','备注')),('invoice_no','supplier__name','purchase_order__order_no','note'),('supplier','inbound_order','invoice_no','invoice_date','invoice_type','amount','tax_amount','note'),write='finance',read='purchase_read',filters={'supplier':'供应商'},groups=('supplier',),date='invoice_date'),
 'outgoing-invoices': Table(ProjectInvoice,'销项发票',(C('invoice_no','发票号码'),C('project','历史履约档案'),C('invoice_date','开票日期'),C('amount','金额','sales'),C('note','备注')),('invoice_no','project__code','project__name','note'),('project','invoice_no','invoice_date','amount','note'),department='business',write='sales',read='sales',filters={'project':'历史履约档案'},groups=('project',),date='invoice_date'),
 'receipts': Table(m.Receipt,'客户收款',(C('order','送货单'),C('receipt_date','收款日期'),C('amount','收款金额','sales'),C('method','方式'),C('note','备注')),('order__delivery_no','order__customer__name','note'),('order','receipt_date','amount','method','note'),department='business',write='sales',read='sales',filters={'order':'送货单'},groups=('order',),date='receipt_date'),
 'payments': Table(m.SupplierPayment,'供应商付款',(C('order','采购单 / 历史入库单'),C('pay_date','付款日期'),C('amount','付款金额','purchase_finance'),C('method','方式'),C('note','备注')),('order__order_no','order__supplier__name','purchase_order__order_no','purchase_order__supplier__name','note'),('order','pay_date','amount','method','note'),write='purchase',read='purchase_read',filters={'order':'历史入库单','purchase_order':'采购单'},groups=('order','purchase_order'),date='pay_date'),
 'project-receipts': Table(ProjectReceipt,'历史履约收款',(C('project','历史履约档案'),C('receipt_date','收款日期'),C('amount','收款金额','sales'),C('method','方式'),C('note','备注')),('project__code','project__name','note'),('project','receipt_date','amount','method','note'),department='business',write='sales',read='sales',filters={'project':'历史履约档案'},groups=('project',),date='receipt_date'),
 'finance': Table(FinanceEntry,'财务收支',(C('date','日期'),C('voucher_no','凭证编号'),C('kind','类型'),C('summary','摘要'),C('amount','金额','finance'),C('account','账户'),C('purpose','用途'),C('project','产品/订单关联'),C('operator_name','经办人')),('voucher_no','summary','purpose','project','operator_name'),department='finance',write='finance',read='finance',filters={'account':'账户','kind':'类型','project':'产品/订单关联'},groups=('account','kind','project'),date='date'),
 'accounts': Table(FinanceAccount,'财务账户',(C('name','账户名称'),C('account_type','类型'),C('is_active','启用'),C('note','备注')),('name','account_type','note'),('name','account_type','is_active','note'),department='finance',write='finance',read='finance'),
 'ledger': Table(m.StockLedger,'库存流水',(C('created_at','时间'),C('item','物料名称'),C('item_specification','物料规格'),C('ledger_type','类型'),C('change_qty','变动数量'),C('balance_after','变动后结存'),C('ref_no','来源单号'),C('note','说明')),('item__code','item__name','item__model_no','item__size_spec','item__spec','ref_no','note'),filters={'item':'物料','ledger_type':'类型'},groups=('item','ledger_type'),date='created_at',readonly=True),
 'audit': Table(m.TableOperationAudit, '系统操作日志',
                (C('created_at', '时间'), C('actor', '操作人'), C('summary', '操作事项')), (),
                department='general_office', read='admin', filters={'actor': '操作人'}, date='created_at', readonly=True),
 'plans': Table(m.PlanningLine,'计划物料与事项',(C('line_type','类型'),C('item','物料名称'),C('item_specification','物料规格'),C('title','事项/摘要'),C('quantity','数量'),C('unit','单位'),C('unit_price','估算单价','purchase'),C('amount','估算金额','purchase'),C('date','日期'),C('operator_name','经办人'),C('remark','备注')),('item__code','item__name','item__model_no','item__size_spec','item__spec','title','remark'),('line_type','item','title','quantity','unit_price','date','operator_name','remark'),department='engineering',write='plans',filters={'project':'历史履约档案','product':'产品','customer_order':'客户订单','line_type':'类型'},date='date'),
}

if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
    CATALOG.update({
        'supplier-returns': Table(m.SupplierReturnRecord, '供应商退货', (
            C('reference', '退货单号'), C('supplier_name', '供应商'), C('origin', '原入库明细'),
            C('return_date', '登记日期'), C('quantity', '数量'), C('status', '状态'), C('reason', '退货原因'),
            C('note', '物流/结算处理记录')), ('reference', 'receipt_line__order__supplier__name',
            'receipt_line__order__order_no', 'receipt_line__item__name', 'reason'),
            ('reference', 'receipt_line', 'return_date', 'quantity', 'status', 'reason', 'note'),
            write='purchase_return_write', read='purchase_read', filters={'status': '状态'}, date='return_date',
            detail_url='supplier_return_detail'),
        'environmental-documents': Table(m.EnvironmentalDocument, '环保资料展示', (
            C('title', '资料名称'), C('reference', '报告/证书编号'), C('item', '物料或产品名称'), C('item_specification', '规格'),
            C('issued_date', '签发日期'), C('valid_until', '有效期至'), C('note', '说明')),
            ('title', 'reference', 'item__code', 'item__name', 'note'),
            ('title', 'reference', 'item', 'issued_date', 'valid_until', 'note'), department='engineering',
            write='quality_write', read='quality_read', date='issued_date'),
        'customer-purchase-plans': Table(m.CustomerPurchasePlan, '客户采购计划', (
            C('reference', '客户计划号'), C('customer', '客户'), C('product', '产品名称'), C('product_specification', '产品规格'),
            C('customer_code', '客户产品编码'), C('legacy_code', '旧产品编码'), C('specification', '客户产品规格'), C('expected_date', '预计交货日'),
            C('quantity', '计划数量'), C('status', '状态'), C('note', '备注')),
            ('reference', 'customer__name', 'product__code', 'product__name', 'customer_code', 'legacy_code', 'specification', 'note'),
            ('reference', 'customer', 'product', 'customer_code', 'legacy_code', 'specification', 'expected_date', 'quantity', 'status', 'note'),
            department='business', write='sales', read='dispatch_tools',
            filters={'customer': '客户', 'status': '状态'}, date='expected_date'),
    })

LIST_ROUTES = {'dashboard':'items','stock_report':'stock','category_list':'categories','supplier_list':'suppliers','customer_list':'customers','project_list':'projects','customer_order_list':'orders','quotation_list':'quotations','inbound_list':'inbound','issue_list':'issues','delivery_list':'deliveries','assembly_list':'assemblies','supplier_invoice_list':'incoming-invoices','outgoing_invoice_report':'outgoing-invoices','finance_list':'finance'}


def allowed(user, permission):
    return {
        '': lambda: True, 'admin': lambda: user.is_admin_role,
        'items': user.can_manage_items, 'inbound': user.can_inbound,
        'outbound': user.can_outbound, 'raw_issue': lambda: can_issue_raw(user),
        'projects': user.can_manage_projects,
        'sales': lambda: user.is_sales, 'purchase': user.can_view_purchase_price,
        'finance': lambda: user.is_finance_role,
        'purchase_read': lambda: user.can_view_purchase_price() or user.is_finance_role,
        'purchase_return_write': lambda: user.can_inbound() and user.can_view_purchase_price(),
        'quality_read': lambda: can_view_quality_library(user),
        'quality_write': lambda: can_edit_quality_library(user),
        'dispatch_tools': lambda: can_use_dispatch_tools(user),
        'production_specs': lambda: can_create_products(user) or user.is_engineer or user.is_project_manager,
        'product_categories': lambda: can_create_products(user),
        'production': user.can_run_production,
        'plans': lambda: user.can_manage_projects() or user.can_manage_items() or user.is_sales or user.is_engineer,
    }.get(permission, lambda: False)()


def can_write(user, table):
    return not table.readonly and allowed(user, table.write) and allowed(user, table.read)


def can_add(user, key, table):
    return can_write(user, table) and (key != 'products' or can_create_products(user))

for _key,_permission in [('suppliers','purchase_finance'),('customers','sales'),('orders','sales')]:
    CATALOG[_key].columns += (C('business_count','采购单及历史入库数' if _key=='suppliers' else '关联送货单数',_permission),
        C('business_amount','已履约采购金额' if _key=='suppliers' else '实际送货金额',_permission),
        C('business_paid','已付金额' if _key=='suppliers' else '已收金额',_permission),
        C('business_unpaid','未付金额' if _key=='suppliers' else '未收金额',_permission))
CATALOG['finance'].columns += (C('running_balance','账户流水余额','finance'),)

CATALOG['suppliers'].detail_url='supplier_detail'
CATALOG['stock'].columns = (*CATALOG['stock'].columns[:-3], C('sample_net', '样品领用与归还净变动'),
                           *CATALOG['stock'].columns[-3:])
