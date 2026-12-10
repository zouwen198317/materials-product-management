"""Translate committed business operations into price-free internal notices."""
from uuid import uuid4

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from accounts.departments import DEPARTMENT_LABELS
from accounts.internal_messages import publish
from accounts.models import InternalDecision as Decision, InternalMessage, InternalMessageKind as Kind, Role, User
from .models import CustomerOrder, CustomerOrderStatus, PurchaseStatus


def customer_order_saved(order, actor, previous_status=None):
    if order.status == CustomerOrderStatus.QUOTATION:
        return
    if previous_status is None or (previous_status == CustomerOrderStatus.QUOTATION
                                   and order.status != CustomerOrderStatus.CANCELLED):
        publish(key=f'order-created:{order.pk}', title=f'新客户订单 · {order.order_no}',
                body=f'客户：{order.customer.name}\n订单阶段：{order.get_status_display()}',
                sender=actor, departments=DEPARTMENT_LABELS, source=('order', order.pk))
    elif order.status == CustomerOrderStatus.FORMAL and previous_status != order.status:
        publish(key=f'order-formal:{order.pk}', title=f'正式订单 {order.order_no}', body=f'客户：{order.customer.name}',
                sender=actor, departments=DEPARTMENT_LABELS, source=('order', order.pk))


def production_scheduled(schedule, order, actor):
    publish(key=f'schedule-created:{schedule.pk}', title=f'新生产排单 {schedule.order_no} · {order.order_no}',
            body=f'客户：{order.customer.name}\n产品：{schedule.product.name}\n要求完工：{schedule.due_date:%Y-%m-%d}',
            sender=actor, departments=('production', 'procurement', 'warehouse'), source=('schedule', schedule.pk))


def finished_stock(batch, order, actor):
    event = '成品入库已冲销' if batch.voided_at else '成品已入库'
    suffix = 'void' if batch.voided_at else 'received'
    publish(key=f'finished-{suffix}:{batch.pk}', title=f'{event} · {batch.batch_no}',
            body=(f'客户订单：{order.order_no}\n客户：{batch.customer.name}\n产品：{batch.product_name} {batch.model_no}\n'
                  f'本批数量：{batch.quantity:g} {batch.unit}\n要求交货：{batch.delivery_date:%Y-%m-%d}'),
            sender=actor, users=(order.operator_id,), departments=('business',), source=('batch', batch.pk))


def production_completed(schedule, actor):
    publish(key=f'schedule-completed:{schedule.pk}', title=f'生产已完工 · {schedule.order_no}',
            body=f'产品：{schedule.product.name}', sender=actor, departments=('engineering',),
            source=('schedule', schedule.pk))


def shipment_changed(delivery, actor, event, *, related_users=(), changed_fields=()):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return
    title = {
        'posted': '发货单已登记', 'updated': '发货单已更正', 'void': '发货单已作废', 'signed': '客户已签收',
        'signature_revoked': '签收记录已撤销',
        'receipt_added': '已登记客户回款', 'receipt_updated': '客户回款已更正',
        'receipt_removed': '客户回款记录已删除',
    }[event]
    order_owner = None
    if delivery.sales_order_no and delivery.customer_id:
        order_owner = CustomerOrder.objects.filter(order_no=delivery.sales_order_no, customer_id=delivery.customer_id
                                                  ).values_list('operator_id', flat=True).first()
    owners = set(related_users) | {delivery.operator_id, order_owner}
    users = User.objects.filter(is_active=True).filter(Q(pk__in=owners - {None}) | Q(role=Role.FINANCE) | Q(grant_finance=True))
    facts = [f'发货日期：{delivery.outbound_date:%Y-%m-%d}']
    if delivery.customer_id:
        facts.insert(0, f'客户：{delivery.customer.name}')
    if delivery.sales_order_no:
        facts.append(f'客户订单：{delivery.sales_order_no}')
    if changed_fields:
        facts.append('变更：' + '、'.join(changed_fields))
    key = f'delivery:{delivery.pk}:{event}'
    if event not in ('posted', 'void') and (event != 'signed' or InternalMessage.objects.filter(event_key=key).exists()):
        key += f':{uuid4()}'
    publish(key=key, title=f'{title} · {delivery.delivery_no or delivery.order_no}',
            body='\n'.join(facts), sender=actor, users=users.values_list('pk', flat=True),
            departments=('business', 'finance'), source=('delivery', delivery.pk))


def receipt_changed(receipt, actor, event, *, previous_order=None):
    from .models import OutboundKind, OutboundOrder
    for delivery in OutboundOrder.objects.filter(pk__in={receipt.order_id, previous_order}, outbound_type=OutboundKind.SALE):
        shipment_changed(delivery, actor, event, related_users=(receipt.operator_id,))


def purchase_decided(order, actor, note):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return
    if order.status == PurchaseStatus.PENDING:
        approvers = User.active_administrators()
        publish(key=f'purchase-submit:{order.pk}:{order.revision}', title=f'采购单待签核 · {order.order_no}',
                sender=actor, signer=order.approver, users=() if order.approver_id else approvers.values_list('pk', flat=True),
                departments=('general_office',),
                source=('purchase', order.pk), kind=Kind.WORKFLOW, decision=Decision.PENDING)
    elif order.status in (PurchaseStatus.APPROVED, PurchaseStatus.RETURNED, PurchaseStatus.CANCELLED):
        decision = {PurchaseStatus.APPROVED: Decision.APPROVED, PurchaseStatus.RETURNED: Decision.RETURNED,
                    PurchaseStatus.CANCELLED: Decision.CANCELLED}[order.status]
        pending = InternalMessage.objects.filter(source_kind='purchase', source_id=order.pk, kind=Kind.WORKFLOW,
                                                 decision=Decision.PENDING)
        recipients = set(pending.values_list('sender_id', flat=True)) | {order.operator_id}
        for notice in pending:
            finish_todo(notice, actor, decision)
        publish(key=f'purchase-result:{order.pk}:{order.revision}', title=f'采购单{order.get_status_display()} · {order.order_no}',
                body=note, sender=actor, users=recipients,
                departments=('procurement', 'finance') if decision == Decision.APPROVED else ('procurement',),
                source=('purchase', order.pk))


def purchase_received(move, actor):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return
    publish(key=f'purchase-received:{move.pk}', title=f'采购已入库 · {move.document_no}', sender=actor,
            body=f'采购单：{move.line.order.order_no}\n原料：{move.line.item.name}\n实收：{move.quantity:g} {move.line.unit or move.line.item.unit}',
            departments=('procurement', 'warehouse', 'finance'), source=('purchase_receipt', move.pk))


def finish_todo(notice, actor, decision):
    now = timezone.now()
    notice.decision, notice.decided_at = decision, now
    notice.save(update_fields=['decision', 'decided_at'])
    notice.deliveries.filter(recipient__isnull=True, handled=False).update(
        handled=True, handled_at=now, handled_by=actor, handled_name=actor.username)


def shipment_notice(move, actor, decision=None, *, replaces=None):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return
    state = move.State
    labels = {move.Kind.RECEIVE: '采购入库', move.Kind.INTERNAL: '采购领料出库'}
    label = labels.get(move.kind, '采购发货')
    department = 'procurement' if move.kind in labels else 'business'
    if move.state == state.PENDING:
        original = InternalMessage.objects.filter(event_key=f'purchase-shipment:{replaces.pk}').first() if replaces else None
        publish(key=f'purchase-shipment:{move.pk}',
                title=f'{label}{"待签核" if move.approver_id else "待业务确认"} · {move.line.order.order_no}',
                sender=actor, signer=move.approver, departments=(department,), source=('shipment', move.pk), kind=Kind.WORKFLOW,
                decision=Decision.PENDING, reference=original)
    else:
        notice = InternalMessage.objects.filter(event_key=f'purchase-shipment:{move.pk}', decision=Decision.PENDING).first()
        if notice:
            decision = decision or (Decision.APPROVED if move.state == state.POSTED else Decision.CANCELLED)
            finish_todo(notice, actor, decision)
            publish(key=f'purchase-shipment-result:{move.pk}', title=f'{label}{Decision(decision).label} · {move.line.order.order_no}',
                    sender=actor, users=(move.actor_id, move.approver_id) if decision == Decision.CANCELLED else (move.actor_id,),
                    body=move.approval_note or move.void_reason, departments=('procurement',),
                    source=('shipment', move.pk), kind=Kind.RESULT, reference=notice)
