from django.core import signing
from django.db import connection

from .models import Item


VARIANT_FIELDS = ('model_no', 'brand', 'manufacturer', 'spec', 'unit', 'supplier_id', 'size_spec', 'thermal_conductivity')
CONFIRMATION = 'variant_confirmation_token'


def normalized(value):
    return ' '.join(value.split()).casefold() if isinstance(value, str) else value


def identity(item):
    return (item.kind, *(normalized(getattr(item, field)) for field in ('name', *VARIANT_FIELDS)))


def lock_identity(item):
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                           [f'factory.item.{item.kind}.{normalized(item.name)}'])


def duplicate_check(request, item, *, original=None, new_category='', scope='item', batch_confirmed=False):
    if original and identity(original) == identity(item):
        return {}
    name = normalized(item.name)
    candidates = (Item.objects.filter(kind=item.kind).exclude(pk=item.pk)
                  .select_related('category', 'supplier').order_by('-is_active', 'code'))
    # Use the indexed, case-insensitive lookup for ordinary names; normalize internal
    # whitespace consistently at the form boundary for new records.
    same = [other for other in candidates.filter(name__iexact=item.name) if normalized(other.name) == name]
    if not same:
        return {}
    exact = next((other for other in same if identity(other) == identity(item)), None)
    if exact:
        return {'duplicate': exact, 'message': '同名且规格、厂家、供应商等资料相同，请使用已有档案。停用档案请先核实。'}
    if batch_confirmed:
        return {}
    state = [request.user.pk, scope, item.pk, item.code, item.category_id, new_category, *identity(item)]
    salt = 'factory.item-variant.v1'
    try:
        if signing.loads(request.POST.get(CONFIRMATION, ''), salt=salt, max_age=900) == state:
            return {}
    except signing.BadSignature:
        pass
    return {'token': signing.dumps(state, salt=salt), 'labels': [str(other) for other in same[:5]],
            'message': f'已有 {len(same)} 条同名档案。确认型号、尺寸、厂家或供应商确实不同，再保存为独立档案。'}


def check_item_form(request, form, *, original=None):
    if not form.is_valid():
        return False
    lock_identity(form.instance)
    result = duplicate_check(request, form.instance, original=original,
                             new_category=form.cleaned_data.get('new_category', ''))
    form.variant_confirmation = result if result.get('token') else None
    if result.get('duplicate'):
        form.add_error('name', f"{result['message']} {result['duplicate']}")
    return not result
