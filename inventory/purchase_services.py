from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Prefetch
from django.utils import timezone

from .models import (CustomerOrder, CustomerOrderStatus, DocSequence, InboundLine, InboundOrder,
                     Item, ItemKind, LedgerType, OutboundKind, OutboundLine, OutboundOrder,
                     PurchaseDecision, PurchaseEvidence, PurchaseMovement, PurchaseOrder, PurchaseStatus, StockLedger,
                     SupplierInvoice, SupplierPayment)

ZERO = Decimal('0.00')
MAX_MONEY = Decimal('9999999999.99')
Kind = PurchaseMovement.Kind
State = PurchaseMovement.State
CUSTOMER_SHIPMENT_KINDS = (Kind.DIRECT, Kind.SALE)


def purchase_read(user):
    return user.can_view_purchase_price() or user.is_finance_role


def purchase_write(user):
    return user.can_inbound() and user.can_view_purchase_price()


def may_retry_move(user, move):
    return (purchase_write(user) and user.pk == move.actor_id and move.state == State.VOID
            and move.kind != Kind.RECEIVE and not move.confirmed_at and not move.document_no
            and move.line.order.status == PurchaseStatus.APPROVED)


def retry_move_key(move):
    return uuid5(NAMESPACE_URL, f'factory:purchase-movement-retry:{move.request_key}')


def sales_confirm(user):
    return user.is_sales and user.can_view_sales_amount()


def visible_purchase_evidence(user, queryset):
    if user.is_factory_purchase_only:
        return queryset.exclude(movement__kind__in=CUSTOMER_SHIPMENT_KINDS)
    return queryset


def amount(quantity, price):
    return (quantity * price).quantize(Decimal('0.01'))


def orders_with_activity(queryset=None):
    from .models import PurchaseLine
    if queryset is None:
        queryset = PurchaseOrder.objects.all()
    return queryset.annotate(
        has_decisions=Exists(PurchaseDecision.objects.filter(order=OuterRef('pk'))),
        has_evidence=Exists(PurchaseEvidence.objects.filter(order=OuterRef('pk'))),
    ).select_related('supplier', 'operator').prefetch_related(
        Prefetch('lines', queryset=PurchaseLine.objects.select_related('item', 'product', 'project')),
        Prefetch('lines__movements', queryset=PurchaseMovement.objects.select_related(
            'inbound', 'outbound', 'customer', 'customer_order', 'actor', 'confirmed_by', 'batch', 'approver')),
        Prefetch('payments', queryset=SupplierPayment.objects.select_related('operator')),
        Prefetch('invoices', queryset=SupplierInvoice.objects.select_related('inbound_order', 'operator')),
    )


def summarize(order):
    ordered = fulfilled = ZERO
    movements = []
    has_remaining = can_receive = False
    has_fulfilled = False
    for line in order.lines.all():
        line.received_qty = line.direct_qty = line.reserved_qty = ZERO
        line.batches = []
        for move in line.movements.all():
            move.purchase_line = line
            movements.append(move)
            if move.state == State.POSTED:
                if move.kind == Kind.RECEIVE:
                    line.received_qty += move.quantity
                    if move.stock_left > 0:
                        line.batches.append(move)
                elif move.kind == Kind.DIRECT:
                    line.direct_qty += move.quantity
            elif move.state == State.PENDING and move.kind in (Kind.DIRECT, Kind.RECEIVE):
                line.reserved_qty += move.quantity
        line.remaining = line.quantity - line.received_qty - line.direct_qty
        line.to_allocate = max(ZERO, line.remaining - line.reserved_qty)
        ordered += line.amount
        fulfilled += amount(line.received_qty + line.direct_qty, line.unit_price)
        has_remaining |= line.remaining > 0
        can_receive |= line.to_allocate > 0
        has_fulfilled |= line.remaining < line.quantity

    payments, invoices = list(order.payments.all()), list(order.invoices.all())
    paid = sum((p.amount for p in payments), ZERO)
    invoiced = sum((i.amount for i in invoices), ZERO)
    editable = order.status in (PurchaseStatus.DRAFT, PurchaseStatus.RETURNED) and not (
        payments or invoices or any(move.state != State.VOID for move in movements))
    has_decisions = order.has_decisions if hasattr(order, 'has_decisions') else order.decisions.exists()
    has_evidence = order.has_evidence if hasattr(order, 'has_evidence') else order.evidence.exists()
    deletable = pristine_draft(order, payments or invoices or movements or has_decisions or has_evidence)
    cancelled = order.status == PurchaseStatus.CANCELLED
    complete = not has_remaining and order.status == PurchaseStatus.APPROVED
    owed = max(ZERO, fulfilled - paid)
    if not ordered:
        payment = '无需付款'
    elif paid >= ordered:
        payment = '已付清'
    elif paid:
        payment = '部分付款' if owed or not complete else '已付清'
    else:
        payment = '未付款'
    if paid and not fulfilled:
        payment = '已预付' if paid < ordered else '全额预付'
    invoice = ('不需发票' if not order.invoice_required else '未收票' if not invoiced
               else '已收票' if invoiced >= ordered else '部分收票')
    return dict(ordered=ordered, fulfilled=fulfilled, paid=paid, owed=owed,
                prepaid=max(ZERO, paid - fulfilled), invoiced=invoiced, invoice=invoice,
                payment=payment, complete=complete, cancelled=cancelled, editable=editable, deletable=deletable,
                can_receive=can_receive and order.status == PurchaseStatus.APPROVED,
                receipt=('已取消' if cancelled else '已完成' if complete else
                         '部分履约' if has_fulfilled else '待到货'),
                movements=sorted(movements, key=lambda m: m.pk, reverse=True))


def has_activity(order):
    return (order.payments.exists() or order.invoices.exists() or
            PurchaseMovement.objects.filter(line__order=order).exclude(state=State.VOID).exists())


def pristine_draft(order, linked=None):
    if order.status != PurchaseStatus.DRAFT:
        return False
    if linked is None:
        linked = (order.decisions.exists() or order.evidence.exists() or order.payments.exists()
                  or order.invoices.exists() or PurchaseMovement.objects.filter(line__order=order).exists())
    return not linked


def available(line, exclude=None):
    moves = line.movements.exclude(state=State.VOID)
    if exclude is not None:
        moves = moves.exclude(pk=exclude)
    used = sum((m.quantity for m in moves.filter(kind__in=(Kind.RECEIVE, Kind.DIRECT))), ZERO)
    return line.quantity - used


def allocate_stock(item, prev_balance, delta, explicit_batch):
    """Called only with the Item lock held; general exits use untracked stock then FIFO."""
    batches = PurchaseMovement.objects.filter(line__item=item, kind=Kind.RECEIVE,
                                            state=State.POSTED, stock_left__gt=0)
    if explicit_batch is not None:
        batch = PurchaseMovement.objects.get(pk=explicit_batch, line__item=item, kind=Kind.RECEIVE,
                                             state=State.POSTED)
        updated = batch.stock_left + delta
        if not ZERO <= updated <= batch.quantity:
            raise ValidationError('该入库批次的可用数量不足，或超出可冲回数量。')
        batch.stock_left = updated
        batch.save(update_fields=['stock_left'])
        return
    if delta >= 0:
        return
    batches = list(batches.order_by('pk'))
    untracked = max(ZERO, prev_balance - sum((b.stock_left for b in batches), ZERO))
    needed = max(ZERO, -delta - untracked)
    for batch in batches:
        if needed <= 0:
            break
        taken = min(needed, batch.stock_left)
        batch.stock_left -= taken
        batch.save(update_fields=['stock_left'])
        needed -= taken


def verify_move(move):
    line = move.line
    if move.kind in (Kind.RECEIVE, Kind.INTERNAL):
        StockLedger.require_item_kind(line.item, ItemKind.PURCHASED)
    if line.order.status != PurchaseStatus.APPROVED:
        raise ValidationError('采购单签字后才能办理入库或出库。')
    if move.kind in (Kind.RECEIVE, Kind.DIRECT) and move.quantity > available(line, move.pk):
        raise ValidationError('数量超过该采购行的待履约量（含待确认的直发）。')
    if move.kind in (Kind.SALE, Kind.INTERNAL):
        pending = (move.batch.warehouse_issues.filter(state=State.PENDING).exclude(pk=move.pk)
                   if move.batch_id else [])
        reserved = sum((m.quantity for m in pending), ZERO)
        if (not move.batch_id or move.batch.line_id != line.pk or move.batch.kind != Kind.RECEIVE
                or move.batch.state != State.POSTED or move.quantity > move.batch.stock_left - reserved):
            raise ValidationError('请选择该物料有效的入库批次，且数量不得超过批次余额（扣除待确认量）。')
    if move.kind in (Kind.SALE, Kind.DIRECT):
        if not move.customer_id:
            raise ValidationError('销售出库或供应商直发必须选择客户。')
        if move.customer_order_id and (move.customer_order.customer_id != move.customer_id or
                move.customer_order.status not in (CustomerOrderStatus.FORMAL,
                    CustomerOrderStatus.IN_PRODUCTION, CustomerOrderStatus.TO_DELIVER,
                    CustomerOrderStatus.DELIVERED, CustomerOrderStatus.RECEIVED)):
            raise ValidationError('请选择该客户有效的正式订单，或交由业务确认送货单。')
        if move.customer_order_id and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            from .table_services import validate_delivery_order
            if not move.customer_order.lines.filter(product_id=line.item_id).exists():
                raise ValidationError('采购物料与客户订单的产品编码不一致，不能抵扣成品订单。独立销售原料请不要选择关联客户订单。')
            validate_delivery_order(OutboundOrder(customer_id=move.customer_id, sales_order_no=move.customer_order.order_no),
                                    [OutboundLine(item_id=line.item_id, quantity=move.quantity)])


def post_move(move, user):
    """The caller locks the purchase header and wraps creation and posting in one transaction."""
    line = move.line
    parent = None
    if move.kind in CUSTOMER_SHIPMENT_KINDS and move.customer_order_id:
        parent = move.customer_order = CustomerOrder.objects.select_for_update().get(pk=move.customer_order_id)
    if move.kind != Kind.DIRECT:
        line.item = Item.objects.select_for_update().get(pk=line.item_id)
        if move.batch_id:
            move.batch.refresh_from_db()
    verify_move(move)
    order = line.order
    if move.kind == Kind.RECEIVE:
        inbound = InboundOrder.objects.create(
            supplier=order.supplier, order_no=DocSequence.next_no('RK'), purchase_no=order.order_no,
            receipt_no=move.source_reference, inbound_date=move.event_date, operator=user,
            due_date=order.due_date, note=move.note)
        part = InboundLine.objects.create(order=inbound, item=line.item, quantity=move.quantity,
                                          unit_price=line.unit_price, remark=line.note)
        StockLedger.apply_inbound(inbound, [part], operator=user)
        # _post takes the same Item lock that other exits use; it stays held until commit.
        move.stock_left = move.quantity
        move.inbound = inbound
        move.document_no = inbound.order_no
    else:
        internal = move.kind == Kind.INTERNAL
        if not internal and move.sale_price is None:
            raise ValidationError('业务确认时必须填写实际销售单价。')
        if not internal and amount(move.quantity, move.sale_price) > MAX_MONEY:
            raise ValidationError('销售金额超过单据允许的上限。')
        outbound = OutboundOrder(
            order_no=DocSequence.next_no('CK'), operator=user,
            outbound_date=move.event_date, outbound_type=OutboundKind.PROJECT if internal else OutboundKind.SALE,
            project=line.project if internal else None, usage_note=line.purpose if internal else '',
            customer=move.customer, sales_order_no=move.customer_order.order_no if move.customer_order_id else '',
            delivery_address=(move.customer.delivery_address or move.customer.address) if move.customer_id else '',
            contact_person=move.customer.contact_person if move.customer_id else '',
            contact_phone=move.customer.phone if move.customer_id else '')
        if not internal:
            from .table_services import validate_delivery_order
            if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
                validate_delivery_order(outbound, [OutboundLine(item_id=line.item_id, quantity=move.quantity)])
            outbound.delivery_no = DocSequence.next_no('SH')
        outbound.save()
        OutboundLine.objects.create(order=outbound, item=line.item, quantity=move.quantity,
                                     unit_price=line.unit_price if internal else move.sale_price,
                                     cost_source='采购批次成交价' if internal else '',
                                     cost_date=move.batch.event_date if internal else None,
                                     remark=move.note)
        if move.kind != Kind.DIRECT:
            StockLedger._post(item=line.item, change_qty=-move.quantity, ledger_type=LedgerType.OUTBOUND,
                              ref_type='outbound', ref_id=outbound.pk, ref_no=outbound.order_no,
                              operator=user, note=move.note, purchase_batch=move.batch_id)
        move.outbound = outbound
        move.document_no = outbound.delivery_no or outbound.order_no
    move.state = State.POSTED
    move.confirmed_by = user
    move.confirmed_at = timezone.now()
    move.save()
    if parent and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
        from .production_workflow import refresh_order_stage
        refresh_order_stage(parent)


def void_move(move, user, reason):
    if move.state == State.VOID:
        return
    if move.state == State.POSTED and move.kind in (Kind.RECEIVE, Kind.DIRECT):
        if move.line.order.payments.exists() or move.line.order.invoices.exists():
            raise ValidationError('采购单已有付款或发票，请先核对并处理原凭证再冲销。')
    inbound, outbound = move.inbound, move.outbound
    parent = None
    if inbound:
        from .table_services import guard_receipt_returns
        inbound = InboundOrder.objects.select_for_update().get(pk=inbound.pk)
        guard_receipt_returns(inbound)
        Item.objects.select_for_update().get(pk=move.line.item_id)
        move.refresh_from_db(fields=['stock_left'])
        if move.warehouse_issues.exclude(state=State.VOID).exists() or move.stock_left != move.quantity:
            raise ValidationError('该批次已领用或被待确认出库占用，不能直接冲销。')
        if inbound.payments.exists() or inbound.invoices.exists():
            raise ValidationError('入库单有关联付款或发票，不能直接冲销。')
        StockLedger._post(item=move.line.item, change_qty=-move.quantity, ledger_type=LedgerType.INBOUND_FIX,
                          ref_type='inbound', ref_id=inbound.pk, ref_no=inbound.order_no,
                          operator=user, note=reason, purchase_batch=move.pk)
        move.stock_left = ZERO
    if outbound:
        outbound = OutboundOrder.objects.select_for_update().get(pk=outbound.pk)
        if move.kind in CUSTOMER_SHIPMENT_KINDS and outbound.sales_order_no and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            parent = CustomerOrder.objects.select_for_update().filter(order_no=outbound.sales_order_no,
                                                                        customer_id=outbound.customer_id).first()
        if outbound.receipts.exists() or move.signed_at:
            raise ValidationError('送货单已有收款或签收记录，不能直接冲销；请先处理退款或退货。')
        if move.kind != Kind.DIRECT:
            StockLedger._post(item=move.line.item, change_qty=move.quantity, ledger_type=LedgerType.ADJUST,
                              ref_type='outbound_void', ref_id=outbound.pk, ref_no=outbound.order_no,
                              operator=user, note=reason, purchase_batch=move.batch_id)
    move.inbound = move.outbound = None
    move.state = State.VOID
    move.void_reason = reason
    move.save()
    if inbound:
        inbound.delete()
    if outbound:
        if move.kind in CUSTOMER_SHIPMENT_KINDS:
            from .internal_notices import shipment_changed
            shipment_changed(outbound, user, 'void', related_users=(move.actor_id,))
        outbound.delete()
        if parent:
            from .production_workflow import refresh_order_stage
            refresh_order_stage(parent)
