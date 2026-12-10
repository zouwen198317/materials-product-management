"""Transactional helpers shared by table actions and document editors."""
from collections import defaultdict
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from accounts.models import PermissionGrant
from .models import (AssemblyOrder, CustomerOrder, CustomerOrderStatus, InboundLine, InboundOrder,
    Item, LedgerType, OutboundKind, OutboundOrder, PlanningLine, Receipt, SupplierReturnRecord,
    StockLedger, SupplierInvoice, SupplierPayment, TableOperationAudit)
from projects.models import Project, ProjectInvoice, ProjectReceipt


def audit(user, table, action, ids, **details):
    """Record a business action only during its user request, not a maintenance call."""
    from .audit_middleware import current_audit_context
    request, actor = current_audit_context()
    if request is None:
        return
    # The request actor is authoritative even if a business helper receives a document owner.
    event = TableOperationAudit.objects.create(
        actor=actor, table=table, action=action, count=len(ids),
        object_id=','.join(map(str, ids))[:80],
        method=request.method,
        path=request.path[:500],
        details={'ids': ids, **details},
    )
    request._audit_business_rows.append(event)
    return event


def sync_balances(obj, old_parent=None):
    """Derived balances must never become free editable table fields."""
    if isinstance(obj, (Receipt, SupplierPayment)):
        parents = {obj.order_id, old_parent} - {None}
        for pk in sorted(parents):
            if isinstance(obj, Receipt):
                parent = OutboundOrder.objects.select_for_update().get(pk=pk)
                parent.received_amount = parent.receipts.aggregate(s=Sum('amount'))['s'] or 0
                parent.save(update_fields=['received_amount'])
            else:
                parent = InboundOrder.objects.select_for_update().get(pk=pk)
                parent.paid_amount = parent.payments.aggregate(s=Sum('amount'))['s'] or 0
                parent.save(update_fields=['paid_amount'])
    if isinstance(obj, (ProjectReceipt, ProjectInvoice)):
        for pk in sorted({obj.project_id, old_parent} - {None}):
            parent = Project.objects.select_for_update().get(pk=pk)
            field, related = ('paid_amount','receipts') if isinstance(obj, ProjectReceipt) else ('invoiced_amount','invoices')
            setattr(parent, field, getattr(parent, related).aggregate(s=Sum('amount'))['s'] or 0)
            parent.save(update_fields=[field])


def lock_financial_parent(obj, old_parent=None):
    if isinstance(obj, (Receipt, SupplierPayment)):
        model = OutboundOrder if isinstance(obj, Receipt) else InboundOrder
        ids = sorted({obj.order_id, old_parent} - {None})
        list(model.objects.select_for_update().filter(pk__in=ids).order_by('pk'))
    elif isinstance(obj, (ProjectReceipt, ProjectInvoice)):
        list(Project.objects.select_for_update().filter(
            pk__in=sorted({obj.project_id, old_parent} - {None})).order_by('pk'))


def validate_financial(obj):
    if isinstance(obj, Receipt):
        if obj.order.outbound_type != OutboundKind.SALE:
            raise ValidationError({'order':'只能登记销售送货单收款'})
        other = obj.order.receipts.exclude(pk=obj.pk).aggregate(s=Sum('amount'))['s'] or 0
        if other + obj.amount > obj.order.total_amount:
            raise ValidationError({'amount':f'收款超过剩余应收 {obj.order.total_amount-other}'})
    elif isinstance(obj, SupplierPayment):
        obj.clean()
    elif isinstance(obj, (ProjectReceipt, ProjectInvoice)):
        relation = 'receipts' if isinstance(obj, ProjectReceipt) else 'invoices'
        other = getattr(obj.project,relation).exclude(pk=obj.pk).aggregate(s=Sum('amount'))['s'] or 0
        if obj.project.contract_amount is not None and other + obj.amount > obj.project.contract_amount:
            raise ValidationError({'amount':'累计收款/开票不能超过该产品合同金额'})


def plan_parent_permission(user, obj, write=False):
    if obj.project_id:
        return not write or user.can_manage_projects() or user.is_engineer
    if obj.product_id:
        return (not write or user.can_manage_items() or user.is_engineer or user.is_project_manager
                or user.has_grant(PermissionGrant.SALES))
    if obj.customer_order_id:
        return not write or user.is_sales
    return False


def managed_purchase_record(obj):
    if isinstance(obj, (InboundOrder, OutboundOrder)):
        return getattr(obj, 'purchase_movement', None) is not None
    if isinstance(obj, SupplierPayment):
        return bool(obj.purchase_order_id or (obj.order_id and managed_purchase_record(obj.order)))
    if isinstance(obj, SupplierInvoice):
        return bool(obj.purchase_order_id or (obj.inbound_order_id and managed_purchase_record(obj.inbound_order)))
    if isinstance(obj, Receipt):
        return bool(obj.order_id and managed_purchase_record(obj.order))
    return False


def guard_purchase_record(obj):
    if managed_purchase_record(obj):
        raise ValidationError('此记录由采购流程生成，请在原采购单或关联送货单办理。')


def guard_production_record(obj):
    reason = production_record_guard(obj)
    if reason:
        raise ValidationError(reason)


def production_record_guard(obj):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return
    if isinstance(obj, AssemblyOrder) and getattr(obj, 'finished_batch', None):
        return '该生产入库由排单生成，请在成品仓库办理冲销。'
    if isinstance(obj, OutboundOrder) and getattr(obj, 'production_schedule', None):
        return '该领料单已关联生产排单，请先处理对应的成品批次。'


def guard_receipt_returns(order, *, active=None, supplier_id=None):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return
    records = SupplierReturnRecord.objects.filter(receipt_line__order_id=order.pk)
    if active is None:
        if records.exists():
            raise ValidationError('原入库单已有供应商退货记录，不能删除或冲销。')
        return
    summaries = list(records.values('receipt_line_id').annotate(quantity=Sum('quantity',
        filter=~Q(status=SupplierReturnRecord.Status.CANCELLED))))
    if not summaries:
        return
    if order.supplier_id != supplier_id:
        raise ValidationError('已有供应商退货记录，不能更换原入库单的供应商。')
    after = {line.pk: line for line in active if line.pk}
    before = InboundLine.objects.in_bulk(row['receipt_line_id'] for row in summaries)
    for row in summaries:
        key = row['receipt_line_id']
        if key not in after or after[key].item_id != before[key].item_id or after[key].quantity < (row['quantity'] or 0):
            raise ValidationError('原入库明细已关联退货，不能换料、删除或把该行收货量改到有效退货总量以下。')


def delete_record(obj, user):
    """Called inside an outer atomic block; a failing batch rolls back in full."""
    guard_purchase_record(obj)
    guard_production_record(obj)
    if isinstance(obj, InboundOrder):
        guard_receipt_returns(obj)
        if obj.payments.exists() or obj.invoices.exists():
            raise ValidationError('入库单已关联付款或发票，请先处理关联记录')
        for line in obj.lines.select_related('item').order_by('item_id','id'):
            StockLedger._post(item=line.item, change_qty=-line.quantity,
                ledger_type=LedgerType.INBOUND_FIX, ref_type='inbound_void',
                ref_id=obj.pk, ref_no=obj.order_no, operator=user, note='入库单作废冲回')
    elif isinstance(obj, OutboundOrder):
        from . import production_workflow as production
        workflow_enabled = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
        parent_order = None
        if workflow_enabled and obj.outbound_type == OutboundKind.SALE and obj.sales_order_no:
            parent_order = CustomerOrder.objects.select_for_update().filter(
                order_no=obj.sales_order_no, customer_id=obj.customer_id).first()
        if obj.receipts.exists():
            raise ValidationError('送货单已有关联收款，不能删除/作废')
        if workflow_enabled and obj.signed_at:
            raise ValidationError('送货单已签收，请先撤销错误签收，或按退货流程处理。')
        lines = list(obj.lines.select_related('item').order_by('item_id','id'))
        production.lock_items({line.item_id for line in lines})
        for line in lines:
            StockLedger._post(item=line.item,change_qty=line.quantity,
                ledger_type=LedgerType.ADJUST,ref_type='delivery_void' if obj.outbound_type==OutboundKind.SALE else 'issue_void',
                ref_id=obj.pk,ref_no=obj.delivery_no or obj.order_no,operator=user,note='出库单作废，恢复库存')
        if workflow_enabled and obj.outbound_type == OutboundKind.SALE:
            production.restore_allocations(obj)
            from .internal_notices import shipment_changed
            shipment_changed(obj, user, 'void')
        sample_removed = obj.is_sample
        obj.delete()
        if parent_order:
            production.refresh_order_stage(parent_order, sample_removed=sample_removed)
        return
    elif isinstance(obj, AssemblyOrder):
        rows = list(StockLedger.objects.filter(ref_type='assembly',ref_id=obj.pk)
                    .values('item_id').annotate(qty=Sum('change_qty')).order_by('item_id'))
        if not rows:
            raise ValidationError('生产单缺少原始库存流水，不能自动作废')
        for row in rows:
            if row['qty']:
                StockLedger._post(item=Item.objects.get(pk=row['item_id']),change_qty=-row['qty'],
                    ledger_type=LedgerType.ADJUST,ref_type='assembly_void',ref_id=obj.pk,
                    ref_no=obj.order_no,operator=user,note='生产单作废冲回')
    elif isinstance(obj, CustomerOrder):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and obj.material_purchases.exists():
            raise ValidationError('订单已关联物料采购单，不能删除。')
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and obj.production_schedules.exists():
            raise ValidationError('订单已有生产排单历史，不能删除。')
        if OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE,sales_order_no=obj.order_no).exists():
            raise ValidationError('订单已有送货单，不能删除；请处理送货/收款后再操作')
    elif isinstance(obj, Project):
        if obj.outbound_orders.exists() or obj.assembly_orders.exists() or obj.receipts.exists() or obj.invoices.exists() or obj.documents.exists():
            raise ValidationError('该履约档案已有用料、生产、收款、发票或文档，不能删除；可归档保留历史')
    elif isinstance(obj, Item):
        if obj.ledger.exists() or obj.bom_lines.exists() or obj.used_in_boms.exists() or obj.customer_order_lines.exists():
            raise ValidationError('物料/产品已有库存流水、配方或订单引用，请停用并保留历史')
        if obj.completion_plans.exists():
            raise ValidationError('产品已有完成计划，请停用并保留历史')
    parent = getattr(obj,'order_id',None) or getattr(obj,'project_id',None)
    obj.delete()
    sync_balances(obj, parent)
    if isinstance(obj, Receipt):
        from .internal_notices import receipt_changed
        receipt_changed(obj, user, 'receipt_removed')


def validate_delivery_order(order, lines, *, classify=False):
    """A linked customer order is a quantity commitment, not a stock posting."""
    if not order.sales_order_no:
        return
    parent = CustomerOrder.objects.select_for_update().filter(order_no=order.sales_order_no).first()
    if not parent:  # free historical external customer reference
        return
    if parent.customer_id != order.customer_id:
        raise ValidationError('送货客户与关联客户订单不一致')
    if parent.status == CustomerOrderStatus.CANCELLED:
        raise ValidationError('已取消订单不能送货')
    if not order.pk and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and parent.status == CustomerOrderStatus.QUOTATION:
        raise ValidationError('报价单不能直接出货，请先确认转为正式订单。')
    from .product_shipping import SAMPLE_ORDER_STATES, formal_sales_lines, sample_sales_lines
    if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and classify:
        order.is_sample = parent.status in SAMPLE_ORDER_STATES
    planned = defaultdict(Decimal)
    for line in parent.lines.all():
        planned[line.product_id] += line.quantity
    delivered = defaultdict(Decimal)
    shipped = sample_sales_lines() if order.is_sample else formal_sales_lines()
    for row in shipped.filter(order__sales_order_no=parent.order_no, order__customer_id=parent.customer_id).exclude(
            order_id=order.pk).values('item_id').annotate(qty=Sum('quantity')):
        delivered[row['item_id']] += row['qty']
    for line in lines:
        delivered[line.item_id] += line.quantity
    for item_id,qty in delivered.items():
        if qty > planned[item_id]:
            raise ValidationError(f'物料/产品 #{item_id} 累计送货 {qty} 超过订单数量 {planned[item_id]}')
    return parent
