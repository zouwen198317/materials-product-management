from decimal import Decimal
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse

from accounts.models import InternalMessage, Role, User

from . import models as m
from .internal_notices import customer_order_saved
from .order_department_work import DOCUMENT_TITLES
from .production_workflow import business_date


class OrderDepartmentWorkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = {code: User.objects.create_user(code, department=label, role=role)
                     for code, label, role in [('business', '业务部', Role.SALES), ('procurement', '采购部', Role.PURCHASER),
                         ('engineering', '工程部', Role.ENGINEER), ('warehouse', '仓库部', Role.VIEWER),
                         ('shipping', '出货部', Role.VIEWER), ('finance', '财务部', Role.FINANCE)]}
        cls.customer = m.Customer.objects.create(code='DEP-CUST', name='部门单据客户', delivery_address='测试收货地址')
        cls.supplier = m.Supplier.objects.create(code='DEP-SUP', name='部门单据供应商')
        raw_cat = m.Category.objects.create(name='部门单据原料')
        finished = m.Category.objects.create(name='部门单据成品', kind=m.ItemKind.FINISHED)
        cls.raw = m.Item.objects.create(code='DEP-RAW', name='共用原料', category=raw_cat, supplier=cls.supplier)
        cls.product = m.Item.objects.create(code='DEP-A', name='成品甲', category=finished, kind=m.ItemKind.FINISHED)
        cls.second = m.Item.objects.create(code='DEP-B', name='成品乙', category=finished, kind=m.ItemKind.FINISHED)
        cls.order = m.CustomerOrder.objects.create(order_no='CO-DEP-WORK', customer=cls.customer,
            status=m.CustomerOrderStatus.FORMAL, operator=cls.users['business'])
        for product, qty in [(cls.product, 3), (cls.second, 2)]:
            m.CustomerOrderLine.objects.create(order=cls.order, product=product, quantity=qty, unit_price=789)
            m.BomLine.objects.create(product=product, component=cls.raw, quantity=2)
        for item, qty in [(cls.product, 1), (cls.raw, 3)]:
            m.StockLedger._post(item, Decimal(qty), m.LedgerType.ADJUST, operator=cls.users['business'])
        customer_order_saved(cls.order, cls.users['business'])
        cls.notice = InternalMessage.objects.get(event_key=f'order-created:{cls.order.pk}')

    def doc(self, department):
        return reverse('order_department_document', args=[self.order.pk, department])

    def test_boards_link_to_own_documents_and_permission_is_rechecked(self):
        for code, label in DOCUMENT_TITLES.items():
            with self.subTest(department=code):
                self.client.force_login(self.users[code])
                for url in (reverse('department_messages', args=[code]),
                            reverse('department_message_detail', args=[code, self.notice.pk])):
                    self.assertContains(self.client.get(url), self.doc(code))
                self.assertContains(self.client.get(self.doc(code)), label)
                for other in DOCUMENT_TITLES.keys() - {code}:
                    self.assertEqual(self.client.get(self.doc(other)).status_code, 403)
        self.client.force_login(self.users['warehouse'])
        self.assertContains(self.client.get(self.doc('warehouse')), '本次可备数量')
        self.assertNotContains(self.client.get(self.doc('warehouse')), '按可交数量转送货')
        self.client.force_login(self.users['shipping'])
        self.assertContains(self.client.get(self.doc('shipping')), '测试收货地址')
        self.assertNotContains(self.client.get(self.doc('shipping')), '789')
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertEqual(self.product.ledger.first().balance_after, 1)
        self.order.status = m.CustomerOrderStatus.TO_SAMPLE
        self.order.save(update_fields=['status'])
        self.assertEqual(self.client.get(self.doc('shipping')).status_code, 404)

    def test_purchase_shortages_are_combined_and_draft_keeps_source(self):
        self.client.force_login(self.users['procurement'])
        page = self.client.get(self.doc('procurement'))
        row, = page.context['material_rows']
        self.assertEqual((row['required'], row['available'], row['shortage']), (8, 3, 5))
        url = reverse('purchase_create') + f'?customer_order={self.order.pk}&supplier={self.supplier.pk}'
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['form'].initial['supplier'], self.supplier.pk)
        self.assertEqual(page.context['formset'].forms[0].initial['quantity'], 5)
        self.assertNotIn('unit_price', page.context['formset'].forms[0].initial)
        payload = {'supplier': self.supplier.pk, 'order_date': business_date().isoformat(), 'operator_name': '采购员',
            'key': page.context['form'].initial['key'], 'revision_check': '1', 'lines-TOTAL_FORMS': '1',
            'lines-INITIAL_FORMS': '0', 'lines-0-item': self.raw.pk, 'lines-0-quantity': '5',
            'lines-0-unit_price': '12.35', 'lines-0-purpose': f'客户订单 {self.order.order_no}'}
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        order = self.order.material_purchases.get()
        self.assertEqual(order.status, m.PurchaseStatus.DRAFT)
        self.assertEqual(order.lines.get().quantity, 5)
        self.assertContains(self.client.get(response.url), self.order.order_no)
        self.assertEqual(self.client.get(self.doc('procurement')).context['material_rows'][0]['shortage'], 0)
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(self.order.material_purchases.count(), 1)
        self.assertEqual(self.raw.ledger.first().balance_after, 3)

    def test_quote_to_formal_uses_same_order_and_rechecks_revision_and_permissions(self):
        m.CustomerOrder.objects.filter(pk=self.order.pk).update(status=m.CustomerOrderStatus.QUOTATION)
        self.order.refresh_from_db()
        buyer = self.users['procurement']
        business = self.users['business']
        formalize = reverse('customer_order_formalize', args=[self.order.pk])
        self.client.force_login(buyer)
        self.assertEqual(self.client.get(formalize).status_code, 403)
        self.client.force_login(business)
        compose = reverse('internal_linked_notice', args=['order', self.order.pk])
        notice = self.client.post(compose, {'key': str(uuid4()), 'title': '客户已确认报价', 'departments': ['business']})
        self.assertContains(self.client.get(notice.url), formalize)
        self.assertContains(self.client.get(formalize), '确认转正式订单')
        line_values = list(self.order.lines.values())
        self.assertEqual(self.client.post(formalize, {'revision': 'stale'}).url, formalize)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.QUOTATION)
        data = {'revision': self.client.get(formalize).context['revision']}
        self.assertEqual(self.client.post(formalize, data).status_code, 302)
        self.assertEqual(self.client.post(formalize, data).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.FORMAL)
        self.assertEqual(list(self.order.lines.values()), line_values)
        self.assertEqual(self.customer.customer_orders.count(), 1)
        self.assertFalse(m.OutboundOrder.objects.filter(customer=self.customer).exists())

    def test_manual_signature_offers_conversion_only_after_approval(self):
        business, buyer, signer = (self.users[code] for code in ('business', 'procurement', 'engineering'))
        self.client.force_login(business)
        compose = reverse('internal_linked_sign', args=['order', self.order.pk])
        for decision in ('returned', 'approved'):
            with self.subTest(decision=decision):
                self.client.force_login(business)
                response = self.client.post(compose, {'key': str(uuid4()), 'title': '确认订单资料',
                    'signer': signer.pk, 'users': [buyer.pk], 'departments': ['procurement']})
                request = InternalMessage.objects.get(title='确认订单资料', decision='pending')
                self.client.force_login(buyer)
                self.assertNotContains(self.client.get(response.url), '转办单据')
                self.client.force_login(signer)
                self.client.post(reverse('internal_decide', args=[request.pk]), {'action': decision, 'opinion': '核对意见'})
                result = request.responses.get()
                self.client.force_login(buyer)
                for endpoint in (reverse('internal_detail', args=[result.pk]),
                                 reverse('department_message_detail', args=['procurement', result.pk])):
                    page = self.client.get(endpoint)
                    if decision == 'approved':
                        self.assertContains(page, self.doc('procurement'))
                    else:
                        self.assertNotContains(page, self.doc('procurement'))

    def test_engineer_creates_one_linked_test_plan_without_commercial_access(self):
        self.client.force_login(self.users['engineering'])
        plain = reverse('product_completion_create', args=[self.product.pk])
        url = plain + f'?customer_order={self.order.pk}'
        self.assertEqual(self.client.get(plain).status_code, 403)
        self.assertContains(self.client.get(url), '新建工程测试计划')
        payload = {'batch_name': '工程测试第一批', 'due_date': business_date().isoformat(), 'note': '记录测试报告',
                   'customer': 999, 'quantity': '1000'}
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 302)
        plan = self.order.completion_plans.get()
        self.assertEqual((plan.customer, plan.quantity, plan.product), (self.customer, 3, self.product))
        self.assertTrue(response.url.endswith('#tested'))
        self.assertEqual(self.client.post(url, payload).url, response.url)
        self.assertEqual(self.order.completion_plans.count(), 1)
        self.assertContains(self.client.get(self.doc('engineering')), '打开测试与报告')

    def test_finance_reconciles_only_posted_delivery_for_exact_order(self):
        self.client.force_login(self.users['finance'])
        self.assertContains(self.client.get(self.doc('finance')), '暂无正式发货记录')
        for number, reference in [('SH-EXACT', self.order.order_no), ('SH-SIMILAR', self.order.order_no + '2')]:
            delivery = m.OutboundOrder.objects.create(order_no=number, delivery_no=number, customer=self.customer,
                sales_order_no=reference, operator=self.users['business'], outbound_type=m.OutboundKind.SALE,
                received_amount=Decimal('12'))
            m.OutboundLine.objects.create(order=delivery, item=self.product, quantity=1, unit_price=Decimal('789'))
        page = self.client.get(self.doc('finance'))
        self.assertEqual((page.context['total'], page.context['received'], page.context['unpaid']), (789, 12, 777))
        self.assertContains(page, '登记实际收款')
        self.assertNotContains(page, 'SH-SIMILAR')
        self.client.force_login(self.users['shipping'])
        self.assertContains(self.client.get(self.doc('shipping')), 'SH-EXACT')
        self.assertNotContains(self.client.get(self.doc('shipping')), '789')
