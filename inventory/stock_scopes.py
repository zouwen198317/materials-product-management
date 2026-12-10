from django.conf import settings
from django.core.exceptions import ValidationError

from .models import ItemKind


STOCK_SCOPES = {
    '': '库存总览（原料与成品）',
    ItemKind.PURCHASED: '原料库存',
    ItemKind.FINISHED: '成品库存',
}


def stock_scopes():
    if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
        return {ItemKind.PURCHASED: '原料库存', ItemKind.FINISHED: '产品库存'}
    return STOCK_SCOPES


def stock_scope(params):
    scopes = stock_scopes()
    kind = params.get('kind', '').strip()
    if not kind:
        kind = next(iter(scopes))
    if kind not in scopes:
        raise ValidationError('库存类型无效，请选择原料库存或产品库存。')
    return kind, scopes[kind]
