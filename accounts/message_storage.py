from os.path import abspath
from uuid import uuid4

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


def internal_attachment_path(instance, filename):
    return f'{instance.message_id}/{uuid4().hex}'


@deconstructible
class MessagePrivateStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(file_permissions_mode=0o600, directory_permissions_mode=0o700)

    @property
    def base_location(self):
        return str(getattr(settings, 'MESSAGE_ATTACHMENT_ROOT', settings.BASE_DIR / 'message-private'))

    @property
    def location(self):
        return abspath(self.base_location)

    def url(self, name):
        raise ValueError('Message attachments have no public URL')
