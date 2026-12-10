"""Business wording shared by the operation log, search, and exports."""
from functools import lru_cache

from django.apps import apps
from django.urls import Resolver404, resolve


INTERNAL_MODELS = {
    'accounts.InternalAlertPopup', 'accounts.InternalDepartmentRead',
    'accounts.InternalDelivery', 'accounts.InternalAttachment', 'accounts.SuggestionAttachment',
    'admin.LogEntry', 'contenttypes.ContentType', 'migrations.Migration', 'sessions.Session',
    'inventory.DocSequence', 'inventory.StockLedger', 'inventory.ItemPriceHistory',
    'inventory.InboundLine', 'inventory.OutboundLine', 'inventory.CustomerOrderLine',
    'inventory.PurchaseLine', 'inventory.PurchaseDecision', 'inventory.ProductionMaterial',
    'inventory.FinishedAllocation', 'inventory.SupplierReturnShipment',
}
AUTH_ACTIONS = {'accounts_login': '登录系统', 'accounts_logout': '退出系统'}
ACTION_LABELS = {
    'create': '新增', 'edit': '修改', 'delete': '删除', 'zero': '清零', 'void': '作废',
    'submit': '提交', 'approve': '通过', 'reject': '驳回', 'cancel': '撤回', 'return': '退回',
    'issue': '出库', 'receive': '入库', 'status': '修改状态',
    'request_purchase': '提交采购需求', 'create_from_issue': '新增采购单',
    'attachment_upload': '上传附件', 'price_policy': '修改价格设置',
    'start': '开工', 'complete': '完成', 'pause': '暂停', 'resume': '恢复',
}
TABLE_LABELS = {
    'items': '原料', 'products': '产品', 'customers': '客户', 'suppliers': '供应商', 'categories': '原料分类', 'product-categories': '产品分类',
    'inbound': '原料入库单', 'issues': '领料单', 'deliveries': '发货单',
    'production_schedules': '生产排单', 'finished_batches': '成品批次',
    'finished_sample': '成品样品申请', 'purchases': '采购单', 'purchase-monthly': '采购月度对账单',
    'supplier-delivery': '供应商送货资料', 'settings': '价格设置',
    'inventory.InboundOrder': '原料入库单', 'inventory.PlanningLine': '计划明细',
    'accounts.ImprovementSuggestionReply': '改善建议', 'accounts.SystemResetAudit': '业务数据',
}
ROUTE_ACTIONS = {
    **AUTH_ACTIONS,
    'register': '申请注册账号', 'profile': '修改个人资料', 'change_password': '修改登录密码',
    'user_reset_password': '重置用户密码', 'registration_review': '审核注册申请', 'zero_business_column': '清零业务字段',
    'system_reset': '清空业务数据', 'finance_reset': '清空财务数据',
    'suggestions': '提交改善建议', 'suggestion_reply': '回复改善建议', 'suggestion_delete': '删除改善建议',
    'customer_order_send_production': '新增生产排单',
    'production_schedule_issue': '提交领料', 'production_schedule_receive': '成品入库',
    'purchase_move_void': '撤销采购履约',
    'purchase_ship_confirm': '处理采购发货签核', 'inbound_due_update': '修改入库交期',
}


def short_label(value):
    text = ' '.join(str(value or '').split())
    return text if len(text) <= 48 else f'{text[:47]}…'


def object_label(instance):
    # Use identifiers and names, never a general string representation of a row.
    for name in ('delivery_no', 'order_no', 'number', 'document_no', 'reference', 'batch_no',
                 'voucher_no', 'invoice_no', 'part_number', 'username', 'code', 'name'):
        value = getattr(instance, name, None)
        if value and isinstance(value, (str, int)):
            if name == 'code' and getattr(instance, 'name', ''):
                return short_label(f'{value} {instance.name}')
            return short_label(value)
    if instance._meta.label == 'inventory.OutboundApproval':
        return f'SQ-{instance.pk}'
    if instance._meta.label in {'accounts.ImprovementSuggestion', 'accounts.ImprovementSuggestionReply'}:
        return f'留言 #{getattr(instance, "suggestion_id", None) or instance.pk}'
    return ''


@lru_cache(maxsize=1024)
def audit_route(path):
    if not path:
        return '', ''
    try:
        match = resolve(path)
    except Resolver404:
        return '', ''
    return match.url_name, match.kwargs.get('action', '')


def business_name(table):
    if table in TABLE_LABELS:
        return TABLE_LABELS[table]
    from .table_registry import CATALOG
    if table in CATALOG:
        return CATALOG[table].title
    if '.' in table:
        try:
            name = str(apps.get_model(table)._meta.verbose_name)
        except (LookupError, ValueError):
            return ''
        if any('\u4e00' <= char <= '\u9fff' for char in name):
            return name
    return table if any('\u4e00' <= char <= '\u9fff' for char in table) else ''


def summary(event):
    details = event.details or {}
    # Rebuild historical summaries too, so cached field dumps never reach the list.
    route, route_action = audit_route(event.path)
    table = event.table
    action = event.action
    subject = business_name(table)
    if table == 'inventory.Item':
        subject = '产品' if route.startswith('product_') else '原料'
    elif table == 'inventory.Category':
        subject = '原料分类'
    elif table == 'inventory.OutboundOrder':
        subject = '发货单' if route.startswith('delivery_') else '领料单' if route.startswith('issue_') else '出库单'

    model_event = bool(event.object_type and event.object_type == table)
    operation = ROUTE_ACTIONS.get(route) if model_event or table == 'http.request' else None
    if route in AUTH_ACTIONS:
        return AUTH_ACTIONS[route]
    if route == 'import_items':
        return f'导入原料（{event.count} 条）'
    if route == 'suggestion_resolve':
        operation = {'重新打开改善建议': '重开改善建议', '标记改善建议已处理': '处理改善建议'}.get(details.get('resolution_action')) or (
            '重开改善建议' if (event.submitted or {}).get('action') == ['reopen'] else '处理改善建议')
    elif table == '用户权限' and route in ('user_create', 'user_edit', 'registration_review'):
        operation = {'user_create': '新增用户', 'user_edit': '修改用户权限',
                     'registration_review': '审核注册申请'}[route]
    elif route == 'purchase_decide' and table == 'inventory.PurchaseOrder':
        operation = {'submit': '提交采购单签核', 'approve': '通过采购单签核',
                     'return': '退回采购单', 'cancel': '取消采购单'}.get(route_action)
    elif table in ('inbound', 'inventory.InboundOrder') and action in ('create', '新增'):
        operation = '新增原料入库单'
    elif table == 'finished_batches' and action == 'receive':
        operation = '成品入库'
    elif table == '出库签核' and action in ('提交', '重提'):
        business = {'deliveries': '发货', 'issues': '领料'}.get(details.get('business'), '出库')
        operation = f'{action}{business}签核'
    elif table == 'inventory.PurchaseMovement' and action == '新增':
        operation = '新增' + (details.get('movement_kind') or '采购履约')
    elif route == 'table_form' and table in ('inventory.Item', 'inventory.Category'):
        # Historical model rows lack the table key in their stored model name.
        subject = business_name(event.path.strip('/').split('/')[-2]) or subject

    if not operation:
        verb = ACTION_LABELS.get(action, action)
        if not subject and action in ('新增', '修改', '删除', 'create', 'edit', 'delete'):
            operation = f'{verb}记录'
        elif action == 'status':
            operation = f'更新{subject}状态'
        elif action == 'attachment_upload':
            operation = f'上传{subject}附件'
        elif action in ('request_purchase', 'create_from_issue', 'price_policy'):
            operation = verb
        elif action in ACTION_LABELS or action in ('新增', '修改', '删除', '提交申请', '受理申请', '撤回申请'):
            operation = f'{verb}{subject}'
        else:
            operation = f'{subject} · {verb}' if subject else verb

    operation = {'登记签收': '确认签收', '撤销签收': '撤销签收', '已签核并出库': '通过出库签核',
                 '已退回': '退回出库签核', '已撤回': '撤回出库签核'}.get(action, operation)
    target = '' if table == 'http.request' else (event.object_label or next((details.get(key) for key in (
        'order_no', 'number', 'request_no', 'reference', 'account', 'code', 'part_number', 'schedule', 'title'
    ) if details.get(key)), ''))
    if target == event.path or (isinstance(target, str) and ' object (' in target):
        target = ''
    if not isinstance(target, (str, int)) or any(token in str(target) for token in ('{', '}', '[', ']', '\n')):
        target = ''
    target = short_label(target)
    if event.count > 1:
        return f'{operation}（{event.count} 条）'
    return f'{operation} · {target}' if target else operation
