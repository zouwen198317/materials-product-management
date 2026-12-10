from django.urls import path
from . import views

urlpatterns = [
    path('finance/', views.entry_list, name='finance_list'),
    path('finance/new/', views.entry_create, name='finance_create'),
    path('finance/<int:pk>/edit/', views.entry_edit, name='finance_edit'),
    path('finance/<int:pk>/delete/', views.entry_delete, name='finance_delete'),
    path('finance/<int:pk>/attachments/', views.attachment_upload,
         name='finance_attachment_upload'),
    path('finance/attachments/<int:pk>/download/', views.attachment_download,
         name='finance_attachment_download'),
    path('finance/export/', views.entry_export, name='finance_export'),
    path('finance/accounts/', views.account_statistics, name='account_statistics'),
]

from inventory.table_registry import LIST_ROUTES
from inventory.views_tables import table_alias
for _route in urlpatterns:
    if _route.name in LIST_ROUTES:
        _route.callback = table_alias(LIST_ROUTES[_route.name], _route.callback)
