from django.db.models import Count
from django.db.models.functions import Trim

from .models import Item


ATTRIBUTES = {
    'model_no': '型号规格',
    'size_spec': '尺寸规格',
    'thermal_conductivity': '导热系数',
}


def attribute_filter(request, queryset, *, show_groups=True):
    key = request.GET.get('attr', '')
    value = request.GET.get('value', '').strip()
    if key not in ATTRIBUTES or not value or len(value) > Item._meta.get_field(key).max_length:
        key = value = ''
    # Keep group counts on the full search result, not the current page or selected value.
    groups = []
    if show_groups:
        params = request.GET.copy()
        for name in ('attr', 'value', 'page', 'format'):
            params.pop(name, None)
        clear_query = '?' + params.urlencode()
        for field, label in ATTRIBUTES.items():
            entries = list(queryset.order_by().annotate(attribute_value=Trim(field)).exclude(attribute_value='')
                           .values('attribute_value').annotate(count=Count('pk', distinct=True))
                           .order_by('-count', 'attribute_value')[:21])
            for entry in entries[:20]:
                params['attr'], params['value'] = field, entry['attribute_value']
                entry['url'] = '?' + params.urlencode()
            groups.append({'label': label, 'key': field, 'entries': entries[:20], 'more': len(entries) > 20})
    else:
        clear_query = ''
    if key:
        queryset = queryset.alias(selected_attribute=Trim(key)).filter(selected_attribute=value)
    return queryset, {'attribute_key': key, 'attribute_label': ATTRIBUTES.get(key), 'attribute_value': value,
                      'attribute_groups': groups, 'attribute_clear_query': clear_query}


def attribute_datalists(kind):
    items = Item.objects.filter(kind=kind, is_active=True)
    return {field: items.order_by().annotate(option=Trim(field)).exclude(option='').values('option')
            .annotate(count=Count('pk')).order_by('-count', 'option').values_list('option', flat=True)[:50]
            for field in ATTRIBUTES}
