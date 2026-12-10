"""inventory 路由 —— 物料/库存（公共）、采购、销售、生产"""
from django.urls import path
from django.conf import settings

from . import (
    views, views_category, views_issue, views_item, views_payable,
    views_procurement, views_sales, views_production,
)
from .item_forms import item_create, item_edit
from . import views_workspaces
from . import views_reports
from . import views_customer_orders, views_customer_po
from . import views_tables
from .record_reuse import record_reuse
from . import views_purchases as po
from . import views_product_completion as completion
from .views_documents import assembly_edit

urlpatterns = [
    path('record-reuse/<slug:key>/', record_reuse, name='record_reuse'),
    path('tables/audit/<int:pk>/open/', views_tables.audit_open, name='audit_open'),
    path('tables/catalog/', views_tables.table_catalog, name='table_catalog'),
    path('tables/settings/prices/', views_tables.price_settings, name='table_price_settings'),
    path('tables/attachments/<int:pk>/download/', views_tables.attachment_download, name='table_attachment_download'),
    path('tables/<slug:key>/', views_tables.table_page, name='table_page'),
    path('tables/<slug:key>/data/', views_tables.table_data, name='table_data'),
    path('tables/<slug:key>/form/', views_tables.table_form, name='table_form'),
    path('tables/<slug:key>/action/', views_tables.table_action, name='table_action'),
    path('tables/<slug:key>/<int:pk>/attachments/', views_tables.attachment_list, name='table_attachments'),

    path('workspace/', views_workspaces.workspace_home, name='workspace_home'),
    path('workspace/all/', views_workspaces.workspace_home, name='all_modules'),
    path('workspace/<slug:department_code>/',
         views_workspaces.department_workspace, name='department_workspace'),

    # ---------- 公共：库存与物料 ----------
    path('dashboard/', views.dashboard, name='dashboard'),
    path('stock/', views.stock_report, name='stock_report'),
    path('reports/period/', views_reports.period_report, name='period_report'),
    path('reports/company-cashflow/', views_reports.company_cashflow_report,
         name='company_cashflow_report'),
    path('reports/annual/', views_reports.annual_summary, name='annual_summary'),
    path('reports/stocktake/', views_reports.stocktake_report, name='stocktake_report'),
    path('reports/receivable/', views_reports.receivable_report, name='receivable_report'),
    path('reports/sales-profit/', views_reports.sales_profit_report, name='sales_profit_report'),
    path('reports/invoices/outgoing/', views_reports.invoice_report, name='outgoing_invoice_report'),
    path('reports/invoices/incoming/', views_reports.supplier_invoice_list, name='supplier_invoice_list'),
    path('reports/invoices/incoming/<int:pk>/edit/', views_reports.supplier_invoice_edit, name='supplier_invoice_edit'),
    path('reports/invoices/incoming/<int:pk>/delete/', views_reports.supplier_invoice_delete, name='supplier_invoice_delete'),
    path('inventory/export/', views.export_stock, name='inventory_export'),
    path('inventory/item/add/', item_create, name='item_create'),
    path('inventory/item/<int:pk>/edit/', item_edit, name='item_edit'),
    path('inventory/item/<int:pk>/prices/', views.item_price_history,
         name='item_price_history'),
    path('inventory/item/<int:pk>/delete/', views_item.item_delete,
         name='item_delete'),

    # ---------- 原料与产品分类 ----------
    path('categories/', views_category.category_list, name='category_list'),
    path('categories/new/', views_category.category_create, name='category_create'),
    path('categories/<int:pk>/edit/', views_category.category_edit,
         name='category_edit'),
    path('categories/<int:pk>/delete/', views_category.category_delete,
         name='category_delete'),
    path('production/product-categories/', views_category.product_category_list, name='product_category_list'),

    # ---------- 采购 ----------
    path('procurement/', views_procurement.procurement_home,
         name='procurement_home'),
    path('procurement/purchases/', po.purchase_list, name='purchase_list'),
    path('procurement/purchases/history/', po.purchase_legacy, name='purchase_legacy'),
    path('procurement/purchases/new/', po.purchase_form, name='purchase_create'),
    path('procurement/purchases/<int:pk>/', po.purchase_detail, name='purchase_detail'),
    path('procurement/purchases/<int:pk>/edit/', po.purchase_form, name='purchase_edit'),
    path('procurement/purchases/<int:pk>/delete/', po.purchase_delete, name='purchase_delete'),
    path('procurement/purchases/<int:pk>/decision/<slug:action>/', po.purchase_decide, name='purchase_decide'),
    path('procurement/purchases/<int:pk>/movement/<slug:action>/', po.purchase_move, name='purchase_move'),
    path('procurement/purchases/movements/<int:pk>/void/', po.purchase_move_void, name='purchase_move_void'),
    path('procurement/purchases/movements/<int:pk>/retry/', po.purchase_move_retry, name='purchase_move_retry'),
    path('procurement/purchases/<int:pk>/finance/<slug:kind>/', po.purchase_financial, name='purchase_financial'),
    path('procurement/purchases/<int:pk>/finance/<slug:kind>/<int:entry>/correct/', po.purchase_financial_correct, name='purchase_financial_correct'),
    path('procurement/purchases/<int:pk>/evidence/', po.purchase_attachment, name='purchase_attachment'),
    path('procurement/purchases/evidence/<int:pk>/', po.purchase_attachment_download, name='purchase_attachment_download'),
    path('sales/purchase-shipments/', po.purchase_shipments, name='purchase_shipments'),
    path('sales/purchase-shipments/<int:pk>/confirm/', po.purchase_ship_confirm, name='purchase_ship_confirm'),
    path('sales/purchase-shipments/<int:pk>/signature/', po.purchase_ship_sign, name='purchase_ship_sign'),
    path('procurement/suppliers/', views_procurement.supplier_list,
         name='supplier_list'),
    path('procurement/suppliers/<int:pk>/', views_procurement.supplier_detail,
         name='supplier_detail'),
    path('procurement/suppliers/new/', views_procurement.supplier_create,
         name='supplier_create'),
    path('procurement/suppliers/<int:pk>/edit/',
         views_procurement.supplier_edit, name='supplier_edit'),
    path('procurement/suppliers/<int:pk>/delete/',
         views_procurement.supplier_delete, name='supplier_delete'),
    path('procurement/inbound/', views_procurement.inbound_list,
         name='inbound_list'),
    path('procurement/inbound/new/', views_procurement.inbound_create,
         name='inbound_create'),
    path('procurement/inbound/<int:pk>/', views_procurement.inbound_detail,
         name='inbound_detail'),
    path('procurement/inbound/<int:pk>/edit/', views_procurement.inbound_edit,
         name='inbound_edit'),
    path('procurement/inbound/<int:pk>/delete/',
         views_procurement.inbound_delete, name='inbound_delete'),
    path('procurement/inbound/export/', views.export_inbound,
         name='inbound_export'),

    # ---------- 销售 ----------
    path('sales/', views_sales.sales_home, name='sales_home'),
    path('sales/customers/', views_sales.customer_list, name='customer_list'),
    path('sales/customers/new/', views_sales.customer_create,
         name='customer_create'),
    path('sales/customers/<int:pk>/edit/', views_sales.customer_edit,
         name='customer_edit'),
    path('sales/customers/<int:pk>/delete/', views_sales.customer_delete,
         name='customer_delete'),
    path('sales/orders/', views_customer_orders.customer_order_list,
         name='customer_order_list'),
    path('sales/orders/new/', views_customer_orders.customer_order_create,
         name='customer_order_create'),
    path('sales/orders/reply/', views_customer_po.customer_po_reply, name='customer_po_reply'),
    path('sales/orders/<int:pk>/contracts/', views_customer_po.customer_po_contracts, name='customer_po_contracts'),
    path('sales/orders/<int:pk>/contracts/<int:contract_pk>/', views_customer_po.customer_po_contract_download,
         name='customer_po_contract_download'),
    path('sales/quotations/', views_customer_orders.customer_order_list,
         name='quotation_list'),
    path('sales/quotations/new/', views_customer_orders.quotation_create,
         name='quotation_create'),
    path('sales/orders/<int:pk>/', views_customer_orders.customer_order_detail,
         name='customer_order_detail'),
    path('sales/orders/<int:pk>/formalize/', views_customer_orders.customer_order_formalize,
         name='customer_order_formalize'),
    path('sales/deliveries/', views_sales.delivery_list, name='delivery_list'),
    path('sales/deliveries/new/', views_sales.delivery_create,
         name='delivery_create'),
    path('sales/deliveries/<int:pk>/', views_sales.delivery_detail,
         name='delivery_detail'),
    path('sales/deliveries/<int:pk>/edit/', views_sales.delivery_edit,
         name='delivery_edit'),
    path('sales/deliveries/<int:pk>/delete/', views_sales.delivery_delete,
         name='delivery_delete'),
    path('sales/deliveries/<int:pk>/signature/', views_sales.delivery_signature, name='delivery_signature'),
    path('sales/deliveries/<int:pk>/print/', views_sales.delivery_print,
         name='delivery_print'),
    path('sales/deliveries/<int:pk>/receipt/', views_sales.receipt_create,
         name='receipt_create'),
    path('sales/receipts/<int:pk>/delete/', views_sales.receipt_delete,
         name='receipt_delete'),
    path('sales/deliveries/export/', views_sales.export_deliveries,
         name='delivery_export'),

    # ---------- 生产（成品） ----------
    path('production/', views_production.production_home,
         name='production_home'),
    path('production/products/', views_production.product_list,
         name='product_list'),
    path('production/products/new/', views_production.product_create,
         name='product_create'),
    path('production/products/<int:pk>/edit/', views_production.product_edit, name='product_edit'),
    path('production/products/<int:pk>/', views_production.product_detail,
         name='product_detail'),
    path('production/assemblies/', views_production.assembly_list,
         name='assembly_list'),
    path('production/assemblies/new/', views_production.assembly_create,
         name='assembly_create'),
    path('production/assemblies/<int:pk>/edit/', assembly_edit, name='assembly_edit'),
    path('production/assemblies/<int:pk>/', views_production.assembly_detail,
         name='assembly_detail'),
    path('production/assemblies/<int:pk>/delete/',
         views_production.assembly_delete, name='assembly_delete'),

    # ---------- 领料出库（项目/客户选填） ----------
    path('issue/', views_issue.issue_list, name='issue_list'),
    path('issue/new/', views_issue.issue_create, name='issue_create'),
    path('issue/<int:pk>/', views_issue.issue_detail, name='issue_detail'),
    path('issue/<int:pk>/edit/', views_issue.issue_edit, name='issue_edit'),
    path('issue/<int:pk>/delete/', views_issue.issue_delete,
         name='issue_delete'),
    path('issue/export/', views_issue.issue_export, name='issue_export'),

    # ---------- 供应商货款（应付账款，仅管理员/采购可见） ----------
    path('payable/', views_payable.payable_list, name='payable_list'),
    path('payable/export/', views_payable.payable_export,
         name='payable_export'),
    path('payable/<int:pk>/', views_payable.payable_detail,
         name='payable_detail'),
    path('payable/<int:pk>/export/', views_payable.payable_detail_export,
         name='payable_detail_export'),
    path('payable/order/<int:pk>/pay/', views_payable.payment_create,
         name='payment_create'),
    path('payable/payment/<int:pk>/delete/', views_payable.payment_delete,
         name='payment_delete'),
    path('payable/order/<int:pk>/due/', views_payable.inbound_due_update,
         name='inbound_due_update'),

    # ---------- 导入/导出（保留旧名） ----------
    path('import/items/', views.import_items, name='import_items'),
    path('import/template/', views.download_import_template,
         name='download_import_template'),
    path('export/items/', views.export_items, name='export_items'),
    path('export/stock/', views.export_stock, name='export_stock'),
    path('export/ledger/', views.export_ledger, name='export_ledger'),
    path('export/outbound/', views.export_outbound, name='export_outbound'),
    path('export/project-usage/', views.export_project_usage,
         name='export_project_usage'),
    path('export/suppliers/', views.export_suppliers, name='export_suppliers'),
]

if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
    from . import views_supplier_returns as supplier_returns
    from . import views_supplier_delivery as supplier_delivery
    urlpatterns += [
        path('procurement/supplier-returns/new/', supplier_returns.return_create, name='supplier_return_create'),
        path('procurement/supplier-returns/<int:pk>/', supplier_returns.return_detail, name='supplier_return_detail'),
    ]
    from .exchange_rates import rates_json
    from .views_item_conversion import item_convert
    from . import views_production_workflow as pw
    from . import views_engineering_tests as testing
    from . import views_engineering_labels as labels
    from . import views_issue_purchasing as issue_buy
    from . import views_finished_samples as samples
    from . import views_global_search as global_search
    from . import views_workspace_reports as workspace_reports
    from . import views_supplier_reconcile as supplier_reconcile
    from . import views_monthly_purchase as monthly_purchase
    from .views_order_department_work import order_department_document

    urlpatterns.extend([
        path('procurement/incoming-count/', workspace_reports.incoming_count, name='incoming_count_report'),
        path('shipping/reports/detail/', supplier_delivery.delivery_report, name='delivery_detail_report'),
        path('shipping/reports/customer-detail/', workspace_reports.delivery_report, {'scope': 'details'}, name='customer_delivery_detail_report'),
        path('procurement/supplier-delivery/<slug:source>/<int:pk>/', supplier_delivery.delivery_fields, name='supplier_delivery_fields'),
        path('shipping/reports/reconcile/', supplier_reconcile.reconcile_report, name='delivery_reconcile_report'),
        path('shipping/reports/reconcile/<slug:source>/<int:pk>/', supplier_reconcile.reconcile_detail, name='delivery_reconcile_detail'),
        path('shipping/reports/customer-reconcile/', workspace_reports.delivery_report, {'scope': 'reconcile'}, name='customer_delivery_reconcile_report'),
        path('shipping/reports/monthly/', monthly_purchase.listing, name='delivery_monthly_report'),
        path('shipping/reports/customer-monthly/', workspace_reports.delivery_report, {'scope': 'monthly'}, name='customer_delivery_monthly_report'),
        path('shipping/reports/customer-monthly/<int:customer_id>/', workspace_reports.customer_statement, name='customer_statement'),
        path('procurement/settlements/<int:supplier_id>/<str:month>/', monthly_purchase.detail, name='purchase_monthly_detail'),
        path('procurement/settlement-attachment/<int:pk>/', monthly_purchase.attachment, name='purchase_monthly_attachment'),
        path('shipping/reports/overdue/', workspace_reports.overdue_delivery, name='overdue_delivery_report'),
        path('shipping/cartons/', workspace_reports.carton_labels, name='delivery_carton_labels'),
        path('shipping/cartons/<int:pk>/<int:serial>.png', workspace_reports.carton_barcode, name='delivery_carton_barcode'),
        path('search/', global_search.search_page, name='global_search'),
        path('search/suggestions/', global_search.search_suggestions, name='global_search_suggestions'),
        path('finished-samples/', samples.sample_list, name='finished_sample_list'),
        path('finished-samples/<int:pk>/', samples.sample_detail, name='finished_sample_detail'),
        path('issue/quick-raw/', issue_buy.quick_raw, name='issue_quick_raw'),
        path('issue/purchase-requests/', issue_buy.purchase_requests, name='issue_purchase_list'),
        path('issue/purchase-requests/<int:pk>/', issue_buy.purchase_requests, name='issue_purchase_detail'),
        path('production/test-requests/', testing.request_list, {'department': 'production'}, name='production_test_requests'),
        path('procurement/test-requests/', testing.request_list, {'department': 'procurement'}, name='procurement_test_requests'),
        path('engineering/test-requests/', testing.request_list, {'department': 'engineering'}, name='engineering_test_requests'),
        path('test-requests/<int:pk>/', testing.request_detail, name='engineering_test_detail'),
        path('test-requests/<int:pk>/report/', testing.download_report, name='engineering_test_report'),
        path('engineering/product-tests/', completion.test_list, name='product_test_list'),
        path('engineering/labels/', labels.listing, name='engineering_label_list'),
        path('engineering/labels/new/', labels.editor, name='engineering_label_create'),
        path('engineering/labels/choices/', labels.choices, name='engineering_label_choices'),
        path('engineering/labels/<int:pk>/', labels.editor, name='engineering_label_edit'),
        path('engineering/labels/<int:pk>/delete/', labels.delete_label, name='engineering_label_delete'),
        path('engineering/labels/<int:pk>/print/', labels.issue_print, name='engineering_label_print'),
        path('engineering/labels/history/<int:pk>/', labels.print_detail, name='engineering_label_print_detail'),
        path('engineering/labels/history/<int:pk>/correct/', labels.correct_print, name='engineering_label_print_correct'),
        path('engineering/labels/history/<int:pk>/delete/', labels.delete_print, name='engineering_label_print_delete'),
        path('engineering/labels/history/<int:pk>/reprint/', labels.reprint, name='engineering_label_reprint'),
        path('engineering/labels/history/<int:pk>/browser-print/', labels.browser_print,
             name='engineering_label_browser_print'),
        path('engineering/labels/history/<int:pk>/label.png', labels.print_file, {'extension': 'png'},
             name='engineering_label_print_image'),
        path('engineering/labels/history/<int:pk>/label.pdf', labels.print_file, {'extension': 'pdf'},
             name='engineering_label_print_pdf'),
        path('engineering/labels/history/<int:pk>/label.docx', labels.print_file, {'extension': 'docx'},
             name='engineering_label_print_docx'),
        path('engineering/labels/history/<int:pk>/label.doc', labels.print_file, {'extension': 'doc'},
             name='engineering_label_print_doc'),
        path('engineering/labels/history/<int:pk>/confirm/', labels.confirm_print,
             name='engineering_label_print_confirm'),
        path('sales/orders/<int:pk>/department/<slug:department>/', order_department_document,
             name='order_department_document'),
        path('sales/orders/<int:order_id>/send-production/', pw.schedule_create, name='customer_order_send_production'),
        path('production/schedules/', pw.schedule_list, name='production_schedule_list'),
        path('production/schedules/new/', pw.schedule_create, name='production_schedule_create'),
        path('production/schedules/<int:pk>/', pw.schedule_detail, name='production_schedule_detail'),
        path('production/schedules/<int:pk>/edit/', pw.schedule_form, {'action': 'edit'}, name='production_schedule_edit'),
        path('production/schedules/<int:pk>/receive/', pw.schedule_form, {'action': 'receive'}, name='production_schedule_receive'),
        path('production/schedules/<int:pk>/issue/', pw.schedule_issue, name='production_schedule_issue'),
        path('production/finished-stock/', pw.batch_list, name='finished_batch_list'),
        path('production/finished-stock/<int:pk>/', pw.batch_detail, name='finished_batch_detail'),
        path('pricing/exchange-rates/', rates_json, name='exchange_rates'),
        path('inventory/item/<int:pk>/convert/<slug:source>/', item_convert, name='item_convert'),
        path('production/products/<int:pk>/completion/new/', completion.create_plan, name='product_completion_create'),
        path('production/products/<int:pk>/completion/<int:plan_id>/', completion.plan_detail, name='product_completion_detail'),
        path('production/products/<int:pk>/completion/<int:plan_id>/files/<int:attachment_id>/',
             completion.download_attachment, name='product_completion_file'),
    ])

# Existing navigation URLs use the common table UI; domain forms keep their routes.
from .table_registry import LIST_ROUTES
for _route in urlpatterns:
    if _route.name == 'customer_order_list' and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
        _route.callback = views_customer_po.customer_po_list
    elif _route.name in LIST_ROUTES:
        _route.callback = views_tables.table_alias(LIST_ROUTES[_route.name], _route.callback)

from .views_documents import document_form, outbound_approval_detail, outbound_approval_retry
from functools import partial
_DOCUMENT_ROUTES = {'inbound_create':'inbound','inbound_edit':'inbound',
    'issue_create':'issues','issue_edit':'issues','delivery_create':'deliveries','delivery_edit':'deliveries'}
for _route in urlpatterns:
    if _route.name in _DOCUMENT_ROUTES:
        _route.callback = partial(document_form, kind=_DOCUMENT_ROUTES[_route.name])

urlpatterns.append(path('outbound-approvals/<int:pk>/', outbound_approval_detail, name='outbound_approval_detail'))
urlpatterns.append(path('outbound-approvals/<int:pk>/retry/', outbound_approval_retry, name='outbound_approval_retry'))
