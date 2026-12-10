from datetime import date
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from . import models as m


@override_settings(DEPLOY_SITE_ID='factory')
class ProductShippingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.sales = users.create_user(username='shipping-sales', role='sales', department='业务部')
        cls.admin = users.create_user(username='shipping-admin', role='admin')
        cls.buyer = users.create_user(username='shipping-buyer', role='purchaser', department='采购部')
        category = m.Category.objects.create(name='分类')
        cls.raw = m.Item.objects.create(code='SHIP-RAW', name='独立原材料', category=category)
        cls.product = m.Item.objects.create(code='SHIP-FG', name='独立成品', category=category, kind=m.ItemKind.FINISHED)
        cls.other = m.Item.objects.create(code='SHIP-OTHER', name='样品对应成品', category=category, kind=m.ItemKind.FINISHED)
        m.BomLine.objects.create(product=cls.product, component=cls.raw, quantity=2)
        cls.customer = m.Customer.objects.create(code='SHIP-C', name='出货测试客户')
        cls.order = m.CustomerOrder.objects.create(order_no='SHIP-ORDER', status=m.CustomerOrderStatus.FORMAL,
                                                     customer=cls.customer, operator=cls.sales)
        for quantity in (3, 2):
            m.CustomerOrderLine.objects.create(order=cls.order, product=cls.product, quantity=quantity)

    def ship(self, number, product, quantity, customer_order=None):
        delivery = m.OutboundOrder.objects.create(order_no=number, delivery_no=number, customer=self.customer,
            operator=self.sales, outbound_type=m.OutboundKind.SALE, sales_order_no=customer_order.order_no if customer_order else '')
        m.OutboundLine.objects.create(order=delivery, item=product, quantity=quantity)
        return delivery

    def test_material_and_product_catalogs_and_write_paths_do_not_mix(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('table_data', args=['items'])).json()
        self.assertEqual([row['id'] for row in resp['rows']], [self.raw.pk])
        self.assertContains(self.client.get(reverse('product_list')), '独立成品')
        self.assertNotContains(self.client.get(reverse('product_list')), '独立原材料')
        self.assertContains(self.client.get(reverse('product_detail', args=[self.product.pk])), '独立原材料')
        self.assertEqual(self.client.get(reverse('item_edit', args=[self.product.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('table_form', args=['items']), {'kind': 'finished'}).status_code, 403)
        book = Workbook()
        book.active.append(['编码', '名称', '分类', '规格', '品牌', '单位', '库存', '安全库存', '参数'])
        book.active.append([self.product.code, '错误地导入成物料', '分类', '', '', '个', '', '', ''])
        stream = BytesIO()
        book.save(stream)
        upload = SimpleUploadedFile('物料.xlsx', stream.getvalue())
        self.assertEqual(self.client.post(reverse('import_items'), {'file': upload}).status_code, 302)
        self.product.refresh_from_db()
        self.assertEqual(self.product.name, '独立成品')
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse('product_edit', args=[self.product.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('product_detail', args=[self.product.pk])).status_code, 403)

    def test_shipment_filter_counts_order_lines_and_excludes_sample_and_void(self):
        self.client.force_login(self.sales)
        url = reverse('product_list')
        query = {'q': self.product.code}

        def labels():
            return [label for label, _ in self.client.get(url, query).context['rows'][0]['shipping']]

        self.assertEqual(labels(), ['待出货'])
        self.ship('SHIP-OUT-1', self.product, 2, self.order)
        self.assertEqual(labels(), ['待出货', '已出货'])
        remainder = self.ship('SHIP-OUT-2', self.product, 3, self.order)
        self.assertEqual(labels(), ['已出货'])
        self.assertEqual(self.client.get(url, query | {'shipping': 'pending'}).context['rows'], [])
        excel = self.client.get(url, {'shipping': 'shipped', 'format': 'xlsx'})
        book = load_workbook(BytesIO(excel.content), read_only=True)
        self.assertEqual([row[0] for row in list(book['产品列表'].values)[1:]], [self.product.code])
        self.assertEqual(book['产品列表']['G2'].value, '已出货')
        remainder.delete()
        self.assertEqual(labels(), ['待出货', '已出货'])
        sample = self.ship('SHIP-SAMPLE', self.other, 1)
        m.ProductCompletionPlan.objects.create(product=self.other, customer=self.customer, delivery=sample,
            batch_name='单独送样', purpose=m.ProductCompletionPlan.Purpose.SAMPLE, quantity=1, due_date=date(2026, 12, 10))
        sample_product = self.client.get(url, {'q': self.other.code}).context['rows'][0]
        self.assertEqual(sample_product['shipping'], [('未安排正式出货', '')])
        self.assertContains(self.client.get(reverse('product_detail', args=[self.other.pk])), '已送样')

    def test_completion_batch_shows_partial_then_pending_on_void(self):
        self.client.force_login(self.sales)
        shipped = self.ship('SHIP-PLAN', self.other, 2)
        plan = m.ProductCompletionPlan.objects.create(product=self.other, customer=self.customer, delivery=shipped,
            batch_name='独立交付批次', quantity=5, due_date=date(2026, 12, 10))
        url = reverse('product_completion_detail', args=[self.other.pk, plan.pk])
        self.assertEqual(self.client.get(url).context['shipping_label'], '部分已出货')
        shipped.delete()
        self.assertEqual(self.client.get(url).context['shipping_label'], '待出货')

    def test_single_formal_batch_tracks_all_shipments_linked_to_order(self):
        self.client.force_login(self.sales)
        plan = m.ProductCompletionPlan.objects.create(product=self.product, customer=self.customer, order=self.order,
            batch_name='只关联订单', quantity=5, due_date=date(2026, 12, 10))
        url = reverse('product_completion_detail', args=[self.product.pk, plan.pk])
        self.ship('SHIP-BATCH-1', self.product, 2, self.order)
        self.assertEqual(self.client.get(url).context['shipping_label'], '部分已出货')
        self.ship('SHIP-BATCH-2', self.product, 3, self.order)
        self.assertEqual(self.client.get(url).context['shipping_label'], '已出货')
        self.assertEqual(self.client.get(reverse('product_list'), {'shipping': 'pending'}).context['rows'], [])
