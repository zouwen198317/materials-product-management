"""Resolve message follow-ups against live documents, not notification text."""
from urllib.parse import urlencode

from django.db.models import Sum
from django.urls import reverse

from accounts.departments import can_manage_schedules, workspace_departments_for_user
from accounts.models import InternalDecision, InternalMessageKind

from . import models as m, outbound_approval as approvals, production_workflow as production
from .order_department_work import DOCUMENT_TITLES, document_states, may_view_document
from .purchase_services import may_retry_move, orders_with_activity, purchase_read, purchase_write, summarize
from .table_registry import CATALOG, can_write


def action(label, route, *args, **query):
    url = reverse(route, args=args)
    return (url + ('?' + urlencode(query) if query else ''), label)


def schedule_issue_actions(user, schedule):
    if schedule.material_issue_id:
        return [action('查看已过账领料单', 'issue_detail', schedule.material_issue_id)]
    pending = production.pending_material_approval(schedule)
    visible = pending.filter(pk__in=approvals.visible(user)).first()
    if visible:
        return [action('查看待签核领料单', 'outbound_approval_detail', visible.pk)]
    if (user.can_outbound() and production.material_issue_allowed(schedule.customer_order, schedule)
            and schedule.materials.exists() and not pending.exists()):
        return [action('按排单创建领料单', 'production_schedule_issue', schedule.pk)]
    return []


def order_actions(user, order, department='', *, sections=None):
    from .views_customer_orders import FORMAL_SOURCES

    codes = workspace_departments_for_user(user)
    if department:
        codes = [department] if department in codes else []
    if sections is not None:
        codes = [code for code in codes if code in sections]
    links = [action(DOCUMENT_TITLES[code], 'order_department_document', order.pk, code)
             for code in codes if may_view_document(user, code) and order.status in document_states(code)]
    if 'production' in codes and order.status in production.SCHEDULABLE and can_manage_schedules(user):
        links.append(action('转生产排单', 'production_schedule_create', order=order.pk))
    if (sections is None and department in ('', 'business') and user.is_sales and order.status in FORMAL_SOURCES):
        links.append(action('转正式订单', 'customer_order_formalize', order.pk))
    if (sections is None and department in ('', 'business', 'shipping', 'warehouse') and
            can_write(user, CATALOG['deliveries']) and any(row['shippable'] > 0 for row in production.order_stock(order))):
        links.append(action('按可发数量开送货单', 'delivery_create', customer_order=order.pk))
    return links


def purchase_actions(user, pk):
    if not purchase_read(user):
        return []
    order = orders_with_activity().filter(pk=pk).first()
    if not order:
        return []
    stats = summarize(order)
    if stats['editable'] and purchase_write(user):
        return [action('打开采购草稿', 'purchase_edit', pk)]
    if order.status != m.PurchaseStatus.APPROVED:
        return []
    links = []
    if purchase_write(user):
        if stats['can_receive']:
            links.append(action('按采购单确认入库', 'purchase_move', pk, 'receive'))
        if stats['can_receive'] or any(line.batches for line in order.lines.all()):
            links.append(action('按采购单出库 / 直发', 'purchase_move', pk, 'out'))
    if user.is_finance_role:
        if stats['paid'] < stats['ordered']:
            links.append(action('登记供应商付款', 'purchase_financial', pk, 'payment'))
        if order.invoice_required and stats['invoiced'] < stats['ordered']:
            links.append(action('登记进项发票', 'purchase_financial', pk, 'invoice'))
    return links


def delivery_actions(user, delivery):
    from .views_sales import can_register_delivery_receipt
    from .purchase_services import sales_confirm
    links = []
    if delivery and delivery.outbound_type == m.OutboundKind.SALE:
        record = getattr(delivery, 'purchase_movement', None) or delivery
        if sales_confirm(user) and not record.signed_at:
            url, label = action('登记客户签收', 'delivery_detail', delivery.pk)
            links.append((url + '#signature', label))
        if can_register_delivery_receipt(user, delivery) and delivery.unpaid_amount > 0:
            links.append(action('登记实际收款', 'receipt_create', delivery.pk))
    return links


def may_follow(message):
    if message.kind == InternalMessageKind.REQUEST and message.decision != InternalDecision.APPROVED:
        return False
    if message.kind == InternalMessageKind.RESULT and message.reference_id:
        origin = message.reference
        if origin.kind == InternalMessageKind.REQUEST and origin.decision != InternalDecision.APPROVED:
            return False
    return True


def followups(user, message, department=''):
    pk = message.source_id
    kind = message.source_kind
    if pk is None or not may_follow(message):
        return []
    if kind == 'purchase' and message.kind == InternalMessageKind.RESULT and message.reference_id:
        origin = message.reference
        if origin.source_kind == 'shipment':
            kind, pk = origin.source_kind, origin.source_id
    if kind == 'order':
        order = m.CustomerOrder.objects.filter(pk=pk).first()
        return order_actions(user, order, department) if order else []
    if kind == 'schedule':
        schedule = m.ProductionSchedule.objects.select_related('customer_order').filter(pk=pk).first()
        if not schedule or schedule.status == m.ScheduleStatus.CANCELLED:
            return []
        links = schedule_issue_actions(user, schedule)
        links += order_actions(user, schedule.customer_order, department, sections={'procurement', 'engineering'})
        if schedule.status == m.ScheduleStatus.COMPLETED and can_manage_schedules(user):
            if not production.pending_material_approval(schedule).exists():
                links.append(action('按排单确认成品入库', 'production_schedule_receive', pk))
        if schedule.status == m.ScheduleStatus.STOCKED:
            batch = m.FinishedBatch.objects.filter(schedule=schedule, voided_at__isnull=True).first()
            if batch:
                links.append(action('查看已入库成品批次', 'finished_batch_detail', batch.pk))
        return links
    if kind == 'batch':
        batch = m.FinishedBatch.objects.select_related('schedule__customer_order').filter(pk=pk,
                                                      voided_at__isnull=True, remaining__gt=0).first()
        if batch and can_write(user, CATALOG['deliveries']):
            order = batch.schedule.customer_order
            if any(row['product'].pk == batch.product_id and row['shippable'] > 0 for row in production.order_stock(order)):
                return [action('按订单和产品创建送货单', 'delivery_create', customer_order=order.pk,
                               batch_product=batch.product_id)]
    if kind == 'purchase':
        if message.decision in (InternalDecision.RETURNED, InternalDecision.CANCELLED):
            return []
        return purchase_actions(user, pk)
    if kind == 'purchase_receipt':
        move = m.PurchaseMovement.objects.select_related('line__order').filter(pk=pk, kind=m.PurchaseMovement.Kind.RECEIVE,
                                                       state=m.PurchaseMovement.State.POSTED).first()
        if not move or move.line.order.status != m.PurchaseStatus.APPROVED:
            return []
        links = []
        if purchase_write(user) and move.stock_left > 0:
            reserved = move.warehouse_issues.filter(state=m.PurchaseMovement.State.PENDING).aggregate(q=Sum('quantity'))['q'] or 0
            if move.stock_left > reserved:
                links.append(action('按此入库批次办理出库', 'purchase_move', move.line.order_id, 'out', batch=move.pk))
        if user.is_finance_role:
            for url, label in purchase_actions(user, move.line.order_id):
                if label == '登记供应商付款':
                    links.append((url, label))
                if label == '登记进项发票' and move.inbound_id:
                    invoiced = move.inbound.invoices.aggregate(amount=Sum('amount'))['amount'] or 0
                    if invoiced < move.inbound.total_amount:
                        links.append(action('登记此入库批次发票', 'purchase_financial', move.line.order_id, 'invoice',
                                            inbound=move.inbound_id))
        return links
    if kind == 'completion':
        plan = m.ProductCompletionPlan.objects.select_related('order').filter(pk=pk, cancelled=False).first()
        if plan and plan.order_id:
            return order_actions(user, plan.order, department, sections={'production', 'procurement', 'shipping', 'warehouse'})
    if kind == 'delivery':
        return delivery_actions(user, m.OutboundOrder.objects.filter(pk=pk).first())
    if kind in ('shipment', 'outbound_approval'):
        if kind == 'shipment':
            move = m.PurchaseMovement.objects.select_related('outbound', 'line__order').filter(pk=pk).first()
            if not move:
                return []
            if may_retry_move(user, move):
                return [action('带原单重提采购出库 / 直发', 'purchase_move_retry', move.pk)]
            if move.state != move.State.POSTED or not move.outbound_id:
                return []
            result = move.outbound
            if (result.outbound_type == m.OutboundKind.SALE and not purchase_read(user)
                    and not user.can_view_sales_amount()):
                return []
        else:
            record = approvals.visible(user).select_related('result').filter(pk=pk).first()
            if not record:
                return []
            if approvals.may_retry(user, record):
                return [action('带原单重提' if not approvals.replacement(record) else '查看重提记录',
                               'outbound_approval_retry', record.pk)]
            if record.status != approvals.Status.APPROVED or not record.result_id:
                return []
            result = record.result
        sale = result.outbound_type == m.OutboundKind.SALE
        return [action('查看已过账单据', 'delivery_detail' if sale else 'issue_detail', result.pk),
                *delivery_actions(user, result)]
    return []
