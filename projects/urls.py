"""projects 路由"""
from django.urls import path

from . import views, views_board, views_business, views_docs

urlpatterns = [
    path('projects/', views.project_list, name='project_list'),
    path('projects/board/', views_board.project_board, name='project_board'),
    path('projects/gantt/', views_board.project_gantt, name='project_gantt'),
    path('projects/<int:pk>/status/', views_board.project_status_update,
         name='project_status_update'),
    path('projects/new/', views.project_create, name='project_create'),
    path('projects/<int:pk>/', views.project_detail, name='project_detail'),
    path('projects/<int:pk>/edit/', views.project_edit, name='project_edit'),
    path('projects/<int:pk>/delete/', views.project_delete,
         name='project_delete'),
    path('projects/<int:pk>/issue/', views.project_issue, name='project_issue'),
    path('projects/<int:pk>/devices/new/', views.project_device_create,
         name='project_device_create'),
    path('project-devices/<int:pk>/edit/', views.project_device_edit,
         name='project_device_edit'),
    path('project-devices/<int:pk>/delete/', views.project_device_delete,
         name='project_device_delete'),

    # ---------- 项目文档（需求→立项→研发→测试→检验→出货→签收） ----------
    path('projects/<int:pk>/documents/', views_docs.document_list,
         name='project_documents'),
    path('projects/<int:pk>/documents/upload/', views_docs.document_upload,
         name='document_upload'),
    path('documents/<int:pk>/delete/', views_docs.document_delete,
         name='document_delete'),
    path('documents/<int:pk>/download/', views_docs.document_download,
         name='document_download'),

    # ---------- 项目收款 / 开票（金额敏感） ----------
    path('projects/<int:pk>/receipt/', views_business.project_receipt_create,
         name='project_receipt_create'),
    path('projects/receipt/<int:pk>/edit/', views_business.project_receipt_edit,
         name='project_receipt_edit'),
    path('projects/receipt/<int:pk>/delete/', views_business.project_receipt_delete,
         name='project_receipt_delete'),
    path('projects/<int:pk>/invoice/', views_business.invoice_create,
         name='project_invoice_create'),
    path('projects/invoice/<int:pk>/edit/', views_business.invoice_edit,
         name='project_invoice_edit'),
    path('projects/invoice/<int:pk>/delete/', views_business.invoice_delete,
         name='project_invoice_delete'),

    # ---------- 客户生意 ----------
    path('customers/business/', views_business.customer_business,
         name='customer_business'),
    path('customers/business/export/', views_business.customer_business_export,
         name='customer_business_export'),
    path('customers/<int:pk>/business/', views_business.customer_business_detail,
         name='customer_business_detail'),
]

from inventory.table_registry import LIST_ROUTES
from inventory.views_tables import table_alias
for _route in urlpatterns:
    if _route.name in LIST_ROUTES:
        _route.callback = table_alias(LIST_ROUTES[_route.name], _route.callback)
