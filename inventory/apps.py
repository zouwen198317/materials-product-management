from django.apps import AppConfig
from django.conf import settings


class InventoryConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'inventory'

    def ready(self):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            from . import audit_signals  # noqa: F401
