"""accounts 路由"""
from django.urls import path

from . import views

urlpatterns = [
    path('system/reset/', views.system_reset, name='system_reset'),
    path('system/reset/finance/', views.finance_reset, name='finance_reset'),
    path('system/reset/zero-column/', views.zero_business_column,
         name='zero_business_column'),
    path('profile/', views.profile, name='profile'),
    path('password/', views.change_password, name='change_password'),

    path('users/', views.user_list, name='user_list'),
    path('users/new/', views.user_create, name='user_create'),
    path('users/<int:pk>/registration/', views.registration_review, name='registration_review'),
    path('users/<int:pk>/edit/', views.user_edit, name='user_edit'),
    path('users/<int:pk>/reset-password/', views.user_reset_password,
         name='user_reset_password'),
    path('users/<int:pk>/delete/', views.user_delete, name='user_delete'),
]
