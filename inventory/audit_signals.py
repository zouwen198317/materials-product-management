from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from .audit_display import AUTH_ACTIONS, INTERNAL_MODELS, object_label
from .audit_middleware import current_audit_context
from .models import TableOperationAudit


_MAX_AUDIT_ROWS = 20_000


def _field_snapshot(instance, update_fields=None):
    return {
        field.attname: getattr(instance, field.attname)
        for field in instance._meta.concrete_fields
        if not (field.primary_key or field.auto_created or field.get_internal_type() == 'BinaryField'
                or getattr(field, 'auto_now', False) or getattr(field, 'auto_now_add', False))
        and (update_fields is None or field.name in update_fields or field.attname in update_fields)
    }


def _signal_context(sender):
    if sender is TableOperationAudit or sender._meta.label in INTERNAL_MODELS:
        return None, None
    request, actor = current_audit_context()
    if request is not None and request.resolver_match.url_name in AUTH_ACTIONS:
        return None, None
    if (sender._meta.label == 'accounts.InternalMessage' and request is not None
            and not request.resolver_match.url_name.startswith('internal_')):
        return None, None
    return request, actor


def _write_event(instance, action, request, actor):
    model_label = instance._meta.label
    details = {'source': 'model_signal', 'verbose_name': str(instance._meta.verbose_name)}
    if model_label == 'accounts.ImprovementSuggestion' and request.resolver_match.url_name == 'suggestion_resolve':
        details['resolution_action'] = ('标记改善建议已处理' if instance.handled_at else '重新打开改善建议')
    if model_label == 'inventory.PurchaseMovement':
        details['movement_kind'] = instance.get_kind_display()
    event = TableOperationAudit.objects.create(
        actor=actor, table=model_label[:48], action=action, count=1,
        object_type=model_label, object_id=str(instance.pk), object_label=object_label(instance),
        method=request.method, path=request.path[:500], details=details,
    )
    request._audit_signal_rows.append(event)


def trim_audit_history():
    cutoff = list(TableOperationAudit.objects.order_by('-pk')
                  .values_list('pk', flat=True)[_MAX_AUDIT_ROWS - 1:_MAX_AUDIT_ROWS])
    if cutoff:
        TableOperationAudit.objects.filter(pk__lt=cutoff[0]).delete()


@receiver(pre_save, dispatch_uid='factory_audit_model_before_save')
def capture_before_save(sender, instance, raw=False, update_fields=None, **kwargs):
    if raw or not instance.pk or _signal_context(sender)[0] is None:
        return
    old = sender._base_manager.using(kwargs.get('using')).filter(pk=instance.pk).first()
    instance._audit_before = _field_snapshot(old, update_fields) if old else None


@receiver(post_save, dispatch_uid='factory_audit_model_after_save')
def record_saved(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw:
        return
    request, actor = _signal_context(sender)
    if request is None:
        return
    if created or getattr(instance, '_audit_before', None) != _field_snapshot(instance, update_fields):
        _write_event(instance, '新增' if created else '修改', request, actor)


@receiver(pre_delete, dispatch_uid='factory_audit_model_before_delete')
def record_deleted(sender, instance, origin=None, **kwargs):
    request, actor = _signal_context(sender)
    # Cascading rows are a consequence of deleting the selected business record.
    root_model = getattr(origin, 'model', type(origin))
    if request is not None and (origin is None or root_model is sender):
        _write_event(instance, '删除', request, actor)
