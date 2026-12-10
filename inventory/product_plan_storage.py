from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class ProductPlanStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(file_permissions_mode=0o600, directory_permissions_mode=0o700)

    @property
    def location(self):
        return str(getattr(settings, 'PRODUCT_PLAN_FILE_ROOT', settings.FINANCE_FILE_ROOT / 'product-plans'))

    def url(self, name):
        raise ValueError('Product plan attachments have no public URL')
