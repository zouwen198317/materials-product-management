"""Shipping is derived from posted sales documents, not an item's master data."""
from django.db.models import Case, Exists, F, OuterRef, Q, Subquery, Sum, When

from .models import (
    CompletionStage, CustomerOrder, CustomerOrderLine, CustomerOrderStatus, OutboundKind,
    OutboundLine, ProductCompletionCheck, ProductCompletionPlan, PurchaseMovement,
)


FORMAL_ORDER_STATES = (
    CustomerOrderStatus.FORMAL, CustomerOrderStatus.IN_PRODUCTION, CustomerOrderStatus.TO_DELIVER,
    CustomerOrderStatus.DELIVERED, CustomerOrderStatus.RECEIVED,
)
SAMPLE_ORDER_STATES = (
    CustomerOrderStatus.TO_SAMPLE, CustomerOrderStatus.SAMPLING, CustomerOrderStatus.SAMPLE_READY,
    CustomerOrderStatus.SAMPLE_SENT, CustomerOrderStatus.SAMPLE_CONFIRMED,
)

SHIPMENT_FILTERS = (('pending', '待出货'), ('shipped', '已出货'), ('unplanned', '未安排正式出货'))


def sales_lines():
    return OutboundLine.objects.filter(order__outbound_type=OutboundKind.SALE, order__customer__isnull=False).filter(
        Q(order__purchase_movement__isnull=True) | Q(order__purchase_movement__state=PurchaseMovement.State.POSTED),
    )


def _total(lines, *group):
    return Subquery(lines.order_by().values(*group).annotate(total=Sum('quantity')).values('total')[:1])


def _sample_plan_for_line():
    return ProductCompletionPlan.objects.filter(delivery_id=OuterRef('order_id'),
        product_id=OuterRef('item_id'), customer_id=OuterRef('order__customer_id'),
        purpose=ProductCompletionPlan.Purpose.SAMPLE)


def sample_sales_lines():
    return sales_lines().filter(Q(order__is_sample=True) | Exists(_sample_plan_for_line()))


def formal_sales_lines():
    return sales_lines().filter(order__is_sample=False).filter(~Exists(_sample_plan_for_line()))


def completion_plans():
    checks = ProductCompletionCheck.objects.filter(
        plan=OuterRef('pk'), stage=CompletionStage.CUSTOMER_SIGNED, checked=True)
    delivered = sales_lines().filter(order_id=OuterRef('delivery_id'), item_id=OuterRef('product_id'),
                                     order__customer_id=OuterRef('customer_id'))
    other_batches = ProductCompletionPlan.objects.filter(order_id=OuterRef('order_id'),
        product_id=OuterRef('product_id'), purpose=ProductCompletionPlan.Purpose.FORMAL, cancelled=False).exclude(pk=OuterRef('pk'))
    order_deliveries = formal_sales_lines().filter(item_id=OuterRef('product_id'),
        order__sales_order_no=OuterRef('order__order_no'), order__customer_id=OuterRef('customer_id'))
    from django.db.models.functions import Coalesce
    return ProductCompletionPlan.objects.annotate(
        signed=Exists(checks), shipped_quantity=Case(
            When(Q(purpose=ProductCompletionPlan.Purpose.FORMAL, order__status__in=FORMAL_ORDER_STATES)
                 & ~Exists(other_batches), then=Coalesce(_total(order_deliveries, 'item_id'),
                                                        _total(delivered, 'order_id', 'item_id'))),
            default=_total(delivered, 'order_id', 'item_id'),
        ),
    )


def product_shipments(products):
    plans = completion_plans().filter(product_id=OuterRef('pk'), cancelled=False,
                                      purpose=ProductCompletionPlan.Purpose.FORMAL)
    due = plans.filter(signed=False).filter(Q(shipped_quantity__isnull=True) | Q(shipped_quantity__lt=F('quantity')))
    due = due.order_by('due_date', 'pk')

    # Compare each order/product pair, not the shipping status of the whole order.
    shipped_for_order = formal_sales_lines().filter(item_id=OuterRef('product_id'),
        order__sales_order_no=OuterRef('order__order_no'), order__customer_id=OuterRef('order__customer_id'))
    pending_orders = CustomerOrderLine.objects.filter(product_id=OuterRef('pk'), order__status__in=FORMAL_ORDER_STATES)
    pending_orders = pending_orders.order_by().values('order_id', 'product_id', 'order__order_no', 'order__customer_id').annotate(
        ordered=Sum('quantity'), shipped=_total(shipped_for_order, 'item_id'),
    ).filter(Q(shipped__isnull=True) | Q(ordered__gt=F('shipped')))

    nonformal_orders = CustomerOrder.objects.filter(order_no=OuterRef('order__sales_order_no'),
        customer_id=OuterRef('order__customer_id')).exclude(status__in=FORMAL_ORDER_STATES)
    formal_plans = ProductCompletionPlan.objects.filter(delivery_id=OuterRef('order_id'),
        product_id=OuterRef('item_id'), customer_id=OuterRef('order__customer_id'),
        purpose=ProductCompletionPlan.Purpose.FORMAL, cancelled=False)
    actual = formal_sales_lines().filter(item_id=OuterRef('pk')).filter(
        ~Exists(nonformal_orders) | Exists(formal_plans))

    return products.annotate(
        pending_plan=Exists(due), pending_order=Exists(pending_orders),
        any_delivery=Exists(actual), signed_plan=Exists(plans.filter(signed=True)),
        next_plan_id=Subquery(due.values('pk')[:1]), next_plan_date=Subquery(due.values('due_date')[:1]),
        next_plan_customer=Subquery(due.values('customer__name')[:1]),
    )


def apply_shipment_filter(products, status):
    if status == 'pending':
        return products.filter(Q(pending_plan=True) | Q(pending_order=True))
    if status == 'shipped':
        return products.filter(Q(any_delivery=True) | Q(signed_plan=True))
    if status == 'unplanned':
        return products.filter(pending_plan=False, pending_order=False, any_delivery=False, signed_plan=False)
    return products


def shipment_labels(product):
    result = []
    if product.pending_plan or product.pending_order:
        result.append(('待出货', 'adjust'))
    if product.any_delivery or product.signed_plan:
        result.append(('已出货', 'ok'))
    return result or [('未安排正式出货', '')]


def plan_shipment_label(plan):
    if plan.cancelled:
        return '已取消', ''
    sample = plan.purpose == ProductCompletionPlan.Purpose.SAMPLE
    if plan.signed or (plan.shipped_quantity is not None and plan.shipped_quantity >= plan.quantity):
        return ('已送样' if sample else '已出货'), 'ok'
    if plan.shipped_quantity:
        return ('部分已送样' if sample else '部分已出货'), 'adjust'
    return ('待送样' if sample else '待出货'), 'adjust'
