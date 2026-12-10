from collections import defaultdict
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from django.core.exceptions import ValidationError
from django.db.models import Sum

from accounts.internal_messages import publish
from accounts.models import User

from . import models as m
from .purchase_services import purchase_write
from .table_services import audit


def visible_requests(user):
    rows = m.IssuePurchaseRequest.objects.all()
    return rows if purchase_write(user) else rows.filter(requester=user)


def purchase_key(source, group):
    return uuid5(NAMESPACE_URL, f'factory:issue-purchase:{source.key}:{group}')


def submit_request(key, actor, order, lines, items):
    # Called with the relevant inventory rows already locked by the document editor.
    existing = m.IssuePurchaseRequest.objects.filter(key=key, requester=actor).first()
    if existing:
        return existing
    required = defaultdict(Decimal)
    remarks = defaultdict(list)
    for line in lines:
        required[line.item_id] += line.quantity
        if line.remark and line.remark not in remarks[line.item_id]:
            remarks[line.item_id].append(line.remark)
    stock = dict(m.StockLedger.objects.filter(item_id__in=required).order_by().values('item_id')
                 .annotate(qty=Sum('change_qty')).values_list('item_id', 'qty'))
    suppliers = dict(m.Supplier.objects.filter(pk__in={i.supplier_id for i in items.values()}, is_active=True)
                     .values_list('pk', 'name'))
    by_supplier = defaultdict(list)
    for item_id, qty in required.items():
        available = max(Decimal(0), stock.get(item_id, Decimal(0)))
        if available >= qty:
            continue
        shortage = qty - available
        if shortage >= Decimal('100000000000'):
            raise ValidationError('单种原料缺口超过采购单数量上限，请分单申请。')
        item = items[item_id]
        by_supplier[item.supplier_id if item.supplier_id in suppliers else 0].append({
            'item': item_id, 'name': f'{item.code} {item.name}', 'unit': item.unit,
            'specification': item.material_specification,
            'spec': item.material_specification[:200], 'quantity': str(shortage),
            'stock': str(available), 'requested': str(qty), 'note': '；'.join(remarks[item_id])[:200],
        })
    if not by_supplier:
        raise ValidationError('所填原料库存均足够，不需要转采购。')
    groups = []
    for supplier, rows in sorted(by_supplier.items()):
        for start in range(0, len(rows), 100):
            groups.append({'supplier': supplier or None, 'label': suppliers.get(supplier, '未指定供应商'),
                           'rows': rows[start:start + 100]})
    payload = {'groups': groups, 'header': {'project': order.project_id, 'customer': order.customer_id,
        'receiver': order.receiver_id, 'usage_note': order.usage_note, 'operator_name': order.operator_name},
        'lines': [{'item': line.item_id, 'quantity': str(line.quantity), 'remark': line.remark} for line in lines]}
    request, created = m.IssuePurchaseRequest.objects.get_or_create(key=key, defaults={
        'requester': actor, 'payload': payload})
    if request.requester_id != actor.pk:
        raise ValidationError('提交凭据已使用，请重新打开领料单。')
    if created:
        users = User.active_administrators() | User.objects.filter(is_active=True, grant_purchase=True)
        publish(key=f'issue-purchase:{request.pk}', title=f'{request.number} 领料缺料待采购', body=order.usage_note,
                sender=actor, users=users.values_list('pk', flat=True), departments=('procurement',),
                source=('issue_purchase', request.pk))
        audit(actor, 'issues', 'request_purchase', [request.pk], request_no=request.number, **payload)
    return request
