"""Order-derived material demand and permission rules for department documents."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from django.db.models import OuterRef, Subquery

from accounts.departments import workspace_departments_for_user

from . import models as m
from .production_workflow import QTY_STEP, SCHEDULABLE, ZERO, order_stock
from .purchase_services import purchase_read, purchase_write


DOCUMENT_TITLES = {
    'procurement': '采购需求单',
    'engineering': '工程测试计划',
    'warehouse': '仓库备货清单',
    'shipping': '发货准备单',
    'finance': '订单应收对账单',
}


def may_view_document(user, code):
    if code == 'finance':
        return user.is_finance_role
    if code == 'procurement':
        return purchase_read(user) and code in workspace_departments_for_user(user)
    return code in DOCUMENT_TITLES and code in workspace_departments_for_user(user)


def document_states(code):
    if code in ('engineering', 'shipping', 'finance'):
        return (*SCHEDULABLE, m.CustomerOrderStatus.DELIVERED, m.CustomerOrderStatus.RECEIVED)
    return SCHEDULABLE


def may_create_purchase(user):
    return may_view_document(user, 'procurement') and purchase_write(user)


def purchase_requirements(order):
    """Sum shared raw materials once. Use committed production quantities where available."""
    stock = order_stock(order)
    plans = {row['product'].pk: row['shortage'] for row in stock if row['can_plan'] and row['shortage']}
    schedules = [row['schedule'] for row in stock if row['schedule'] and
                 row['schedule'].status != m.ScheduleStatus.STOCKED and not row['schedule'].material_issue_id]
    products = {row['product'].pk: row['product'] for row in stock}
    required = defaultdict(Decimal)
    uses = defaultdict(set)
    without_bom = set(plans)
    for line in m.BomLine.objects.filter(product_id__in=plans):
        required[line.component_id] += (line.quantity * plans[line.product_id]).quantize(QTY_STEP, rounding=ROUND_HALF_UP)
        uses[line.component_id].add(line.product_id)
        without_bom.discard(line.product_id)
    for line in m.ProductionMaterial.objects.filter(schedule__in=schedules).select_related('schedule'):
        required[line.item_id] += line.quantity
        uses[line.item_id].add(line.schedule.product_id)
    incoming = defaultdict(Decimal)
    drafts = defaultdict(Decimal)
    purchases = list(order.material_purchases.exclude(status=m.PurchaseStatus.CANCELLED).select_related('supplier')
                     .prefetch_related('lines__movements'))
    for purchase in purchases:
        for line in purchase.lines.all():
            if purchase.status == m.PurchaseStatus.APPROVED:
                received = sum((move.quantity for move in line.movements.all()
                                if move.kind == m.PurchaseMovement.Kind.RECEIVE and move.state == m.PurchaseMovement.State.POSTED), ZERO)
                # A direct shipment is not incoming raw material for this order.
                direct = sum((move.quantity for move in line.movements.all()
                              if move.kind == m.PurchaseMovement.Kind.DIRECT and move.state != m.PurchaseMovement.State.VOID), ZERO)
                incoming[line.item_id] += max(ZERO, line.quantity - received - direct)
            elif purchase.status in (m.PurchaseStatus.DRAFT, m.PurchaseStatus.PENDING):
                drafts[line.item_id] += line.quantity
    rows = []
    balances = m.StockLedger.objects.filter(item_id=OuterRef('pk')).order_by('-pk').values('balance_after')[:1]
    items = m.Item.objects.filter(pk__in=required).select_related('supplier').annotate(balance=Subquery(balances))
    for item in items.order_by('code'):
        on_hand = max(ZERO, item.balance or ZERO)
        need = required[item.pk]
        missing = max(ZERO, need - on_hand - incoming[item.pk] - drafts[item.pk])
        if need > ZERO:
            rows.append({'item': item, 'required': need, 'available': on_hand, 'incoming': incoming[item.pk],
                         'draft': drafts[item.pk], 'shortage': missing,
                         'products': [products[pk] for pk in sorted(uses[item.pk])],
                         'can_buy': item.is_active and item.kind == m.ItemKind.PURCHASED,
                         'supplier_id': item.supplier_id if item.supplier and item.supplier.is_active else 0})
    return rows, purchases, [products[pk] for pk in sorted(without_bom)]
