from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_safe

from . import models as m
from .order_department_work import DOCUMENT_TITLES, document_states, may_create_purchase, may_view_document, purchase_requirements
from .production_workflow import ZERO, order_stock
from .product_shipping import sales_lines
from .table_registry import CATALOG, can_write
from .views_product_completion import can_update_stage


@login_required
@require_safe
def order_department_document(request, pk, department):
    if department not in DOCUMENT_TITLES:
        raise Http404
    user = request.user
    if not may_view_document(user, department):
        raise PermissionDenied('无权查看该部门单据。')
    order = get_object_or_404(m.CustomerOrder.objects.select_related('customer', 'operator'),
                              pk=pk, status__in=document_states(department))
    context = {'title': DOCUMENT_TITLES[department], 'department': department, 'order': order}
    if department == 'procurement':
        rows, purchases, missing_bom = purchase_requirements(order)
        suppliers = {row['supplier_id']: row['item'].supplier if row['supplier_id'] else None
                     for row in rows if row['shortage'] and row['can_buy']}
        context.update(material_rows=rows, purchases=purchases, missing_bom=missing_bom,
                       suppliers=sorted(suppliers.items()), can_create_purchase=may_create_purchase(user))
    elif department == 'engineering':
        products = m.Item.objects.filter(customer_order_lines__order=order).distinct().order_by('code')
        plans = {}
        for plan in order.completion_plans.filter(cancelled=False, purpose=m.ProductCompletionPlan.Purpose.FORMAL):
            plans.setdefault(plan.product_id, plan)
        context.update(engineering_rows=[(product, plans.get(product.pk)) for product in products],
                       can_create_plan=can_update_stage(user, m.CompletionStage.TESTED))
    elif department in ('warehouse', 'shipping'):
        context.update(stock_rows=order_stock(order), can_ship_order=can_write(user, CATALOG['deliveries']))
        if department == 'warehouse':
            context['batches'] = m.FinishedBatch.objects.filter(schedule__customer_order=order,
                customer=order.customer, voided_at__isnull=True, remaining__gt=0).order_by('received_at', 'pk')
    if department in ('shipping', 'finance'):
        delivery_ids = sales_lines().filter(order__sales_order_no=order.order_no, order__customer=order.customer).values('order_id')
        deliveries = list(m.OutboundOrder.objects.filter(pk__in=delivery_ids).select_related('customer').prefetch_related('lines'))
        context['deliveries'] = deliveries
        if department == 'finance':
            context.update(total=sum((row.total_amount for row in deliveries), ZERO),
                           received=sum((row.received_amount for row in deliveries), ZERO),
                           unpaid=sum((row.unpaid_amount for row in deliveries), ZERO))
    return render(request, 'inventory/production/order_department_document.html', context)
