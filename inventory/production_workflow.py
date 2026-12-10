"""Order scheduling, production receipt, and finished stock reservation."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    AssemblyOrder, BomLine, CustomerOrder, CustomerOrderStatus as OrderStatus, DocSequence,
    FinishedAllocation, FinishedBatch, Item, ItemKind, LedgerType, OutboundKind,
    OutboundApproval, OutboundLine, OutboundOrder, ProductionMaterial, ProductionSchedule,
    ScheduleStatus as Status, StockLedger,
)
from .pricing import estimated_unit_cost
from .internal_notices import finished_stock, production_completed, production_scheduled
from .product_shipping import SAMPLE_ORDER_STATES, formal_sales_lines, sample_sales_lines
from .table_services import audit


SCHEDULABLE = (OrderStatus.FORMAL, OrderStatus.IN_PRODUCTION, OrderStatus.TO_DELIVER)
ISSUABLE = (Status.PENDING, Status.RUNNING, Status.COMPLETED)
ZERO = Decimal('0')
QTY_STEP = Decimal('0.001')


def business_date(value=None):
    value = value or timezone.now()
    return timezone.localdate(value) if timezone.is_aware(value) else value.date()


def active_schedules(order):
    return order.production_schedules.exclude(status=Status.CANCELLED)


def quantities(rows, field):
    totals = defaultdict(Decimal)
    for key, value in rows.values_list(field, 'quantity'):
        totals[key] += value
    return totals


def delivered_quantities(order, *, sample=False):
    lines = sample_sales_lines() if sample else formal_sales_lines()
    return quantities(lines.filter(order__sales_order_no=order.order_no, order__customer_id=order.customer_id), 'item_id')


def delivery_stage(order, rows):
    if not rows and order.lines.exists():
        unsigned = formal_sales_lines().filter(order__sales_order_no=order.order_no, order__customer_id=order.customer_id,
            order__signed_at__isnull=True, order__purchase_movement__signed_at__isnull=True).exists()
        return OrderStatus.DELIVERED if unsigned else OrderStatus.RECEIVED
    if any(row['schedule'] for row in rows):
        return OrderStatus.IN_PRODUCTION if any(row['shortage'] for row in rows) else OrderStatus.TO_DELIVER
    return OrderStatus.FORMAL


def remaining_products(order):
    ordered = quantities(order.lines, 'product_id')
    delivered = delivered_quantities(order)
    scheduled = set(active_schedules(order).values_list('product_id', flat=True))
    return {product: qty - delivered[product] for product, qty in ordered.items()
            if product not in scheduled and qty > delivered[product]}


def order_stock(order, *, check_stage=True):
    """Price-free fulfillment preview. An existing schedule protects its order-specific stock."""
    if check_stage and order.status not in SCHEDULABLE:
        return []
    ordered = quantities(order.lines, 'product_id')
    delivered = delivered_quantities(order)
    pending = {pk: qty - delivered[pk] for pk, qty in ordered.items() if qty > delivered[pk]}
    if not pending:
        return []
    schedules = {row.product_id: row for row in active_schedules(order)}
    balance = StockLedger.objects.filter(item_id=OuterRef('pk')).order_by('-pk').values('balance_after')[:1]
    reserved = FinishedBatch.objects.filter(product_id=OuterRef('pk'), voided_at__isnull=True).order_by()

    def reserved_quantity(batches):
        return batches.values('product_id').annotate(qty=Sum('remaining')).values('qty')

    zero = Value(ZERO, output_field=DecimalField(max_digits=16, decimal_places=3))
    products = Item.objects.filter(pk__in=pending).annotate(
        balance=Coalesce(Subquery(balance), zero),
        reserved=Coalesce(Subquery(reserved_quantity(reserved)), zero),
        own_stock=Coalesce(Subquery(reserved_quantity(reserved.filter(
            schedule__customer_order=order, customer_id=order.customer_id))), zero),
    ).order_by('code')
    rows = []
    for product in products:
        schedule = schedules.get(product.pk)
        stock = min(product.balance, product.own_stock) if schedule else product.balance - product.reserved
        stock = max(ZERO, stock) if product.kind == ItemKind.FINISHED and product.is_active else ZERO
        due = pending[product.pk]
        rows.append({'product': product, 'due': due, 'stock': stock, 'shippable': min(due, stock),
                     'shortage': max(ZERO, due - stock), 'schedule': schedule,
                     'can_plan': not schedule and product.kind == ItemKind.FINISHED and product.is_active})
    return rows


def lock_items(ids):
    return {item.pk: item for item in Item.objects.select_for_update().filter(pk__in=ids).order_by('pk')}


def refresh_order_stage(order, *, sample_removed=False):
    if order.status in SAMPLE_ORDER_STATES:
        linked_samples = sample_sales_lines().filter(order__sales_order_no=order.order_no, order__customer_id=order.customer_id)
        if order.status in (OrderStatus.TO_SAMPLE, OrderStatus.SAMPLING, OrderStatus.SAMPLE_READY) and linked_samples.exists():
            status = OrderStatus.SAMPLE_SENT
        elif sample_removed and order.status == OrderStatus.SAMPLE_SENT and not linked_samples.exists():
            status = OrderStatus.SAMPLE_READY
        else:
            return
    elif order.status in (*SCHEDULABLE, OrderStatus.DELIVERED, OrderStatus.RECEIVED):
        status = delivery_stage(order, order_stock(order, check_stage=False))
    else:
        return
    if order.status != status:
        order.status = status
        order.save(update_fields=['status', 'updated_at'])


@transaction.atomic
def schedule_order(order_id, user, data, product_id=None):
    order = CustomerOrder.objects.select_for_update().get(pk=order_id)
    if order.status not in SCHEDULABLE:
        raise ValidationError('仅已保存的正式订单可以排产。')
    remaining = remaining_products(order)
    if product_id is not None:
        remaining = {product_id: remaining[product_id]} if product_id in remaining else {}
    if not remaining:
        raise ValidationError('没有可排产的产品。该产品可能已排单或已全部交付。')
    products = lock_items(remaining)
    recipes = defaultdict(list)
    for row in BomLine.objects.filter(product_id__in=remaining).select_related('component'):
        recipes[row.product_id].append(row)
    created = []
    for product_id, qty in remaining.items():
        product = products[product_id]
        if product.kind != ItemKind.FINISHED or not product.is_active:
            raise ValidationError(f'「{product.name}」不是启用的产品档案。')
        if qty >= Decimal('1000000000'):
            raise ValidationError(f'「{product.name}」数量超过单批生产入库上限。')
        if not recipes[product_id] and not data.get('allow_no_materials'):
            raise ValidationError(f'「{product.name}」未维护原料明细。请先补充配方，或确认无自供原料。')
        schedule = ProductionSchedule.objects.create(order_no=DocSequence.next_no('PC'), customer_order=order,
            product=product, quantity=qty, created_by=user, **{key: data[key] for key in (
                'due_date', 'delivery_date', 'sales_owner', 'production_owner', 'outsourced', 'contractor', 'note')})
        for row in recipes[product_id]:
            item = row.component
            qty_required = (row.quantity * qty).quantize(QTY_STEP, rounding=ROUND_HALF_UP)
            if item.kind != ItemKind.PURCHASED or not item.is_active or not ZERO < qty_required < Decimal('10000000000000'):
                raise ValidationError(f'「{item.name}」不是启用的原料，或用量超出库存精度范围。')
            ProductionMaterial.objects.create(schedule=schedule, item=item, code=item.code, name=item.name,
                model_no=item.model_no, unit=item.unit, per_unit=row.quantity, quantity=qty_required)
        created.append(schedule)
        production_scheduled(schedule, order, user)
    refresh_order_stage(order)
    audit(user, 'production_schedules', 'create', [row.pk for row in created], customer_order=order.order_no)
    return created


def lock_schedule(schedule_id):
    order_id = ProductionSchedule.objects.values_list('customer_order_id', flat=True).get(pk=schedule_id)
    order = CustomerOrder.objects.select_for_update().get(pk=order_id)
    schedule = ProductionSchedule.objects.select_for_update().get(pk=schedule_id)
    return order, schedule


@transaction.atomic
def transition(schedule_id, action, user, data):
    order, schedule = lock_schedule(schedule_id)
    previous = schedule.status
    now = timezone.now()
    if action == 'start' and previous == Status.PENDING:
        schedule.production_owner = schedule.production_owner or user.get_full_name() or user.username
        schedule.status, schedule.started_at = Status.RUNNING, now
    elif action == 'complete' and previous == Status.RUNNING:
        schedule.status, schedule.completed_at = Status.COMPLETED, now
    elif action == 'cancel' and previous in (Status.PENDING, Status.RUNNING, Status.COMPLETED):
        if pending_material_approval(schedule).exists():
            raise ValidationError('请先撤回或退回待签核领料单，再取消排单。')
        schedule.status = Status.CANCELLED
        # Cancel the plan, not the physical issue. Its ledger must be corrected separately.
        schedule.material_issue = None
    elif action == 'edit' and previous in (Status.PENDING, Status.RUNNING, Status.COMPLETED):
        for key in ('due_date', 'delivery_date', 'sales_owner', 'production_owner', 'outsourced', 'contractor', 'note'):
            setattr(schedule, key, data[key])
    else:
        raise ValidationError('该排单的状态已变化，不能执行此操作。')
    schedule.save()
    if action == 'complete':
        production_completed(schedule, user)
    if action != 'edit':
        refresh_order_stage(order)
    audit(user, 'production_schedules', action, [schedule.pk], before=previous, after=schedule.status)


def validate_existing_issue(order, schedule, rows, issue_no):
    issue = (OutboundOrder.objects.select_for_update().filter(order_no=issue_no, outbound_type=OutboundKind.PROJECT)
             .first())
    if (issue is None or issue.customer_id not in (None, order.customer_id) or issue.project_id or
            getattr(issue, 'production_schedule', None) or getattr(issue, 'purchase_movement', None)):
        raise ValidationError({'issue_no': '领料单不存在、已关联、属于其他客户，或不是独立生产领料。'})
    expected = {row.item_id: row.quantity for row in rows}
    actual = quantities(issue.lines, 'item_id')
    posted = dict(StockLedger.objects.filter(ref_type='outbound', ref_id=issue.pk).order_by().values('item_id')
                  .annotate(q=Sum('change_qty')).values_list('item_id', 'q'))
    if not expected or actual != expected or {pk: -qty for pk, qty in posted.items() if qty} != expected:
        raise ValidationError({'issue_no': f'领料单实际过账原料和数量必须与排单 {schedule.order_no} 完全一致。'})
    return issue


def pending_material_approval(schedule):
    return OutboundApproval.objects.filter(kind='issues', status=OutboundApproval.Status.PENDING,
                                           payload__production_schedule_id=schedule.pk)


def material_issue_allowed(order, schedule):
    return order.status in SCHEDULABLE and schedule.status in ISSUABLE and not schedule.material_issue_id


@transaction.atomic
def receive_finished(schedule_id, user, data):
    order, schedule = lock_schedule(schedule_id)
    if schedule.status != Status.COMPLETED:
        raise ValidationError('只有已完工待入库的排单可以入库，不能重复入库。')
    if pending_material_approval(schedule).exists():
        raise ValidationError('本排单已有待签核领料单，请先处理签核，再确认成品入库。')
    production_date = data['production_date']
    today = business_date()
    if production_date > today or production_date < business_date(schedule.created_at):
        raise ValidationError({'production_date': '生产日期必须在排单日和今天之间。'})
    rows = list(schedule.materials.all())
    if schedule.material_issue_id:
        issue = schedule.material_issue
        if data.get('issue_no') and data['issue_no'] != issue.order_no:
            raise ValidationError({'issue_no': '本排单已有已过账领料单，不能换用其他领料单。'})
    else:
        issue = validate_existing_issue(order, schedule, rows, data['issue_no']) if data['issue_no'] else None
    items = lock_items({schedule.product_id, *(row.item_id for row in rows)})
    product = items[schedule.product_id]
    if product.kind != ItemKind.FINISHED or any(items[row.item_id].kind != ItemKind.PURCHASED for row in rows):
        raise ValidationError('产品或原料档案归类已变更，不能过账。')
    issue_prices = defaultdict(list)
    if issue:
        for line in issue.lines.all():
            issue_prices[line.item_id].append(line)
    total = ZERO
    all_priced = bool(rows)
    for row in rows:
        lines = issue_prices[row.item_id]
        if lines and all(line.unit_price is not None for line in lines):
            price = (sum(line.unit_price * line.quantity for line in lines) / row.quantity).quantize(Decimal('0.01'))
            source, price_date = '关联领料单价格', issue.outbound_date
        else:
            price, source = estimated_unit_cost(items[row.item_id], today)
            price_date = today if price is not None else None
        row.estimated_price, row.price_source, row.price_date = price, source, price_date
        row.save(update_fields=['estimated_price', 'price_source', 'price_date'])
        all_priced &= price is not None
        total += (price or ZERO) * row.quantity
    unit_cost = (total / schedule.quantity).quantize(Decimal('0.01')) if all_priced else None
    if unit_cost is not None and unit_cost >= Decimal('10000000000'):
        raise ValidationError('预计单位成本超过生产单允许金额，请核对原料价格。')
    assembly = AssemblyOrder.objects.create(order_no=DocSequence.next_no('SC'), product=product,
        quantity=schedule.quantity, assemble_date=production_date, operator=user, unit_cost=unit_cost,
        operator_name=schedule.production_owner, note=f'生产排单 {schedule.order_no}')
    if issue is None:
        for row in rows:
            StockLedger._post(item=items[row.item_id], change_qty=-row.quantity, ledger_type=LedgerType.PRODUCTION_OUT,
                ref_type='assembly', ref_id=assembly.pk, ref_no=assembly.order_no, operator=user,
                note=f'排单 {schedule.order_no} 自动扣原料')
    StockLedger._post(item=product, change_qty=schedule.quantity, ledger_type=LedgerType.PRODUCTION_IN,
        ref_type='assembly', ref_id=assembly.pk, ref_no=assembly.order_no, operator=user, note='成品批次入库')
    batch = FinishedBatch.objects.create(batch_no=DocSequence.next_no('CP'), schedule=schedule, assembly=assembly,
        product=product, customer_id=order.customer_id, product_name=product.name, product_code=product.code,
        model_no=product.model_no, spec=product.spec, unit=product.unit, quantity=schedule.quantity,
        remaining=schedule.quantity, production_date=production_date, delivery_date=schedule.delivery_date,
        sales_owner=schedule.sales_owner, received_by=user)
    schedule.status, schedule.material_issue = Status.STOCKED, issue
    schedule.save(update_fields=['status', 'material_issue'])
    refresh_order_stage(order)
    finished_stock(batch, order, user)
    audit(user, 'finished_batches', 'receive', [batch.pk], schedule=schedule.order_no, assembly=assembly.order_no,
          material_issue=issue.order_no if issue else '', quantity=str(batch.quantity))
    return batch


@transaction.atomic
def void_finished(batch_id, user, reason):
    schedule_id = FinishedBatch.objects.values_list('schedule_id', flat=True).get(pk=batch_id)
    order, schedule = lock_schedule(schedule_id)
    rows = list(schedule.materials.all())
    items = lock_items({schedule.product_id, *(row.item_id for row in rows)})
    batch = FinishedBatch.objects.select_for_update().get(pk=batch_id)
    if batch.voided_at or batch.remaining != batch.quantity or batch.allocations.exists() or not batch.assembly_id:
        raise ValidationError('该批次已冲销、已出货或缺少原生产记录，不能冲销。')
    assembly = batch.assembly
    batch.voided_at, batch.void_reason, batch.remaining, batch.assembly = timezone.now(), reason, ZERO, None
    batch.save(update_fields=['voided_at', 'void_reason', 'remaining', 'assembly'])
    StockLedger._post(item=items[batch.product_id], change_qty=-batch.quantity, ledger_type=LedgerType.ADJUST,
        ref_type='assembly_void', ref_id=assembly.pk, ref_no=assembly.order_no, operator=user,
        note=f'{batch.batch_no} 成品冲销')
    if not schedule.material_issue_id:
        for row in rows:
            StockLedger._post(item=items[row.item_id], change_qty=row.quantity, ledger_type=LedgerType.ADJUST,
                ref_type='assembly_void', ref_id=assembly.pk, ref_no=assembly.order_no, operator=user,
                note=f'{batch.batch_no} 恢复自动扣料')
    assembly.delete()
    schedule.status = Status.CANCELLED
    # An existing independent issue is unchanged and can be re-linked when the order is re-planned.
    schedule.material_issue = None
    schedule.save(update_fields=['status', 'material_issue'])
    refresh_order_stage(order)
    finished_stock(batch, order, user)
    audit(user, 'finished_batches', 'void', [batch.pk], reason=reason, schedule=schedule.order_no)


def prepare_delivery(parent, old, result, before, desired):
    """Called with order and item locks; return batch allocations for a new delivery."""
    if result.is_sample:
        return []
    scheduled = set(active_schedules(parent).values_list('product_id', flat=True)) if parent else set()
    tracked = scheduled.intersection(desired)
    if old:
        if old.finished_allocations.exists():
            if (before != desired or old.customer_id != result.customer_id or old.sales_order_no != result.sales_order_no):
                raise ValidationError('这张送货单已关联成品批次。更改数量、客户或订单请先作废后重开。')
        elif any(before.get(pk) != desired[pk] or old.sales_order_no != result.sales_order_no or
                 old.customer_id != result.customer_id for pk in tracked):
            raise ValidationError('不能把历史送货改为成品批次出库，请新建送货单。')
        return []
    allocations = []
    for pid in sorted(tracked):
        todo = desired[pid]
        for batch in FinishedBatch.objects.select_for_update().filter(product_id=pid, customer_id=parent.customer_id,
                schedule__customer_order=parent, voided_at__isnull=True, remaining__gt=0).order_by('received_at', 'pk'):
            qty = min(todo, batch.remaining)
            allocations.append((batch, qty))
            todo -= qty
            if not todo:
                break
        if todo:
            raise ValidationError(f'本订单「{Item.objects.get(pk=pid).name}」成品批次不足，还缺 {todo}。请先完成成品入库。')
    return allocations


def apply_allocations(delivery, allocations):
    for batch, qty in allocations:
        batch.remaining -= qty
        batch.save(update_fields=['remaining'])
        FinishedAllocation.objects.create(batch=batch, outbound=delivery, quantity=qty)


def restore_allocations(delivery):
    for allocation in delivery.finished_allocations.select_related('batch').order_by('batch_id'):
        batch = allocation.batch
        batch.remaining += allocation.quantity
        batch.save(update_fields=['remaining'])
