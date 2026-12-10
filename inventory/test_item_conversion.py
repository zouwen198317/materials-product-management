from datetime import date
from decimal import Decimal
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from . import models as m


@skipUnless(getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory', 'Factory only')
class ItemConversionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='conversion-admin', role='admin')
        cls.buyer = users.create_user(username='conversion-buyer', role='purchaser')
        cls.sales = users.create_user(username='conversion-sales', role='sales')
        cls.raw = m.Category.objects.create(name='原料分类')
        cls.finished = m.Category.objects.create(name='产品分类', kind=m.ItemKind.FINISHED)
        cls.item = m.Item.objects.create(code='CLASS-1', name='转类测试原料', category=cls.raw,
                                        purchase_price=Decimal('9.50'), min_stock=12, unit='片')
        m.Item.objects.create(code='CLASS-10', name='不同编码的产品',
                              kind=m.ItemKind.FINISHED, category=cls.finished)

    def setUp(self):
        self.client.force_login(self.admin)
        self.convert = reverse('item_convert', args=[self.item.pk, m.ItemKind.PURCHASED])
        self.reverse_convert = reverse('item_convert', args=[self.item.pk, m.ItemKind.FINISHED])

    def submit(self, *, category=None, url=None, version=None):
        return self.client.post(url or self.convert, {
            'category': category or self.finished.pk,
            'reason': '原档案分类填错',
            'version': self.item.updated_at.isoformat() if version is None else version,
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def assert_conversion_error(self, response, message, status):
        self.assertEqual(response.status_code, status)
        self.assertIn(message, response.json()['html'])

    def test_bidirectional_conversion_preserves_record_and_price_history(self):
        history = m.ItemPriceHistory.objects.create(item=self.item, unit_price=Decimal('9.50'),
                                                   effective_date=date(2026, 12, 2))
        self.assertContains(self.client.get(reverse('dashboard')), '转为产品')
        self.assertContains(self.client.get(self.convert), '确认转为产品')
        self.assertEqual(self.item.kind, m.ItemKind.PURCHASED)

        response = self.submit()
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual((self.item.kind, self.item.category_id), (m.ItemKind.FINISHED, self.finished.pk))
        product_list = self.client.get(response.json()['url'])
        self.assertContains(product_list, self.item.name)
        self.assertContains(product_list, '转为原料')
        self.assertNotContains(product_list, '不同编码的产品')
        self.assertNotContains(self.client.get(reverse('dashboard')), self.item.name)
        event = m.TableOperationAudit.objects.get(action='更正档案类型', object_id=str(self.item.pk))
        self.assertEqual(event.actor, self.admin.username)
        self.assertEqual((event.details['before_kind'], event.details['after_kind']), ('原料', '产品'))
        self.assertEqual(event.details['reason'], '原档案分类填错')
        self.assertEqual(self.submit().status_code, 409)

        response = self.submit(category=self.raw.pk, url=self.reverse_convert)
        self.assertEqual(response.status_code, 200)
        self.assertContains(self.client.get(response.json()['url']), self.item.name)
        self.assertNotContains(self.client.get(reverse('product_list')), self.item.name)
        self.item.refresh_from_db()
        self.assertEqual((self.item.kind, self.item.category_id), (m.ItemKind.PURCHASED, self.raw.pk))
        self.assertEqual((self.item.code, self.item.unit, self.item.purchase_price, self.item.min_stock),
                         ('CLASS-1', '片', Decimal('9.50'), 12))
        self.assertTrue(m.ItemPriceHistory.objects.filter(pk=history.pk, item=self.item).exists())
        self.assertFalse(self.item.ledger.exists())

    def test_rejects_wrong_category_and_stale_snapshot(self):
        self.assert_conversion_error(self.submit(category=self.raw.pk), '目标档案类型下的分类', 400)
        old_version = self.item.updated_at.isoformat()
        self.item.note = '其他管理员刚修改'
        self.item.save()
        self.assert_conversion_error(self.submit(version=old_version), '档案已变化', 400)
        self.item.refresh_from_db()
        self.assertEqual((self.item.kind, self.item.note), (m.ItemKind.PURCHASED, '其他管理员刚修改'))

    def test_only_admin_sees_and_can_use_the_action(self):
        for account in (self.buyer, self.sales):
            with self.subTest(account=account.username):
                self.client.force_login(account)
                self.assertNotContains(self.client.get(reverse('dashboard')), self.convert)
                self.assertNotContains(self.client.get(reverse('product_list')), '转为原料')
                self.assertEqual(self.client.get(self.convert).status_code, 403)
                self.assertEqual(self.submit().status_code, 403)
        self.item.refresh_from_db()
        self.assertEqual(self.item.kind, m.ItemKind.PURCHASED)

    def test_existing_business_records_block_conversion_and_stay_intact(self):
        supplier = m.Supplier.objects.create(code='CON-SUP', name='测试供应商')
        order = m.PurchaseOrder.objects.create(order_no='CON-PUR', supplier=supplier, operator=self.admin,
                                               status=m.PurchaseStatus.PENDING)
        line = m.PurchaseLine.objects.create(order=order, item=self.item, quantity=7, unit='片', unit_price=9)
        self.assertContains(self.client.get(self.convert), '采购明细')
        self.assert_conversion_error(self.submit(), '采购明细', 409)
        self.item.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((self.item.kind, line.item_id, line.quantity), (m.ItemKind.PURCHASED, self.item.pk, 7))
        product = m.Item.objects.get(code='CLASS-10')
        bom = m.BomLine.objects.create(product=product, component=self.item, quantity=1)
        endpoint = reverse('item_convert', args=[product.pk, m.ItemKind.FINISHED])
        self.assert_conversion_error(self.submit(url=endpoint, category=self.raw.pk,
                                                 version=product.updated_at.isoformat()), '产品配方', 409)
        self.assertTrue(m.BomLine.objects.filter(pk=bom.pk, product=product).exists())

    def test_archive_with_stock_or_attachments_cannot_move(self):
        m.StockLedger._post(item=self.item, change_qty=Decimal('2'), ledger_type=m.LedgerType.ADJUST,
                            operator=self.admin)
        m.TableAttachment.objects.create(table='items', object_id=self.item.pk, uploaded_by=self.admin,
                                         file='unused.txt', original_name='unused.txt')
        reply = self.submit()
        self.assert_conversion_error(reply, '库存流水', 409)
        self.assert_conversion_error(reply, '档案附件', 409)
        self.assertEqual(self.item.current_stock, 2)

    def test_conversion_requires_csrf(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.admin)
        self.assertEqual(browser.post(self.convert, {'category': self.finished.pk}).status_code, 403)
