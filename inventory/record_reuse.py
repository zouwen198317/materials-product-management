"""Read-only source data for the new-record editors."""
from dataclasses import dataclass
import re

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from accounts.departments import can_issue_raw
from accounts.models import InternalMessage, InternalMessageKind
from finance.models import FinanceEntry
from . import models as m
from .catalog_attributes import ATTRIBUTES
from .table_registry import CATALOG, can_add


@dataclass(frozen=True)
class Source:
    fields: str
    search: str = ''
    lines: str = ''
    price: str = ''


ITEM_FIELDS = 'name category unit brand manufacturer spec note min_stock ' + ' '.join(ATTRIBUTES)
PARTY_FIELDS = 'name short_name contact_person phone mobile email address delivery_address payment_terms bank_info tax_no note'
PRODUCT_LINE = 'product quantity unit_price remark'
DOCUMENT_LINE = 'item quantity unit_price remark'
SOURCES = {
    'items': Source(ITEM_FIELDS + ' supplier purchase_price', price='purchase'),
    'issue-raw': Source(ITEM_FIELDS + ' supplier'),
    'products': Source(ITEM_FIELDS),
    'categories': Source('name parent sort_order note'),
    'product-categories': Source('name parent sort_order note'),
    'customers': Source(PARTY_FIELDS),
    'suppliers': Source(PARTY_FIELDS.replace(' delivery_address', '')),
    'projects': Source('name customer description'),
    'accounts': Source('name account_type note'),
    'plans': Source('item title quantity unit_price remark'),
    'customer-purchase-plans': Source('customer product customer_code legacy_code specification quantity note'),
    'environmental-documents': Source('title item note'),
    'incoming-invoices': Source('supplier invoice_type'),
    'outgoing-invoices': Source('note'),
    'payments': Source('method'),
    'receipts': Source('method'),
    'project-receipts': Source('method'),
    'finance': Source('kind summary amount account purpose project'),
    'purchases': Source('supplier terms invoice_required note',
                        'order_no supplier__name lines__item__code lines__item__name lines__item__model_no lines__item__size_spec lines__item__spec note',
                        'item spec quantity unit_price unit purpose note', 'purchase'),
    'inbound': Source('supplier note', lines=DOCUMENT_LINE, price='purchase'),
    'issues': Source('usage_note', lines=DOCUMENT_LINE, price='purchase'),
    'issue-approvals': Source('usage_note', price='purchase'),
    'bom': Source('', lines='component quantity remark'),
    'deliveries': Source('customer usage_note', lines=DOCUMENT_LINE, price='sales'),
    'orders': Source('customer note', lines=PRODUCT_LINE, price='sales'),
    'quotations': Source('customer note', lines=PRODUCT_LINE, price='sales'),
    'assemblies': Source('product quantity note'),
    'schedules': Source('outsourced contractor note', 'order_no product__code product__name product__model_no product__size_spec customer_order__order_no note contractor'),
    'engineering-tests': Source('item supplier requirements', 'item_code item_name item_model item__size_spec item__spec requirements'),
    'finished-samples': Source('product quantity purpose', 'product__code product__name product__model_no product__size_spec product__spec purpose'),
    'completion': Source('customer purpose quantity note', 'batch_name product__code product__name product__model_no note'),
    'labels': Source('customer supplier product_name part_number specification conductivity quantity unit',
                     'customer supplier product_name part_number specification conductivity'),
    'internal-message': Source('title body', 'title body'),
    'internal-sign': Source('title body', 'title body'),
    'supplier-returns': Source('quantity reason', 'reference receipt_line__item__name receipt_line__item__code receipt_line__item__model_no reason'),
}


def source_queryset(request, key):
    user = request.user
    if key in ('internal-message', 'internal-sign'):
        kind = InternalMessageKind.REQUEST if key == 'internal-sign' else InternalMessageKind.NOTICE
        return InternalMessage.objects.filter(sender=user, kind=kind, source_kind='')
    if key == 'issue-approvals':
        from .outbound_approval import visible
        if not can_add(user, 'issues', CATALOG['issues']):
            raise PermissionDenied
        return visible(user).filter(kind='issues', result__isnull=True)
    if key == 'bom':
        from accounts.departments import can_manage_products
        if not can_manage_products(user):
            raise PermissionDenied
        return m.Item.objects.filter(kind=m.ItemKind.FINISHED, bom_lines__isnull=False).distinct()
    if key == 'issue-raw':
        if not can_issue_raw(user):
            raise PermissionDenied
        return m.Item.objects.filter(kind=m.ItemKind.PURCHASED)
    if key == 'purchases':
        from .purchase_services import purchase_read, purchase_write
        if not (purchase_read(user) and purchase_write(user)):
            raise PermissionDenied
        return m.PurchaseOrder.objects.select_related('supplier')
    if key == 'schedules':
        from .views_production_workflow import can_manage_schedules
        if not (can_manage_schedules(user) or user.is_sales):
            raise PermissionDenied
        return m.ProductionSchedule.objects.select_related('customer_order', 'product')
    if key == 'engineering-tests':
        from .views_engineering_tests import _can_act, visible_test_requests
        department = request.GET.get('scope', '')
        if department not in m.EngineeringTestRequest.Department.values or not _can_act(user, department):
            raise PermissionDenied
        return visible_test_requests(user).filter(department=department).select_related('item')
    if key == 'finished-samples':
        from .views_finished_samples import can_access_finished_samples, visible_samples
        if not can_access_finished_samples(user):
            raise PermissionDenied
        return visible_samples(user).select_related('product')
    if key == 'completion':
        from .views_product_completion import can_manage_completion_plan
        if not can_manage_completion_plan(user):
            raise PermissionDenied
        product_id = request.GET.get('scope', '')
        if not re.fullmatch(r'[0-9]{1,18}', product_id):
            raise PermissionDenied
        return m.ProductCompletionPlan.objects.filter(product_id=int(product_id)).select_related('product')
    if key == 'labels':
        from .views_engineering_labels import guard
        guard(request)
        return m.EngineeringLabel.objects.all()
    if key == 'supplier-returns':
        from .views_supplier_returns import access
        access(user, write=True)
        return m.SupplierReturnRecord.objects.select_related('receipt_line__item')
    if key == 'finance':
        if not user.is_finance_role:
            raise PermissionDenied
        return FinanceEntry.objects.select_related('account')
    from .views_tables import config
    table = config(key, user)
    if not can_add(user, key, table):
        raise PermissionDenied
    qs = table.model.objects.filter(**table.defaults)
    if key == 'orders':
        qs = qs.exclude(status=m.CustomerOrderStatus.QUOTATION)
    if key == 'plans':
        scope = request.GET.get('scope', 'material')
        if scope not in ('material', 'task'):
            raise Http404
        qs = qs.filter(line_type=scope)
    return qs


def field_values(obj, names, *, include_price=False):
    values = {}
    for name in names.split():
        if name in ('purchase_price', 'unit_price') and not include_price:
            continue
        field = obj._meta.get_field(name)
        value = getattr(obj, field.attname)
        values[name] = '' if value is None else str(value)
    return values


def option_label(obj):
    if isinstance(obj, m.Item):
        return f'{obj.code} · {obj.name} · {obj.material_specification or "未填规格"}'
    if isinstance(obj, (m.CustomerOrder, m.PurchaseOrder, m.InboundOrder, m.OutboundOrder)):
        party = getattr(obj, 'supplier', None) or getattr(obj, 'customer', None)
        number = getattr(obj, 'delivery_no', None) or obj.order_no
        return f'{number} · {party.name}' if party else number
    if isinstance(obj, m.AssemblyOrder):
        return f'{obj.order_no} · {obj.product.code} · {obj.product.name}'
    if isinstance(obj, m.ProductionSchedule):
        return f'{obj.order_no} · {obj.customer_order.order_no} · {obj.product.name}'
    if isinstance(obj, m.OutboundApproval):
        return f'签核 SQ-{obj.pk} · {obj.get_status_display()}'
    if isinstance(obj, m.FinishedSampleRequest):
        return f'{obj.number} · {obj.product_label}'
    if isinstance(obj, FinanceEntry):
        return f'{obj.date} · {obj.summary}'
    return str(obj)


def may_copy_price(user, key, source, obj):
    if key == 'plans' and obj.product_id:
        from accounts.departments import can_view_product_material_price
        return can_view_product_material_price(user)
    if source.price == 'sales':
        return user.can_view_sales_amount()
    return (key == 'plans' or source.price == 'purchase') and user.can_view_purchase_price()


@login_required
@require_GET
@never_cache
def record_reuse(request, key):
    if key not in SOURCES:
        raise Http404
    source = SOURCES[key]
    queryset = source_queryset(request, key)
    selected = request.GET.get('id')
    if selected is not None:
        if not re.fullmatch(r'[0-9]{1,18}', selected):
            raise Http404
        obj = get_object_or_404(queryset, pk=selected)
        price = may_copy_price(request.user, key, source, obj)
        maximum = 100 if key == 'purchases' else 1000
        fields = {}
        lines = None
        if key == 'bom':
            lines = [field_values(line, source.lines, include_price=price) for line in obj.bom_lines.all()[:maximum + 1]]
        elif key == 'issue-approvals':
            fields['usage_note'] = obj.payload['header'].get('usage_note') or ''
            lines = [{name: str(row.get('item_id' if name == 'item' else name) or '')
                      for name in DOCUMENT_LINE.split() if name != 'unit_price' or price}
                     for row in obj.payload['lines'][:maximum + 1]]
        else:
            fields = field_values(obj, source.fields, include_price=price)
            if source.lines:
                lines = [field_values(line, source.lines, include_price=price) for line in obj.lines.all()[:maximum + 1]]
        return JsonResponse({'label': option_label(obj), 'fields': fields,
                             'lines': lines if lines is None else lines[:maximum],
                             'lines_truncated': lines is not None and len(lines) > maximum})
    query = request.GET.get('q', '').strip()[:150]
    if query:
        table_key = {'issue-raw': 'items', 'bom': 'products'}.get(key, key)
        search = ('payload__header__usage_note', 'payload__items') if key == 'issue-approvals' else (
            source.search.split() or CATALOG[table_key].search)
        match = Q()
        for field in search:
            match |= Q(**{field + '__icontains': query})
        number = query.split('-')[-1]
        if re.fullmatch(r'[0-9]{1,18}', number) and key in ('engineering-tests', 'finished-samples', 'issue-approvals'):
            match |= Q(pk=int(number))
        queryset = queryset.filter(match).distinct()
    rows = list(queryset.order_by('-pk')[:31])
    return JsonResponse({'results': [{'id': obj.pk, 'label': option_label(obj)} for obj in rows[:30]], 'more': len(rows) > 30})
