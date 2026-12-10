"""Information-center links to existing forms and business workflows."""
from dataclasses import dataclass
from urllib.parse import urlencode

from django.db.models import Q
from django.urls import reverse

from accounts.departments import can_access_finished_samples, can_create_products, can_issue_raw, can_manage_schedules
from accounts.models import RegistrationStatus, User
from finance.models import FinanceEntry

from . import models as m
from .outbound_approval import visible as visible_outbound
from .purchase_services import CUSTOMER_SHIPMENT_KINDS, purchase_read, purchase_write, sales_confirm
from .table_registry import CATALOG, can_write


def link(route, *args, **query):
    return reverse(route, args=args) + ('?' + urlencode(query) if query else '')


def new_document_groups(user):
    from .views_engineering_tests import _can_act as can_request_test
    from .views_product_completion import can_manage_completion_plan

    write = lambda name: can_write(user, CATALOG[name])
    groups = (
        ('业务与出货', (
            ('新建客户订单', user.is_sales, 'customer_order_create'),
            ('新建报价单', user.is_sales, 'quotation_create'),
            ('新建发货单', write('deliveries'), 'delivery_create'),
            ('登记客户收款（选发货单）', user.is_finance_role or sales_confirm(user), 'internal_documents', {'kind': 'delivery'}),
        )),
        ('采购与仓库', (
            ('新建采购单', purchase_write(user), 'purchase_create'),
            ('新增原料入库单', write('inbound'), 'inbound_create'),
            ('新增原料领料单 / 缺料转采购', can_issue_raw(user), 'issue_create'),
            ('成品样品领用申请', can_access_finished_samples(user), 'finished_sample_list', {'new': 1}),
        )),
        ('生产与工程', (
            ('新建生产排单', can_manage_schedules(user), 'production_schedule_create'),
            ('成品入库（选排单）', can_manage_schedules(user), 'internal_documents', {'kind': 'schedule'}),
            ('新建生产记录', write('assemblies'), 'assembly_create'),
            ('新建产品', can_create_products(user), 'product_create'),
            ('新建产品完成计划（选产品）', can_manage_completion_plan(user), 'internal_documents', {'kind': 'product'}),
            ('产品 / 原材料送检申请', can_request_test(user, 'production'), 'production_test_requests', {'new': 1}),
            ('材料承认送检申请', can_request_test(user, 'procurement'), 'procurement_test_requests', {'new': 1}),
        )),
        ('财务', (
            ('新增财务收支', user.is_finance_role, 'finance_list'),
            ('登记供应商付款 / 发票（选采购单）', user.is_finance_role, 'internal_documents', {'kind': 'purchase'}),
        )),
    )
    return [(group, [(label, link(route, **(params[0] if params else {})))
                     for label, allowed, route, *params in entries if allowed]) for group, entries in groups]


@dataclass(frozen=True)
class Source:
    label: str
    rows: object
    route: str
    fields: tuple
    number: str = ''
    prefix: str = ''
    parent: str = ''
    native: bool = False
    private: bool = False
    notify: bool = True

    def search(self, q):
        if not q:
            return self.rows.order_by('-pk')
        filters = Q()
        for field in self.fields:
            filters |= Q(**{f'{field}__icontains': q})
        number = q.upper().removeprefix(self.prefix) if self.prefix else q
        if number.isascii() and number.isdecimal() and len(number) <= 18:
            filters |= Q(pk=int(number))
        return self.rows.filter(filters).order_by('-pk')

    def describe(self, row):
        number = ((getattr(row, self.number) or '') if self.number else '') or (
            row.order_no if self.route == 'delivery_detail' else f'{self.prefix}{row.pk}')
        args = (getattr(row, self.parent), row.pk) if self.parent else (row.pk,)
        return link(self.route, *args), f'{self.label} {number}'


def sources(user):
    from .issue_purchasing import visible_requests
    from .views_engineering_tests import visible_test_requests
    from .views_finished_samples import visible_samples

    orders = m.CustomerOrder.objects.all()
    outbound = m.OutboundOrder.objects.all()
    deliveries = outbound.filter(outbound_type=m.OutboundKind.SALE)
    if not (purchase_read(user) or user.can_view_sales_amount()):
        deliveries = deliveries.filter(purchase_movement__isnull=True)
    specs = {
        'order': Source('客户订单 / 报价单', orders, 'customer_order_detail', ('order_no', 'customer__name'), 'order_no'),
        'inbound': Source('原料入库单', m.InboundOrder.objects.all(), 'inbound_detail', ('order_no', 'supplier__name'), 'order_no'),
        'issue': Source('原料领料单', outbound.filter(outbound_type=m.OutboundKind.PROJECT), 'issue_detail', ('order_no',), 'order_no'),
        'delivery': Source('发货单', deliveries, 'delivery_detail', ('delivery_no', 'order_no', 'sales_order_no', 'customer__name'),
                           'delivery_no', private=True),
        'schedule': Source('生产排单', m.ProductionSchedule.objects.all(), 'production_schedule_detail',
                           ('order_no', 'product__name', 'customer_order__order_no'), 'order_no'),
        'assembly': Source('生产记录', m.AssemblyOrder.objects.all(), 'assembly_detail', ('order_no', 'product__name'), 'order_no'),
        'batch': Source('成品入库批次', m.FinishedBatch.objects.all(), 'finished_batch_detail', ('batch_no', 'product_name'), 'batch_no'),
        'completion': Source('产品完成计划', m.ProductCompletionPlan.objects.all(), 'product_completion_detail',
                             ('batch_name', 'product__name'), 'batch_name', parent='product_id'),
        'product': Source('产品', m.Item.objects.filter(kind=m.ItemKind.FINISHED, is_active=True), 'product_detail',
                          ('code', 'name', 'model_no'), 'code'),
        'engineering_test': Source('工程送检申请', visible_test_requests(user), 'engineering_test_detail', ('item_code', 'item_name', 'batch'),
                                   'number', prefix='TST-', native=True, private=True),
        'outbound_approval': Source('领料 / 发货待签核单', visible_outbound(user), 'outbound_approval_detail', (),
                                    prefix='SQ-', native=True, private=True),
    }
    if can_access_finished_samples(user):
        specs['finished_sample'] = Source('成品样品领用单', visible_samples(user), 'finished_sample_detail', ('product_label',),
                                          'number', prefix='YP-', native=True, private=True)
    if can_issue_raw(user) or purchase_write(user):
        specs['issue_purchase'] = Source('缺料采购需求', visible_requests(user), 'issue_purchase_detail',
                                         ('payload__header__usage_note',), 'number', prefix='LLCG-', private=True, native=True)
    if purchase_read(user):
        specs['purchase'] = Source('采购单', m.PurchaseOrder.objects.all(), 'purchase_detail', ('order_no', 'supplier__name'),
                                   'order_no', native=True, private=True)
    if user.is_finance_role:
        specs['finance'] = Source('财务收支凭证', FinanceEntry.objects.all(), 'finance_edit', ('voucher_no', 'summary'),
                                  'voucher_no', private=True)
    if user.can_manage_users():
        specs['registration'] = Source('注册审核', User.objects.filter(registration_status=RegistrationStatus.PENDING),
                                       'registration_review', ('username', 'login_name'), 'username', native=True, notify=False)
    if user.is_admin_role or sales_confirm(user):
        movements = m.PurchaseMovement.objects.filter(state=m.PurchaseMovement.State.PENDING)
        shipments = Q(kind__in=CUSTOMER_SHIPMENT_KINDS) & (Q(approver=user) | Q(approver__isnull=True))
        internal_kinds = (m.PurchaseMovement.Kind.INTERNAL, m.PurchaseMovement.Kind.RECEIVE)
        internal = Q(kind__in=internal_kinds, approver=user) if user.is_admin_role else Q(pk__in=[])
        specs['shipment'] = Source('采购出入库 / 直发待签核', movements.filter(shipments | internal),
                                   'purchase_ship_confirm', ('line__order__order_no',), native=True, notify=False)
    return specs


def related_creation(user, kind, row):
    from .views_product_completion import can_manage_completion_plan
    from .views_sales import can_register_delivery_receipt

    if kind == 'schedule' and row.status == m.ScheduleStatus.COMPLETED and can_manage_schedules(user):
        return [('确认成品入库', link('production_schedule_receive', row.pk))]
    if kind == 'product' and can_manage_completion_plan(user):
        return [('新建产品完成计划', link('product_completion_create', row.pk))]
    if kind == 'delivery' and can_register_delivery_receipt(user, row):
        return [('登记客户收款', link('receipt_create', row.pk))]
    if kind == 'purchase' and row.status == m.PurchaseStatus.APPROVED:
        actions = []
        if purchase_write(user):
            actions.extend([('确认采购入库', link('purchase_move', row.pk, 'receive')),
                            ('采购出库 / 直发', link('purchase_move', row.pk, 'out'))])
        if user.is_finance_role:
            actions.append(('登记供应商付款', link('purchase_financial', row.pk, 'payment')))
            if row.invoice_required:
                actions.append(('登记进项发票', link('purchase_financial', row.pk, 'invoice')))
        return actions
    return []
