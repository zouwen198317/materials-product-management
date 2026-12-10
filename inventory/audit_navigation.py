"""Open the business record behind a log through explicitly allowed page routes."""
from urllib.parse import urlencode

from django.apps import apps
from django.urls import Resolver404, resolve, reverse

from .audit_display import AUTH_ACTIONS
from .table_registry import CATALOG

# model, detail page, list page
PAGES = {
    'purchases': ('inventory.PurchaseOrder', 'purchase_detail', 'purchase_list'),
    'purchase-monthly': ('inventory.MonthlyPurchaseStatement', '', 'delivery_monthly_report'),
    'production_schedules': ('inventory.ProductionSchedule', 'production_schedule_detail', 'production_schedule_list'),
    'finished_batches': ('inventory.FinishedBatch', 'finished_batch_detail', 'finished_batch_list'),
    'finished_sample': ('inventory.FinishedSampleRequest', 'finished_sample_detail', 'finished_sample_list'),
    '工程送检': ('inventory.EngineeringTestRequest', 'engineering_test_detail', 'engineering_test_requests'),
    '出库签核': ('inventory.OutboundApproval', 'outbound_approval_detail', 'internal_inbox'),
    '工程标签': ('inventory.EngineeringLabel', 'engineering_label_edit', 'engineering_label_list'),
    '标签打印记录': ('inventory.EngineeringLabelPrint', 'engineering_label_print_detail', 'engineering_label_list'),
    '用户权限': ('accounts.User', 'user_edit', 'user_list'),
    '个人信息': ('accounts.InternalMessage', 'internal_detail', 'internal_inbox'),
    '部门信息': ('accounts.InternalMessage', 'internal_detail', 'department_messages_home'),
    '改善建议': ('accounts.ImprovementSuggestion', '', 'suggestions'),
    '产品完成计划': ('inventory.ProductCompletionPlan', '', 'product_list'),
}


def _list_url(key, obj=None, event=None):
    params = {}
    if obj is not None:
        params['record'] = obj.pk
        if key == 'plans':
            params.update({name: getattr(obj, name + '_id') for name in
                           ('product', 'customer_order', 'project') if getattr(obj, name + '_id')})
    elif event is not None and event.count <= 1 and event.object_label:
        params['q'] = event.object_label
    url = reverse('table_page', args=[key])
    return url + ('?' + urlencode(params) if params else '')


def destination(event):
    """Return a safe page and whether the original record has been removed.

    The stored request path is only resolved for metadata. It is never used as
    a redirect target because it can be a delete or other action endpoint.
    """
    try:
        match = resolve(event.path)
        route, kwargs = match.url_name, match.kwargs
    except Resolver404:
        route, kwargs = '', {}
    if route in AUTH_ACTIONS or route in ('profile', 'change_password', 'register'):
        return reverse('profile'), False
    if event.table == 'settings':
        return reverse('table_page', args=['items']), False

    key = event.table
    model_name = key if '.' in key else ''
    if key == '工程标签' and event.action not in ('新增', '修改', '删除标签'):
        key = '标签打印记录'
    if model_name:
        key = next((name for name, page in PAGES.items() if page[0] == model_name), key)
        key = next((name for name, table in CATALOG.items()
                    if table.model._meta.label == model_name), key)
    if model_name in ('inventory.Item', 'inventory.Category'):
        product = route.startswith('product_') or kwargs.get('key') in ('products', 'product-categories')
        key = ('products' if product else 'items') if model_name == 'inventory.Item' else (
            'product-categories' if product else 'categories')
    if model_name == 'inventory.OutboundOrder':
        key = 'deliveries' if route.startswith('delivery_') else 'issues'

    table = CATALOG.get(key)
    page = PAGES.get(key)
    if table:
        model = table.model
    elif page:
        model = apps.get_model(page[0])
    else:
        return _related_destination(event, model_name, kwargs)

    pk = str(event.object_id or '')
    if not pk and event.count <= 1:
        pk = str(kwargs.get('pk') or '')
    obj = None
    if event.count <= 1 and pk.isdigit() and len(pk) <= 18:
        binary_fields = [field.name for field in model._meta.concrete_fields
                         if field.get_internal_type() == 'BinaryField']
        obj = model._default_manager.defer(*binary_fields).filter(pk=pk).first()
    removed = bool(pk and event.count <= 1 and obj is None)

    if obj is not None:
        if model._meta.label == 'inventory.Item':
            key = 'products' if obj.kind == 'finished' else 'items'
            table = CATALOG[key]
        elif model._meta.label == 'inventory.Category':
            key = 'product-categories' if obj.kind == 'finished' else 'categories'
            table = CATALOG[key]
        elif model._meta.label == 'inventory.OutboundOrder':
            key = 'deliveries' if obj.outbound_type == 'sale' else 'issues'
            table = CATALOG[key]
        if key == 'purchase-monthly':
            return reverse('purchase_monthly_detail', kwargs={'supplier_id': obj.supplier_id, 'month': obj.month.strftime('%Y-%m')}), False
        if key == '产品完成计划':
            return reverse('product_completion_detail', kwargs={'pk': obj.product_id, 'plan_id': obj.pk}), False
        if key == '改善建议':
            # Suggestions use a paginated list with inline reply controls.
            from accounts.views_suggestions import PAGE_SIZE
            prior = model.objects.filter(pk__gt=obj.pk).count()
            return reverse('suggestions') + '?' + urlencode({'status': 'all', 'page': prior // PAGE_SIZE + 1}), False
        detail = table.detail_url if table else page[1]
        if key in ('items', 'categories', 'product-categories'):
            detail = ''
        if detail:
            return reverse(detail, args=[obj.pk]), False
        return _list_url(key, obj=obj), False
    if table:
        # A deleted plan cannot supply its parent filter. Its product list remains available.
        if key == 'plans':
            return reverse('product_list'), removed
        return _list_url(key, event=event), removed
    params = {'tab': 'history'} if key == '标签打印记录' else {}
    url = reverse(page[2])
    return url + ('?' + urlencode(params) if params else ''), removed


def _related_destination(event, model_name, kwargs):
    """Resolve child rows to their owning form, without exposing their fields."""
    if model_name == 'accounts.SystemResetAudit':
        from .audit_display import audit_route
        route, _ = audit_route(event.path)
        return reverse('finance_reset' if route == 'finance_reset' else 'system_reset'), False
    if model_name == 'inventory.PurchaseMovement':
        pk = str(event.object_id or '')
        movement = apps.get_model(model_name).objects.select_related('line').filter(pk=pk).first() if pk.isdigit() and len(pk) <= 18 else None
        if movement:
            return reverse('purchase_detail', args=[movement.line.order_id]), False
        return reverse('purchase_list'), bool(pk)
    parents = {
        'accounts.ImprovementSuggestionReply': ('accounts.ImprovementSuggestionReply', 'suggestion_id', 'suggestions'),
        'inventory.PurchaseDecision': ('inventory.PurchaseDecision', 'order_id', 'purchase_detail'),
        'inventory.ProductCompletionCheck': ('inventory.ProductCompletionCheck', 'plan_id', 'product_list'),
    }
    if model_name in parents:
        model, parent_field, route = parents[model_name]
        pk = str(event.object_id or '')
        obj = apps.get_model(model).objects.filter(pk=pk).first() if pk.isdigit() and len(pk) <= 18 else None
        if obj and route == 'purchase_detail':
            return reverse(route, args=[getattr(obj, parent_field)]), False
        if obj and model_name == 'inventory.ProductCompletionCheck':
            return reverse('product_completion_detail', kwargs={'pk': obj.plan.product_id, 'plan_id': obj.plan_id}), False
        if obj and model_name == 'accounts.ImprovementSuggestionReply':
            from accounts.views_suggestions import PAGE_SIZE
            prior = apps.get_model('accounts.ImprovementSuggestion').objects.filter(pk__gt=obj.suggestion_id).count()
            return reverse('suggestions') + '?' + urlencode({'status': 'all', 'page': prior // PAGE_SIZE + 1}), False
        return reverse(route), bool(pk and obj is None)
    if event.table == 'purchase-monthly':
        return reverse('delivery_monthly_report'), False
    if event.table == 'supplier-delivery':
        source, pk = kwargs.get('source'), kwargs.get('pk')
        if source in ('purchase', 'inbound') and pk:
            model = apps.get_model('inventory.PurchaseOrder' if source == 'purchase' else 'inventory.InboundOrder')
            if model.objects.filter(pk=pk).exists():
                return reverse('purchase_detail' if source == 'purchase' else 'inbound_detail', args=[pk]), False
        return reverse('delivery_detail_report'), False
    return reverse('table_page', args=['audit']), False
