from django import template
from django.utils.formats import localize
from django.utils.html import format_html

register = template.Library()


@register.filter
def cny(value):
    if value is None or value == '':
        return '—'
    return format_html('<span class="jbr-money" data-cny="{}">CNY {}</span>',
                       str(value), localize(value))
