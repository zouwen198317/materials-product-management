"""Identity input normalization and one-way verification."""
import re

from django.conf import settings
from django.utils.crypto import salted_hmac


def normalize_national_id(value):
    return re.sub(r'\s+', '', value or '').upper()


def national_id_hash(value):
    normalized = normalize_national_id(value)
    return salted_hmac(
        'accounts.national-id', normalized, secret=settings.SECRET_KEY,
        algorithm='sha256',
    ).hexdigest()
