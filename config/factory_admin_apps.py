from django.contrib.admin.apps import AdminConfig


class FactoryAdminConfig(AdminConfig):
    default_site = 'config.factory_admin.FactoryAdminSite'
