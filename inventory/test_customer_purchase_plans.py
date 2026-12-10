from datetime import date, datetime
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from . import models as m


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class CustomerPurchasePlanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.sales = users.create_user(username='plan-sales', role='sales', department='业务部')
        cls.buyer = users.create_user(username='plan-buyer', role='purchaser', department='采购部')
        cls.admin = users.create_user(username='plan-admin', role='admin')
        cls.customer = m.Customer.objects.create(code='C-P', name='客户甲')
        cls.other = m.Customer.objects.create(code='C-O', name='客户乙')
        fin = m.Category.objects.create(name='产品类别', kind=m.ItemKind.FINISHED)
        raw = m.Category.objects.create(name='原料类别', kind=m.ItemKind.PURCHASED)
        cls.product = m.Item.objects.create(name='示例产品', code='FIN-PLAN', kind=m.ItemKind.FINISHED, category=fin)
        cls.material = m.Item.objects.create(name='原料测试', code='RAW-PLAN', kind=m.ItemKind.PURCHASED, category=raw)
        cls.date = date(2026, 12, 3)
        cls.first = m.CustomerPurchasePlan.objects.create(reference='PLAN-A', customer=cls.customer, product=cls.product,
            quantity=10, expected_date=cls.date, customer_code='=EXT-01', legacy_code='0007',
            status=m.CustomerPurchasePlan.Status.CONFIRMED, created_at=datetime(2026, 11, 25, 10))
        cls.second = m.CustomerPurchasePlan.objects.create(reference='PLAN-B', customer=cls.customer, product=cls.product,
            quantity=7, expected_date=date(2026, 12, 4), customer_code='=EXT-01', legacy_code='0007', created_at=None)

    def setUp(self):
        self.client.force_login(self.sales)
        self.url = reverse('table_page', args=['customer-purchase-plans'])
        self.query = {'period': self.date.isoformat()}

    def order(self, label, plan=None, quantity=6, status=m.CustomerOrderStatus.FORMAL, **fields):
        order = m.CustomerOrder.objects.create(order_no=label, customer=self.customer, status=status, operator=self.sales)
        m.CustomerOrderLine.objects.create(order=order, product=self.product, purchase_plan=plan, quantity=quantity, **fields)
        return order

    def delivery(self, label, order, quantity, *, is_sample=False, customer=None, product=None):
        delivery = m.OutboundOrder.objects.create(order_no=label, outbound_type=m.OutboundKind.SALE,
            customer=customer or self.customer, operator=self.sales, sales_order_no=order.order_no, is_sample=is_sample)
        m.OutboundLine.objects.create(order=delivery, item=product or self.product, quantity=quantity)
        return delivery

    def test_grouping_and_actual_delivery_do_not_claim_another_plan(self):
        order = self.order('ORDER-A', self.first)
        self.delivery('DEL-1', order, 2)
        self.delivery('DEL-2', order, 1)
        self.delivery('SAMPLED', order, 5, is_sample=True)
        self.delivery('WRONG-CUSTOMER', order, 4, customer=self.other)
        self.delivery('WRONG-PRODUCT', order, 4, product=self.material)
        self.delivery('UNLINKED', self.order('ORDER-MATCHES-NAME'), 20)
        self.delivery('CANCELLED', self.order('ORDER-CANCELLED', self.first, status=m.CustomerOrderStatus.CANCELLED), 20)
        self.delivery('LINE-CANCELLED', self.order('LINE-CANCELLED', self.first, po_state=m.CustomerOrderLine.POState.CANCELLED), 20)
        self.order('ORDER-SAMPLE', self.first, status=m.CustomerOrderStatus.SAMPLE_SENT)
        supplier = m.Supplier.objects.create(name='原料供应商', code='PO-NO')
        purchase = m.PurchaseOrder.objects.create(order_no='PUR-A', supplier=supplier, operator=self.sales)
        purchase_line = m.PurchaseLine.objects.create(order=purchase, item=self.material, quantity=10, unit_price=1)
        for state in (m.PurchaseMovement.State.PENDING, m.PurchaseMovement.State.VOID):
            shipment = self.delivery(f'EXCLUDED-{state}', order, 5)
            m.PurchaseMovement.objects.create(line=purchase_line, kind=m.PurchaseMovement.Kind.DIRECT,
                state=state, quantity=5, event_date=self.date, actor=self.sales, outbound=shipment)
        response = self.client.get(self.url, self.query)
        self.assertContains(response, '周产品计划')
        rows = response.context['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['quantity'], rows[0]['ordered'], rows[0]['pending']), (17, 6, 14))
        self.assertEqual(rows[0]['days'][self.second.expected_date], 7)
        response = self.client.get(self.url, {**self.query, 'plan': self.second.pk})
        self.assertEqual(response.context['selected'].pending, 7)
        self.assertEqual(response.context['selected'].ordered, 0)

    def test_period_and_creation_filters_export_and_print(self):
        m.CustomerPurchasePlan.objects.create(reference='LATER-PLAN', customer=self.other, product=self.product,
            expected_date=date(2026, 12, 28), quantity=3, customer_code='SOME-OTHER', legacy_code='ZZ')
        response = self.client.get(self.url, {**self.query, 'view': 'month'})
        self.assertEqual(len(response.context['days']), 31)
        self.assertEqual(len(response.context['rows']), 2)
        filters = {**self.query, 'code': '=EXT', 'legacy': '0007', 'start': '2026-11-25', 'end': '2026-11-25'}
        response = self.client.get(self.url, {**filters, 'format': 'xlsx'})
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(b''.join(response.streaming_content)))
        self.assertEqual(workbook.active['D2'].value, '=EXT-01')
        self.assertEqual(workbook.active['D2'].data_type, 's')
        self.assertEqual(workbook.active['E2'].value, '0007')
        self.assertEqual(workbook.active['I2'].value, 10)
        self.assertEqual(workbook['客户计划明细'].max_row, 2)
        workbook.close()
        printable = self.client.get(self.url, {**filters, 'format': 'print'})
        self.assertContains(printable, 'PLAN-A')
        self.assertNotContains(printable, 'PLAN-B')
        self.assertContains(self.client.get(self.url, {**self.query, 'plan': self.second.pk}), '历史记录未登记')

    def test_plan_permissions_and_product_boundary(self):
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url + f'?plan={self.first.pk}', {'action': 'view'}).status_code, 403)
        self.client.force_login(self.sales)
        new_url = self.url + '?edit=new'
        data = {'reference': 'NEW-PLAN', 'customer': self.customer.pk, 'product': self.material.pk,
            'expected_date': self.date, 'quantity': 4, 'status': 'forecast', 'customer_code': 'VALUE-A'}
        rejected = self.client.post(new_url, data)
        self.assertEqual(rejected.status_code, 200)
        self.assertTrue(rejected.context['editor'].errors.get('product'))
        self.assertContains(rejected, 'VALUE-A')
        self.assertEqual(self.client.post(new_url, {**data, 'product': self.product.pk}).status_code, 302)
        self.assertIsNotNone(m.CustomerPurchasePlan.objects.get(reference='NEW-PLAN').created_at)
        self.assertEqual(self.client.post(self.url + f'?plan={self.first.pk}', {'action': 'view'}).status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual(self.first.viewed_by, self.sales)
        self.assertEqual(self.client.post(self.url + f'?plan={self.first.pk}', {'action': 'delete'}).status_code, 403)

    def test_convert_explicit_source_and_protect_plan_identity(self):
        url = reverse('customer_order_create') + f'?plan={self.first.pk}'
        self.assertContains(self.client.get(url), '采购计划转正式订单')
        data = {'customer': self.customer.pk, 'status': 'formal', 'order_date': self.date.isoformat(),
            'delivery_due_date': self.date.isoformat(), 'source_no': self.first.reference,
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0', 'lines-0-product': self.product.pk,
            'lines-0-quantity': '10', 'lines-0-customer_item_code': self.first.customer_code,
            'lines-0-legacy_item_code': self.first.legacy_code, 'lines-0-requested_arrival': self.date.isoformat()}
        self.assertEqual(self.client.post(url, {**data, 'customer': self.other.pk}).status_code, 200)
        self.assertEqual(m.CustomerOrder.objects.count(), 0)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        line = m.CustomerOrderLine.objects.get()
        self.assertEqual((line.purchase_plan_id, line.quantity), (self.first.pk, 10))
        self.assertEqual(line.customer_item_code, self.first.customer_code)
        self.assertEqual(m.StockLedger.objects.count(), 0)
        detail = reverse('customer_order_detail', args=[line.order_id])
        self.assertContains(self.client.get(detail), '来源客户采购计划')
        invalid_stage = self.client.post(detail, {'status': m.CustomerOrderStatus.SAMPLING})
        self.assertContains(invalid_stage, '不能改为报价或打样阶段')
        altered = self.client.post(detail, {**data, 'customer': self.other.pk, 'action': 'save_lines',
            'lines-INITIAL_FORMS': '1', 'lines-0-id': line.pk})
        self.assertContains(altered, '不能更换客户')
        closed = self.client.post(self.url + f'?edit={self.first.pk}', {'reference': self.first.reference,
            'customer': self.other.pk, 'product': self.product.pk, 'quantity': 10, 'status': 'closed', 'expected_date': self.date})
        self.assertContains(closed, '不能更换计划的客户或产品')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.url + f'?plan={self.first.pk}', {'action': 'delete'}).status_code, 302)
        self.assertTrue(m.CustomerPurchasePlan.objects.filter(pk=self.first.pk).exists())
