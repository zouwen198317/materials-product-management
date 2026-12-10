import logging

from asgiref.local import Local
from asgiref.sync import iscoroutinefunction, sync_to_async
from django.utils.decorators import sync_and_async_middleware


_state = Local()
logger = logging.getLogger(__name__)
_WRITE_METHODS = ('POST', 'PUT', 'PATCH', 'DELETE')


def _is_user_operation(request):
    if request is None or request.method not in _WRITE_METHODS:
        return False
    match = request.resolver_match
    # Automatic browser acknowledgements and log housekeeping are not business actions.
    return bool(match and match.url_name != 'internal_alert_claim' and not (
        match.url_name == 'table_action' and match.kwargs.get('key') == 'audit'))


def _username(user):
    return user.get_username() if user is not None and user.is_authenticated else None


def current_audit_context():
    request = getattr(_state, 'request', None)
    if not _is_user_operation(request):
        return None, None
    actor = _username(getattr(request, 'user', None)) or _state.actor_before
    if not actor and request.resolver_match.url_name == 'register':
        actor = getattr(request, '_audit_registered_username', None)
    return (request, actor) if actor else (None, None)


def _begin_request(request):
    if request.method in _WRITE_METHODS:
        request._audit_signal_rows = []
        request._audit_business_rows = []
    # Authentication can replace the request user (notably on logout).
    return _username(getattr(request, 'user', None)) if request.method in _WRITE_METHODS else None


def _record_operation(response):
    try:
        request, actor = current_audit_context()
        if request is None:
            return
        from django.db import transaction

        from .audit_display import AUTH_ACTIONS, summary
        from .audit_signals import trim_audit_history
        from .models import TableOperationAudit
        from .table_registry import CATALOG

        route = request.resolver_match.url_name
        candidates = [*request._audit_signal_rows, *request._audit_business_rows]
        if not candidates and route not in AUTH_ACTIONS and route != 'register':
            return
        with transaction.atomic():
            if route in AUTH_ACTIONS and 300 <= response.status_code < 400:
                if route != 'accounts_login' or _username(getattr(request, 'user', None)):
                    TableOperationAudit.objects.create(
                        actor=actor, table='accounts.User', action=AUTH_ACTIONS[route],
                        method=request.method, path=request.path[:500],
                        details={'summary': AUTH_ACTIONS[route]},
                    )
                    trim_audit_history()
                return
            if route == 'register' and not candidates:
                if getattr(request, '_audit_registered_username', None) and 300 <= response.status_code < 400:
                    TableOperationAudit.objects.create(
                        actor=actor, table='accounts.User', action='申请注册账号', method=request.method,
                        path=request.path[:500], details={'summary': '申请注册账号'},
                    )
                    trim_audit_history()
                return
            # A view can catch a rollback and still return a redirect or a form.
            saved = set(TableOperationAudit.objects.filter(pk__in=[e.pk for e in candidates])
                        .values_list('pk', flat=True))
            explicit = [e for e in request._audit_business_rows if e.pk in saved]
            observed = [e for e in request._audit_signal_rows if e.pk in saved]
            if explicit:
                event = explicit[-1]
                table = CATALOG.get(event.table)
                model_label = table.model._meta.label if table else {
                    '出库签核': 'inventory.OutboundApproval',
                    '工程标签': 'inventory.EngineeringLabel' if event.action in ('新增', '修改', '删除标签') else 'inventory.EngineeringLabelPrint',
                    'production_schedules': 'inventory.ProductionSchedule',
                    'finished_batches': 'inventory.FinishedBatch',
                }.get(event.table, '')
                if event.count == 1 and not event.object_label:
                    event.object_label = next((row.object_label for row in reversed(observed)
                        if row.object_id == event.object_id and row.table == model_label and row.object_label), '')
                for secondary in explicit[:-1]:
                    secondary.details['secondary'] = True
                    secondary.save(update_fields=['details'])
            elif observed:
                event = observed[0]
                if route == 'import_items':
                    event.action = '导入原料'
                    event.count = len({row.object_id for row in observed if row.table == 'inventory.Item'})
                    event.object_label = ''
                    event.details['summary'] = f'导入原料（{event.count} 条）'
                if event.action == '删除' and all(row.table == event.table and row.action == event.action for row in observed):
                    event.count = len({row.object_id for row in observed})
            else:
                return
            event.details['summary'] = summary(event)
            event.save(update_fields=['object_label', 'details', 'count'])
            # Keep explicit audit history for modules that use it (e.g. supplier returns).
            TableOperationAudit.objects.filter(pk__in=[row.pk for row in observed if row.pk != event.pk]).delete()
            trim_audit_history()
    except Exception:
        logger.exception('Could not finalize the Factory operation log')


@sync_and_async_middleware
def AuditRequestMiddleware(get_response):
    if iscoroutinefunction(get_response):
        async def middleware(request):
            _state.actor_before = await sync_to_async(_begin_request)(request)
            _state.request = request
            try:
                response = await get_response(request)
                await sync_to_async(_record_operation)(response)
                return response
            finally:
                del _state.request
                del _state.actor_before
        return middleware

    def middleware(request):
        _state.actor_before = _begin_request(request)
        _state.request = request
        try:
            response = get_response(request)
            _record_operation(response)
            return response
        finally:
            del _state.request
            del _state.actor_before
    return middleware
