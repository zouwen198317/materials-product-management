import logging
from contextlib import contextmanager
from pathlib import PurePosixPath

from django import forms
from django.db import transaction

from .models import InternalAttachment

LIMIT = 5
MAX_MB = 20
SUFFIXES = frozenset('jpg jpeg png gif webp bmp heic heif tif tiff pdf doc docx xls xlsx ppt pptx '
                     'txt csv odt ods zip rar 7z dwg dxf step stp'.split())
logger = logging.getLogger(__name__)


class MultiFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MessageFilesField(forms.FileField):
    def __init__(self):
        super().__init__(label='图片或文件', required=False, max_length=255, widget=MultiFileInput(attrs={
            'accept': ','.join('.' + ext for ext in sorted(SUFFIXES)), 'data-message-files': '',
            'aria-describedby': 'message-file-limits',
        }))

    def clean(self, data, initial=None):
        if not data:
            return []
        if len(data) > LIMIT:
            raise forms.ValidationError(f'最多上传 {LIMIT} 个附件。')
        clean_file = super().clean
        files = [clean_file(upload, initial) for upload in data]
        for upload in files:
            if PurePosixPath(upload.name).suffix[1:].lower() not in SUFFIXES or any(ord(c) < 32 for c in upload.name):
                raise forms.ValidationError(f'「{upload.name}」文件名或格式不支持。')
        if sum(upload.size for upload in files) > MAX_MB * 1024 * 1024:
            raise forms.ValidationError(f'附件合计不能超过 {MAX_MB} MB。')
        return files


@contextmanager
def attachment_transaction(uploads):
    written = []

    def save(message):
        for upload in uploads:
            attachment = InternalAttachment(message=message, original_name=upload.name, size=upload.size)
            attachment.file.save(upload.name, upload, save=False)
            written.append((attachment.file.storage, attachment.file.name))
            attachment.save()

    try:
        with transaction.atomic():
            yield save
    except Exception:
        for storage, name in written:
            try:
                storage.delete(name)
            except OSError:
                logger.exception('Could not remove rolled-back message attachment')
        raise
