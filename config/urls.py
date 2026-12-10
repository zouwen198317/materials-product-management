"""URL 配置"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.shortcuts import redirect
from django.urls import path, include

from accounts import views as account_views

# ---------- Django 后台品牌名（默认显示 “Django 管理”）----------
admin_label = '后台管理' if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else '管理系统'
admin.site.site_header = f'{settings.SITE_NAME} {admin_label}'
admin.site.site_title = admin.site.site_header
admin.site.index_title = '管理首页'
# Staff/model flags alone cannot grant access to company business administration.
if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
    admin.site.has_permission = lambda request: bool(request.user.is_active and request.user.is_staff and request.user.is_admin_role)
admin.site.disable_action('delete_selected')


def home(request):
    """Open the signed-in user's department workspace from the site root."""
    return redirect('workspace_home')


urlpatterns = [
    path('', home, name='home'),
    path('admin/', admin.site.urls),

    # 账号：登录/注册/退出
    path('accounts/login/', account_views.AppLoginView.as_view(), name='accounts_login'),
    path('accounts/register/', account_views.register, name='register'),
    path('accounts/logout/', account_views.AppLogoutView.as_view(), name='accounts_logout'),

    # 账号：个人资料、修改密码、用户管理
    path('accounts/', include('accounts.urls')),

    path('', include('inventory.urls')),
    path('', include('projects.urls')),
    path('', include('finance.urls')),
]

if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
    from accounts import views_internal_messages as internal, views_suggestions
    from accounts import views_internal_alerts as alerts

    urlpatterns += [
        path('messages/', internal.inbox, name='internal_inbox'),
        path('messages/alerts/', alerts.feed, name='internal_alert_feed'),
        path('messages/alerts/<int:pk>/', alerts.claim, name='internal_alert_claim'),
        path('messages/documents/', internal.document_center, name='internal_documents'),
        path('messages/attachments/<int:pk>/', internal.attachment_download, name='internal_attachment'),
        path('messages/new/', internal.compose, name='internal_compose'),
        path('messages/new/<slug:source_kind>/<int:pk>/', internal.compose, name='internal_linked_notice'),
        path('messages/sign/new/', internal.compose, {'mode': 'sign'}, name='internal_sign_compose'),
        path('messages/sign/<slug:source_kind>/<int:pk>/', internal.compose, {'mode': 'sign'}, name='internal_linked_sign'),
        path('messages/<int:pk>/', internal.detail, name='internal_detail'),
        path('messages/<int:pk>/read/', internal.mark_read, name='internal_read'),
        path('messages/<int:pk>/decide/', internal.decide, name='internal_decide'),
        path('messages/departments/', internal.department_home, name='department_messages_home'),
        path('messages/departments/<slug:code>/', internal.department_inbox, name='department_messages'),
        path('messages/departments/<slug:code>/attachments/<int:pk>/', internal.attachment_download,
             name='department_message_attachment'),
        path('messages/departments/<slug:code>/<int:pk>/', internal.department_detail, name='department_message_detail'),
        path('suggestions/', views_suggestions.suggestions, name='suggestions'),
        path('suggestions/delete/', views_suggestions.suggestion_delete, name='suggestion_delete'),
        path('suggestions/attachments/<int:pk>/download/', views_suggestions.suggestion_attachment_download,
             name='suggestion_attachment_download'),
        path('suggestions/<int:pk>/resolve/', views_suggestions.suggestion_resolve,
             name='suggestion_resolve'),
        path('suggestions/<int:pk>/reply/', views_suggestions.suggestion_reply,
             name='suggestion_reply'),
    ]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
