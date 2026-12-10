from collections import defaultdict
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid4, uuid5

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.departments import departments_for_user, workspace_departments_for_user
from accounts.internal_messages import publish
from accounts.models import InternalDecision, InternalMessage, InternalMessageKind, Role, User
from . import models as m
from . import production_workflow as production
from .internal_notices import finish_todo, shipment_changed
from .table_registry import CATALOG, can_write
from .table_services import audit, validate_delivery_order


Status = m.OutboundApproval.Status
HEADINGS = {
    'deliveries': ('customer', 'sales_order_no', 'delivery_no', 'outbound_date', 'contact_person', 'contact_phone',
                   'delivery_address', 'discount', 'operator_name'),
    'issues': ('project', 'device', 'customer', 'receiver', 'outbound_date', 'operator_name', 'usage_note'),
}
LINE_FIELDS = ('item_id', 'quantity', 'unit_price', 'remark')


def eligible(user, kind):
    if not user or not user.is_active:
        return False
    return user.is_admin_role or (can_write(user, CATALOG[kind]) and (
        user.can_view_sales_amount() if kind == 'deliveries' else
        bool({'engineering', 'production'}.intersection(workspace_departments_for_user(user)))))


def approvers(actor, kind):
    grants = (Q(role=Role.SALES) | Q(grant_sales=True) if kind == 'deliveries' else
              Q(role__in=(Role.ENGINEER, Role.PROJECT_MANAGER)) | Q(grant_engineering=True) | Q(grant_production=True))
    candidates = (User.active_administrators() | User.objects.filter(grants, is_active=True)).exclude(pk=actor.pk)
    return User.objects.filter(pk__in=[user.pk for user in candidates if eligible(user, kind)])


class ApprovalChoice(forms.Form):
    approval_key = forms.UUIDField(required=False, widget=forms.HiddenInput)
    approver = forms.ModelChoiceField(label='待签核人', queryset=User.objects.none(), required=False,
                                     empty_label='不指定（按原流程办理）')

    def __init__(self, *args, actor, kind, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['approval_key'] = uuid4()
        self.fields['approver'].queryset = approvers(actor, kind)

    def clean(self):
        data = super().clean()
        if data.get('approver') and not data.get('approval_key'):
            self.add_error('approval_key', '提交凭据无效，请重新打开表单。')
        return data


def visible(user):
    rows = m.OutboundApproval.objects.all()
    return rows if user.is_admin_role else rows.filter(Q(requester=user) | Q(approver=user))


def may_retry(user, record):
    return (record.requester_id == user.pk and record.status in (Status.RETURNED, Status.CANCELLED)
            and can_write(user, CATALOG[record.kind]))


def retry_key(record):
    return uuid5(NAMESPACE_URL, f'factory:outbound-retry:{record.key}')


def replacement(record):
    return m.OutboundApproval.objects.filter(key=retry_key(record), payload__replaces_id=record.pk).first()


def validate_header(order, lines, kind):
    if not lines:
        raise ValidationError('请至少保留一条物料明细')
    if kind == 'deliveries':
        if any(line.unit_price is None for line in lines):
            raise ValidationError('每条送货明细都需要单价')
        if order.discount > sum(line.quantity * line.unit_price for line in lines):
            raise ValidationError({'discount': '折扣不能超过明细金额'})


def snapshot(order, lines, kind):
    def values(obj, fields):
        gathered = {}
        for field in fields:
            name = obj._meta.get_field(field).attname
            value = getattr(obj, name)
            gathered[name] = value if value is None or isinstance(value, (str, int)) else str(value)
        return gathered
    display = []
    for name in HEADINGS[kind]:
        value = getattr(order, name)
        if value is not None and value != '':
            display.append((name, str(order._meta.get_field(name).verbose_name), str(value)))
    header = values(order, HEADINGS[kind])
    if kind == 'deliveries':
        header['is_sample'] = order.is_sample
    return {'header': header, 'lines': [values(line, LINE_FIELDS) for line in lines],
            'display': display, 'items': [{'name': str(line.item), 'unit': line.item.unit} for line in lines]}


def department_for(kind, requester):
    if kind == 'deliveries':
        return 'business'
    if not requester.is_admin_role and 'procurement' in departments_for_user(requester):
        return 'procurement'
    return 'production' if 'production' in departments_for_user(requester) and not requester.is_admin_role else 'engineering'


@transaction.atomic
def submit(order, lines, kind, actor, approver, key, *, production_schedule=None, replaces=None):
    validate_header(order, lines, kind)
    if kind == 'issues':
        for item in production.lock_items({line.item_id for line in lines}).values():
            m.StockLedger.require_item_kind(item, m.ItemKind.PURCHASED)
    if actor.pk == approver.pk or not eligible(approver, kind):
        raise ValidationError('签核人不具备当前单据的审批权限。')
    payload = snapshot(order, lines, kind)
    if production_schedule:
        payload['production_schedule_id'] = production_schedule.pk
    if replaces:
        payload['replaces_id'] = replaces.pk
        key = retry_key(replaces)
    record, created = m.OutboundApproval.objects.get_or_create(key=key, requester=actor, defaults={
        'approver': approver, 'kind': kind, 'payload': payload,
    })
    if (record.kind != kind or any(record.payload.get(field) != payload.get(field)
                                   for field in ('production_schedule_id', 'replaces_id'))):
        raise ValidationError('提交凭据已用于其他单据，请重新打开表单。')
    if created:
        publish(key=f'outbound-submit:{record.pk}', title=f'{record.get_kind_display()}待签核 · SQ-{record.pk}',
                sender=actor, signer=approver, departments=(department_for(kind, actor),),
                source=('outbound_approval', record.pk), kind=InternalMessageKind.WORKFLOW,
                decision=InternalDecision.PENDING)
        audit(actor, '出库签核', '重提' if replaces else '提交', [record.pk], approver=approver.username, business=kind,
              replaces=replaces.pk if replaces else None)
    return record


def post_outbound(order, lines, kind, operator, stock_actor, *, classify=False):
    """Post an approved draft after rechecking the live order and inventory."""
    validate_header(order, lines, kind)
    parent = validate_delivery_order(order, lines, classify=classify) if kind == 'deliveries' else None
    desired = defaultdict(Decimal)
    for line in lines:
        desired[line.item_id] += line.quantity
    items = production.lock_items(desired)
    if any(pk not in items or not items[pk].is_active for pk in desired):
        raise ValidationError('单据包含已停用的物料，请更正后重新提交。')
    if kind == 'issues':
        for item in items.values():
            m.StockLedger.require_item_kind(item, m.ItemKind.PURCHASED)
    allocations = production.prepare_delivery(parent, None, order, {}, desired) if kind == 'deliveries' else []
    order.operator = operator
    order.order_no = m.DocSequence.next_no('CK')
    if order.customer_id and not order.customer.is_active:
        raise ValidationError('客户已停用，请退回重开。')
    if kind == 'deliveries' and order.customer_id:
        order.delivery_no = order.delivery_no or m.DocSequence.next_no('SH')
        customer = order.customer
        order.contact_person = order.contact_person or customer.contact_person
        order.contact_phone = order.contact_phone or customer.phone
        order.delivery_address = order.delivery_address or customer.delivery_address or customer.address
    order.save()
    for line in lines:
        line.order = order
        line.save()
    production.apply_allocations(order, allocations)
    m.StockLedger.apply_outbound(order, lines, operator=stock_actor)
    if kind == 'deliveries':
        shipment_changed(order, stock_actor, 'posted')
        if parent:
            production.refresh_order_stage(parent)
    audit(stock_actor, kind, 'create', [order.pk], stock_posted=True)
    return order


def restore_snapshot(record):
    order = m.OutboundOrder(outbound_type=m.OutboundKind.SALE if record.kind == 'deliveries' else m.OutboundKind.PROJECT,
                            operator=record.requester, **record.payload['header'])
    order.full_clean(exclude=['order_no'])
    lines = [m.OutboundLine(**row) for row in record.payload['lines']]
    for line in lines:
        line.full_clean(exclude=['order'])
    return order, lines


@transaction.atomic
def decide(record_id, actor, action, opinion):
    if action not in (Status.APPROVED, Status.RETURNED, Status.CANCELLED):
        raise ValidationError('无效的签核操作。')
    if len(opinion) > 2000 or (action != Status.APPROVED and not opinion.strip()):
        raise ValidationError('退回或撤回须填写原因，意见不得超过 2000 字。')
    record = m.OutboundApproval.objects.select_for_update().get(pk=record_id)
    if action == Status.CANCELLED:
        allowed = actor.pk == record.requester_id
    else:
        allowed = actor.pk == record.approver_id and eligible(actor, record.kind)
    if not allowed:
        raise PermissionDenied('只有指定签核人可签核，只有发起人可撤回。')
    if record.status != Status.PENDING:
        return record
    if action == Status.APPROVED:
        if not record.requester.is_active or not can_write(record.requester, CATALOG[record.kind]):
            raise ValidationError('发起人已停用或失去单据权限，请退回重开。')
        order, lines = restore_snapshot(record)
        schedule = None
        schedule_id = record.payload.get('production_schedule_id')
        if schedule_id:
            parent, schedule = production.lock_schedule(schedule_id)
            expected = dict(schedule.materials.values_list('item_id', 'quantity'))
            actual = {line.item_id: line.quantity for line in lines}
            if (not production.material_issue_allowed(parent, schedule) or not expected or expected != actual or
                    len(lines) != len(expected) or order.customer_id != parent.customer_id or
                    schedule.materials.exclude(item__kind=m.ItemKind.PURCHASED).exists()):
                raise ValidationError('排单、客户或原料已变化，不能过账，请退回后重新核对。')
        result = post_outbound(order, lines, record.kind, record.requester, actor,
                               classify='is_sample' not in record.payload['header'])
        if schedule:
            schedule.material_issue = result
            schedule.save(update_fields=['material_issue'])
        record.result, record.result_no = result, result.delivery_no or result.order_no
    record.status, record.opinion, record.decided_at = action, opinion, timezone.now()
    record.save(update_fields=['status', 'opinion', 'decided_at', 'result', 'result_no'])
    todo = InternalMessage.objects.filter(event_key=f'outbound-submit:{record.pk}', decision=InternalDecision.PENDING).first()
    if todo:
        finish_todo(todo, actor, action)
    publish(key=f'outbound-result:{record.pk}', title=f'{record.get_kind_display()}{record.get_status_display()} · SQ-{record.pk}',
            body=opinion, sender=actor, users=(record.approver_id if action == Status.CANCELLED else record.requester_id,),
            source=('outbound_approval', record.pk), kind=InternalMessageKind.RESULT, reference=todo)
    audit(actor, '出库签核', record.get_status_display(), [record.pk], opinion=opinion, result=record.result_no)
    return record
