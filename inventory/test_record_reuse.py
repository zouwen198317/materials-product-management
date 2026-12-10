from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from . import models as m
from .record_reuse import SOURCES


class RecordReuseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='reuse-admin', role='admin', department='engineering')
        cls.engineer = users.create_user(username='reuse-engineer', role='engineer', department='engineering')
        cls.buyer = users.create_user(username='reuse-buyer', role='purchaser')
        raw = m.Category.objects.create(name='原料分类')
        finished = m.Category.objects.create(name='产品分类', kind=m.ItemKind.FINISHED)
        cls.item = m.Item.objects.create(code='RAW-A', name='原料样本', model_no='103-A', size_spec='60x60',
                                        unit='件', category=raw, purchase_price='12.34')
        cls.product = m.Item.objects.create(code='FG-A', name='产品样本', unit='件', category=finished,
                                           kind=m.ItemKind.FINISHED)
        cls.issue = m.OutboundOrder.objects.create(order_no='LL-A', operator=cls.admin, outbound_type=m.OutboundKind.PROJECT,
                                                  usage_note='重复领料事项')
        m.OutboundLine.objects.create(order=cls.issue, item=cls.item, quantity='2.500', unit_price='12.34')
        m.OutboundLine.objects.create(order=cls.issue, item=cls.item, quantity='1.500', unit_price='12.34', remark='第二行')

    def load(self, kind, **params):
        return self.client.get(reverse('record_reuse', args=[kind]), params)

    def test_search_and_load_use_explicit_source_types_and_fields(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.load('items', q='60x60').json()['results'][0]['id'], self.item.pk)
        self.assertEqual(self.load('products', id=self.item.pk).status_code, 404)
        self.assertEqual(self.load('items', id=self.product.pk).status_code, 404)
        fields = self.load('items', id=self.item.pk).json()['fields']
        self.assertEqual(fields['purchase_price'], '12.34')
        self.assertNotIn('code', fields)
        self.assertIn('category', fields)
        self.assertNotIn('category_id', fields)
        self.assertNotIn('purchase_price_date', fields)
        self.assertNotIn('is_active', fields)
        self.assertIn('no-store', self.load('items', id=self.item.pk)['Cache-Control'])
        self.assertEqual(self.load('ledger').status_code, 404)

    def test_raw_issue_reuse_filters_prices_and_transaction_fields(self):
        self.client.force_login(self.engineer)
        self.assertEqual(self.load('issues', q='103-A').json()['results'][0]['id'], self.issue.pk)
        payload = self.load('issues', id=self.issue.pk).json()
        self.assertEqual(payload['fields'], {'usage_note': '重复领料事项'})
        self.assertEqual(len(payload['lines']), 2)
        self.assertEqual(payload['lines'][0]['quantity'], '2.500')
        self.assertEqual(payload['lines'][0]['item'], str(self.item.pk))
        self.assertNotIn('item_id', payload['lines'][0])
        self.assertNotIn('unit_price', payload['lines'][0])
        self.assertNotIn('id', payload['lines'][0])
        self.assertEqual(self.load('deliveries', id=self.issue.pk).status_code, 403)
        self.assertNotIn('purchase_price', self.load('issue-raw', id=self.item.pk).json()['fields'])
        self.assertEqual(self.load('finance').status_code, 403)
        self.client.force_login(self.buyer)
        self.assertEqual(self.load('orders').status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.load('deliveries', id=self.issue.pk).status_code, 404)

    def test_search_configuration_and_create_only_entry_points(self):
        self.client.force_login(self.admin)
        for kind in SOURCES:
            with self.subTest(kind=kind):
                scope = {'engineering-tests': 'production', 'bom': str(self.product.pk),
                         'assemblies': str(self.product.pk), 'completion': str(self.product.pk),
                         'schedules': '1'}.get(kind, 'material')
                self.assertEqual(self.load(kind, q='样本', scope=scope).status_code, 200)
        for route in ('issue_create', 'delivery_create', 'inbound_create', 'purchase_create',
                      'customer_order_create', 'quotation_create', 'product_create', 'category_create', 'item_create'):
            with self.subTest(route=route):
                self.assertContains(self.client.get(reverse(route)), 'data-record-reuse=')
        form = reverse('table_form', args=['items'])
        self.assertEqual(self.client.get(form).json()['reuse'], reverse('record_reuse', args=['items']))
        self.assertIsNone(self.client.get(form, {'id': self.item.pk}).json()['reuse'])
