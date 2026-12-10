from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.urls import reverse

from accounts.internal_messages import publish
from accounts.models import InternalDecision, InternalMessage, InternalMessageKind, Position
from . import models as m
from .purchase_services import purchase_write
from .table_services import audit
from .views_supplier_delivery import receipt_rows, source_query
from .views_supplier_reconcile import reconcile_row

Statement = m.MonthlyPurchaseStatement
Status = Statement.Status
ZERO = Decimal('0.00')
SOURCE = 'purchase_monthly'
LABELS = {'submit': '登记供应商确认并提交', 'confirm': '确认', 'return': '退回复核', 'reopen': '重新打开',
          'assign': '改派待确认人'}


def period(month):
    return month, date(month.year, month.month, monthrange(month.year, month.month)[1])


def can_read(user):
    return user.is_active and user.can_view_material_cost()


def can_buy(user):
    return can_read(user) and purchase_write(user)


def can_supervise(user):
    return can_buy(user) and (user.is_admin_role or user.is_high_position or
                              user.position in (Position.MANAGER, Position.SUPERVISOR))


def can_finance(user):
    return can_read(user) and user.is_finance_role


def money(value):
    return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def line(key, day, doc, order, order_id, code, name, unit, quantity, price, rate, tax_price, *, specification=""):
    quantity = Decimal(quantity)
    amount = money(quantity * price) if price is not None else None
    return {'key': key, 'day': day.isoformat(), 'doc': doc or '', 'order': order or '', 'purchase_id': order_id,
            'code': code, 'name': name, 'specification': specification, 'unit': unit, 'quantity': f'{quantity.normalize():f}',
            'price': None if price is None else f'{price.normalize():f}', 'rate': rate,
            'tax_price': None if tax_price is None else f'{tax_price.normalize():f}',
            'amount': None if amount is None else str(amount)}


def monthly_lines(month, supplier_id=None):
    bounds = period(month)
    data = {'period': bounds, 'supplier_id': supplier_id}
    rows = defaultdict(list)
    for direct in (False, True):
        for record in source_query(direct=direct, data=data, show_prices=True, reconcile=True).iterator(chunk_size=300):
            values, _, purchase_id, _ = reconcile_row(record)
            rows[record[-1]].append(line(f'{record[0]}:{record[1]}', values['date'], values['delivery_no'],
                values['purchase_no'], purchase_id, values['code'], values['name'], values['unit'], values['delivered'],
                values['price'], values['rate'], values['with_tax'], specification=values['spec']))
    returns = m.SupplierReturnShipment.objects.filter(date__range=bounds, return_record__receipt_line_id__in=
        receipt_rows().order_by().values('pk')).exclude(return_record__status=m.SupplierReturnRecord.Status.CANCELLED)
    if supplier_id:
        returns = returns.filter(return_record__receipt_line__order__supplier_id=supplier_id)
    for shipment in returns.select_related('return_record__receipt_line__item',
            'return_record__receipt_line__supplier_delivery_data',
            'return_record__receipt_line__order__purchase_movement__line').iterator(chunk_size=300):
        record = shipment.return_record
        part = record.receipt_line
        item, inbound = part.item, part.order
        metadata = getattr(part, 'supplier_delivery_data', None)
        movement = getattr(inbound, 'purchase_movement', None)
        price = metadata.unit_price if metadata and metadata.unit_price is not None else part.unit_price
        rate = metadata.tax_rate if metadata else None
        rows[inbound.supplier_id].append(line(f'return:{shipment.pk}', shipment.date, record.reference, inbound.purchase_no,
            movement.line.order_id if movement else None, item.code, item.name,
            (movement.line.unit if movement else '') or item.unit, -shipment.quantity, price,
            f'{rate.normalize():f}%' if rate is not None else None, metadata.tax_included_price if metadata else None,
            specification=(metadata.specification if metadata else "") or
            (movement.line.spec if movement else "") or item.material_specification))
    for lines in rows.values():
        lines.sort(key=lambda row: (row['day'], row['key']))
    return rows


def totals(lines):
    delivery, returns, missing = ZERO, ZERO, 0
    for row in lines:
        if row['amount'] is None:
            missing += 1
        elif row['key'].startswith('return:'):
            returns += -Decimal(row['amount'])
        else:
            delivery += Decimal(row['amount'])
    return delivery, returns, delivery - returns, missing


def current_terms(supplier, lines, order_terms):
    terms = sorted({order_terms.get(row['purchase_id']) or supplier.payment_terms for row in lines} - {''})
    return ' / '.join(terms)[:500] or supplier.payment_terms


def actual_payments(supplier, month):
    return m.SupplierPayment.objects.filter(pay_date__range=period(month)).filter(
        Q(purchase_order__supplier=supplier) | Q(order__supplier=supplier)).select_related('order', 'purchase_order')


def undated_returns(supplier, month):
    returns = m.SupplierReturnRecord.objects.filter(receipt_line__order__supplier=supplier,
        return_date__lte=period(month)[1]).exclude(status=m.SupplierReturnRecord.Status.CANCELLED).annotate(
            dated=Sum('shipments__quantity'))
    return [row for row in returns if (row.returned_quantity or (
        row.quantity if row.status in (row.Status.SENT, row.Status.CLOSED) and row.returned_quantity is None else ZERO))
        > (row.dated or ZERO)]


def available_actions(user, row):
    steps = {'buyer': (row.buyer_id, can_buy), 'supervisor': (row.supervisor_id, can_supervise),
             'finance': (row.finance_id, can_finance)}
    if row.status in (Status.DRAFT, Status.RETURNED):
        return ['submit'] if can_buy(user) else []
    if row.status == Status.CONFIRMED:
        return ['reopen'] if can_finance(user) else []
    owner, allowed = steps[row.status]
    result = ['confirm', 'return'] if user.pk == owner and allowed(user) else []
    return [*result, 'assign'] if user.is_admin_role else result


def notify(row, actor, action):
    pending = InternalMessage.objects.filter(source_kind=SOURCE, source_id=row.pk, decision=InternalDecision.PENDING)
    pending.update(decision=InternalDecision.APPROVED if action == 'confirm' else InternalDecision.RETURNED)
    next_signer = {Status.BUYER: row.buyer, Status.SUPERVISOR: row.supervisor, Status.FINANCE: row.finance}.get(row.status)
    users = [row.buyer_id, row.supervisor_id, row.finance_id] if not next_signer else []
    depts = ('finance',) if row.status == Status.FINANCE else ('procurement', 'finance') if not next_signer else ('procurement',)
    publish(key=f'purchase-month:{row.pk}:{row.revision}', title=f'{row.month:%Y-%m} 采购月结：{row.get_status_display()}',
            body='请打开有权限的采购月结单查看或办理。', sender=actor, users=users, departments=depts, signer=next_signer,
            source=(SOURCE, row.pk), kind=InternalMessageKind.WORKFLOW if next_signer else InternalMessageKind.RESULT,
            decision=InternalDecision.PENDING if next_signer else '')


def apply(user, row, action, data, lines):
    if action not in available_actions(user, row):
        raise PermissionDenied
    if data['revision'] != row.revision:
        raise ValidationError('对账单已更新，请刷新再操作。')
    previous = row.status
    note = data.get('note', '')
    if action == 'submit':
        if not lines:
            raise ValidationError('该供应商本月没有生效送货或实退明细。')
        _, _, net, missing = totals(lines)
        if missing:
            raise ValidationError('仍有缺少单价的明细，请先补齐再提交。')
        try:
            with transaction.atomic():
                m.MonthlyPurchaseClaim.objects.bulk_create([m.MonthlyPurchaseClaim(statement=row, source_key=part['key']) for part in lines])
        except IntegrityError as exc:
            raise ValidationError('有明细已归入另一张月结单，请先核查并打开原月结单。') from exc
        row.buyer, row.supervisor, row.finance = data['buyer'], data['supervisor'], data['finance']
        row.attachment, row.attachment_name = data['attachment'], data['attachment_name']
        row.supplier_note, row.supplier_amount = note, data['supplier_amount']
        row.snapshot, row.payable, row.payable_reason = lines, max(ZERO, net), ''
        order_ids = {part['purchase_id'] for part in lines} - {None}
        row.terms = current_terms(row.supplier, lines, dict(m.PurchaseOrder.objects.filter(pk__in=order_ids).values_list('pk', 'terms')))
        row.status = Status.BUYER
    elif action in ('return', 'reopen'):
        if not note:
            raise ValidationError('请填写退回或重新打开原因。')
        row.claims.all().delete()
        row.status = Status.RETURNED
    elif action == 'assign':
        if not note:
            raise ValidationError('请填写改派原因。')
        key = row.status
        replacement = data['replacement']
        allowed = {Status.BUYER: can_buy, Status.SUPERVISOR: can_supervise, Status.FINANCE: can_finance}[row.status]
        if not allowed(replacement) or replacement.pk in [getattr(row, f'{field}_id') for field in ('buyer','supervisor','finance') if field != key]:
            raise ValidationError('改派对象没有该岗位权限，或与其他确认人重复。')
        setattr(row, key, replacement)
    else:
        if row.snapshot != lines:
            raise ValidationError('源单与提交时不一致，请退回并重新核对后提交。')
        if previous == Status.FINANCE:
            payable = data['payable']
            if (payable != row.payable or row.supplier_amount != totals(row.snapshot)[2]) and not data.get('payable_reason'):
                raise ValidationError('付款金额或供应商附件金额与统计存在差异，请填写原因。')
            row.payable, row.payable_reason = payable, data.get('payable_reason', '')
        row.status = {Status.BUYER: Status.SUPERVISOR, Status.SUPERVISOR: Status.FINANCE, Status.FINANCE: Status.CONFIRMED}[previous]
    row.revision += 1
    row.save()
    m.MonthlyPurchaseAction.objects.create(statement=row, actor=user, action=action, note=note,
        evidence={'from': previous, 'to': row.status, 'revision': row.revision, 'payable': str(row.payable),
                  'reason': row.payable_reason, 'supplier_amount': str(row.supplier_amount), 'attachment': row.attachment.name,
                  'reviewers': [row.buyer_id, row.supervisor_id, row.finance_id],
                  **({'snapshot': row.snapshot} if action == 'submit' else {})})
    audit(user, 'purchase-monthly', LABELS[action], [row.pk], previous=previous, status=row.status, note=note)
    notify(row, user, action)


def detail_url(supplier_id, month):
    return reverse('purchase_monthly_detail', args=[supplier_id, month.strftime('%Y-%m')])
