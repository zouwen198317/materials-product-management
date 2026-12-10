from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from accounts.departments import can_issue_raw

from . import models as m
from .catalog_attributes import ATTRIBUTES, attribute_datalists
from .issue_purchasing import visible_requests
from .item_duplicates import duplicate_check, lock_identity
from .purchase_services import purchase_read, purchase_write
from .table_services import audit


class QuickRawForm(forms.ModelForm):
    class Meta:
        model = m.Item
        fields = ('category', 'name', *ATTRIBUTES, 'brand', 'manufacturer', 'spec', 'unit', 'supplier')
        labels = {'name': '原料名称', 'category': '原料分类'}
        widgets = {'spec': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = m.Category.objects.filter(kind=m.ItemKind.PURCHASED)
        self.fields['supplier'].queryset = m.Supplier.objects.filter(is_active=True)
        for name in ATTRIBUTES:
            self.fields[name].widget.attrs['list'] = f'catalog-{name}'

    @property
    def attribute_options(self):
        return attribute_datalists(m.ItemKind.PURCHASED)


def raw_option(item, *, include_stock=True):
    return {'id': item.pk, 'label': str(item), 'unit': item.unit, 'active': item.is_active,
            'material_specification': item.material_specification,
            **({'stock': str(item.current_stock)} if include_stock else {})}


@login_required
@require_http_methods(['GET', 'POST'])
def quick_raw(request):
    if not can_issue_raw(request.user):
        raise PermissionDenied
    form = QuickRawForm(request.POST if request.method == 'POST' else None,
                        instance=m.Item(kind=m.ItemKind.PURCHASED))

    def payload(**extra):
        return {'html': render_to_string('inventory/tables/fields.html', {'form': form}, request=request), **extra}

    if request.method == 'GET':
        return JsonResponse(payload(ok=True, reuse=reverse('record_reuse', args=['issue-raw'])))
    if not form.is_valid():
        return JsonResponse(payload(ok=False, errors=form.errors), status=400)
    with transaction.atomic():
        item = form.save(commit=False)
        lock_identity(item)
        match = duplicate_check(request, item, scope='issue-raw')
        if match:
            extra = ({'duplicate': raw_option(match['duplicate'])} if 'duplicate' in match
                     else {'confirm_variant': {'token': match['token'], 'labels': match['labels']}})
            return JsonResponse(payload(ok=False, errors={'name': [match['message']]}, **extra), status=409)
        item.code = m.DocSequence.next_no('LLYL')
        item.save()
        audit(request.user, 'items', 'create', [item.pk], source='raw_issue', code=item.code,
              name=item.name, model_no=item.model_no, unit=item.unit, category_id=item.category_id)
    return JsonResponse({'ok': True, **raw_option(item)})


@login_required
@require_safe
def purchase_requests(request, pk=None):
    if not can_issue_raw(request.user) and not purchase_write(request.user):
        raise PermissionDenied
    queryset = visible_requests(request.user).select_related('requester')
    if pk is None:
        page = Paginator(queryset, 30).get_page(request.GET.get('page'))
        return render(request, 'inventory/issue_purchase_requests.html', {'page': page})
    source = get_object_or_404(queryset, pk=pk)
    can_buy = purchase_write(request.user)
    orders = {order.issue_group: order for order in source.purchase_orders.all()}
    groups = []
    catalog = m.Item.objects.in_bulk({row['item'] for group in source.payload['groups'] for row in group['rows']})
    for index, group in enumerate(source.payload['groups']):
        order = orders.get(index)
        if order and purchase_read(request.user):
            url = reverse('purchase_detail', args=[order.pk])
        elif not order and can_buy:
            url = reverse('purchase_create') + f'?issue_request={source.pk}&group={index}'
        else:
            url = None
        rows = [{**row, 'specification': row.get('specification') or (catalog[row['item']].material_specification
                  if row['item'] in catalog else '')} for row in group['rows']]
        groups.append({**group, 'rows': rows, 'order': order, 'url': url})
    return render(request, 'inventory/issue_purchase_requests.html', {
        'source': source, 'groups': groups, 'can_resume': can_issue_raw(request.user) and
        (request.user.pk == source.requester_id or request.user.is_admin_role),
    })
