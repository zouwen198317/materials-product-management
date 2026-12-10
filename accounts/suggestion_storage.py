from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class SuggestionPrivateStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(file_permissions_mode=0o600, directory_permissions_mode=0o700)

    @property
    def base_location(self):
        return str(getattr(settings, 'SUGGESTION_ATTACHMENT_ROOT', settings.BASE_DIR / 'suggestion-private'))

    @property
    def location(self):
        return abspath(self.base_location)

    def url(self, name):
        raise ValueError('Suggestion attachments have no public URL')
from os.path import abspath
