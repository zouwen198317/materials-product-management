from django.contrib import admin
from django.conf import settings
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm

from .forms import AccountFieldsMixin
from .models import RegistrationStatus, User


class ManagedUserCreationForm(AccountFieldsMixin, UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = User


class ManagedUserChangeForm(AccountFieldsMixin, UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    form = ManagedUserChangeForm
    add_form = ManagedUserCreationForm
    list_display = ('username', 'login_name', 'get_full_name', 'role', 'department',
                    'phone', 'is_active', 'is_staff')
    list_filter = ('role', 'registration_status', 'is_active', 'is_staff')
    search_fields = ('username', 'login_name', 'first_name', 'last_name', 'department')
    readonly_fields = ('registration_status',)
    fieldsets = BaseUserAdmin.fieldsets + (
        ('扩展信息', {'fields': ('login_name', 'role', 'department', 'phone', 'registration_status')}),
    )
    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        ('扩展信息', {'fields': ('login_name', 'role', 'department', 'phone')}),
    )

    # Keep account changes behind the managed workflow and its last-admin guard.
    def has_add_permission(self, request):
        return getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory' and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            return False
        if obj and obj.registration_status in (RegistrationStatus.PENDING, RegistrationStatus.REJECTED):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            return False
        if obj and obj.registration_status in (RegistrationStatus.PENDING, RegistrationStatus.REJECTED):
            return False
        return super().has_delete_permission(request, obj)
