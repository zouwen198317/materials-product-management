from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import InternalMessage
from . import models as m


class ShipmentNotificationTests(TestCase):
    day = date(2026, 12, 2)

    @classmethod
    def setUpTestData(cls):
        create = get_user_model().objects.create_user
        cls.sales = create(username='shipment-sales', role='sales')
        cls.owner = create(username='shipment-owner', role='sales')
        cls.finance = create(username='shipment-finance', role='finance')
        cls.buyer = create(username='shipment-buyer', role='purchaser')
        cls.admin = create(username='shipment-admin', role='admin')
        cls.customer = m.Customer.objects.create(name='发货核对客户')
        cls.item = m.Item.objects.create(code='SHIP-001', name='发货核对产品',
                                         category=m.Category.objects.create(name='发货核对分类'))
        cls.order = m.CustomerOrder.objects.create(order_no='SHIP-TEST', customer=cls.customer,
            operator=cls.owner, order_date=cls.day, status=m.CustomerOrderStatus.FORMAL)
        m.CustomerOrderLine.objects.create(order=cls.order, product=cls.item, quantity=5, unit_price=Decimal('123.45'))
        m.StockLedger._post(cls.item, Decimal('5'), m.LedgerType.ADJUST, operator=cls.admin)

    def setUp(self):
        self.client.force_login(self.sales)
        self.form = {'customer': self.customer.pk, 'sales_order_no': self.order.order_no,
                     'outbound_date': self.day.isoformat(), 'discount': '0.00',
                     'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0',
                     'lines-0-item': self.item.pk, 'lines-0-quantity': '2', 'lines-0-unit_price': '123.45'}
        response = self.client.post(reverse('delivery_create'), self.form)
        self.assertEqual(response.status_code, 302)
        self.shipment = m.OutboundOrder.objects.get(outbound_type=m.OutboundKind.SALE)

    def message(self, event):
        return InternalMessage.objects.filter(source_kind='delivery', source_id=self.shipment.pk,
                                              event_key__contains=f':{event}').get()

    def rows(self, **filters):
        response = self.client.get(reverse('table_data', args=['deliveries']), filters)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_post_notifies_related_people_and_finance_without_amount(self):
        notice = self.message('posted')
        self.assertEqual(set(notice.deliveries.values_list('recipient_id', 'department')), {
            (None, 'business'), (None, 'finance'), (self.sales.pk, ''), (self.owner.pk, ''), (self.finance.pk, ''),
        })
        self.assertIn(self.day.isoformat(), notice.body)
        self.assertNotIn('246.90', notice.body)
        self.client.force_login(self.finance)
        self.assertContains(self.client.get(reverse('department_messages', args=['finance'])), self.shipment.delivery_no)
        self.assertContains(self.client.get(reverse('internal_detail', args=[notice.pk])),
                            reverse('receipt_create', args=[self.shipment.pk]))
        page = self.client.get(reverse('delivery_list'))
        self.assertContains(page, '发货日期')
        self.assertContains(page, '回款进度')
        self.assertContains(page, '登记收款')
        self.assertNotContains(page, '新建发货单')
        self.assertEqual(self.client.get(reverse('delivery_create')).status_code, 403)

    def test_receipt_updates_list_print_and_exports_and_removal_restores_progress(self):
        self.client.force_login(self.finance)
        post = reverse('receipt_create', args=[self.shipment.pk])
        self.assertContains(self.client.post(post, {'receipt_date': self.day, 'amount': '999.00'}), '不能超收')
        self.assertFalse(InternalMessage.objects.filter(event_key__contains=':receipt_added').exists())
        self.assertEqual(self.client.post(post, {'receipt_date': self.day, 'amount': '123.45'}).status_code, 302)
        notice = self.message('receipt_added')
        self.assertTrue(notice.deliveries.filter(recipient=self.owner).exists())
        data = self.rows(**{'from': self.day.isoformat(), 'to': self.day.isoformat()})
        row = data['rows'][0]['values']
        self.assertEqual((row['received_amount'], row['unpaid_amount'], row['collection_progress']),
                         ('123.45', '123.45', '部分回款 · 50%'))
        self.assertEqual(data['totals']['unpaid_amount']['value'], '123.45')
        self.assertEqual(self.rows(**{'to': '2026-12-01'})['count'], 0)
        endpoint = reverse('table_data', args=['deliveries'])
        self.assertContains(self.client.get(endpoint, {'format': 'print'}), '部分回款 · 50%')
        book = load_workbook(BytesIO(self.client.get(endpoint, {'format': 'xlsx'}).content), read_only=True)
        self.assertIn('部分回款 · 50%', list(book['查询结果'].values)[1])
        book.close()
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(post).status_code, 403)
        buyer = self.rows()['rows'][0]
        for field in ('amount', 'received_amount', 'unpaid_amount', 'collection_progress'):
            self.assertNotIn(field, buyer['values'])
        self.assertFalse(buyer['lines'][0]['show_price'])
        self.client.force_login(self.admin)
        delete = reverse('receipt_delete', args=[self.shipment.receipts.get().pk])
        self.assertEqual(self.client.post(delete).status_code, 302)
        self.assertTrue(self.message('receipt_removed').deliveries.filter(department='finance').exists())
        self.assertEqual(self.rows()['rows'][0]['values']['collection_progress'], '未回款 · 0%')

    def test_noop_edit_has_no_notice_but_correction_and_void_do(self):
        url = reverse('delivery_edit', args=[self.shipment.pk])
        form = self.form | {'delivery_no': self.shipment.delivery_no, 'lines-INITIAL_FORMS': '1',
                            'lines-0-id': self.shipment.lines.get().pk}
        self.assertEqual(self.client.post(url, form).status_code, 302)
        self.assertFalse(InternalMessage.objects.filter(event_key__contains=':updated').exists())
        self.assertEqual(self.client.post(url, form | {'delivery_address': '更正后的地址'}).status_code, 302)
        self.assertIn('送货地址', self.message('updated').body)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse('delivery_delete', args=[self.shipment.pk])).status_code, 302)
        self.assertTrue(self.message('void').deliveries.filter(recipient=self.finance).exists())
        self.assertEqual(self.rows()['count'], 0)
        self.client.force_login(self.finance)
        for event in ('posted', 'void'):
            self.assertNotContains(self.client.get(reverse('internal_detail', args=[self.message(event).pk])), '转办单据')

    def test_generic_receipt_change_notifies_only_after_save(self):
        url = reverse('table_form', args=['receipts'])
        form = {'order': self.shipment.pk, 'receipt_date': self.day.isoformat(), 'amount': '50.00'}
        self.assertEqual(self.client.post(url, form).status_code, 200)
        receipt = self.shipment.receipts.get()
        edit = url + f'?id={receipt.pk}'
        self.assertEqual(self.client.post(edit, form).status_code, 200)
        self.assertFalse(InternalMessage.objects.filter(event_key__contains=':receipt_updated').exists())
        self.assertEqual(self.client.post(edit, form | {'amount': '246.90'}).status_code, 200)
        self.assertEqual(self.rows()['rows'][0]['values']['collection_progress'], '已结清 · 100%')
        self.assertTrue(self.message('receipt_updated').deliveries.filter(recipient=self.finance).exists())
