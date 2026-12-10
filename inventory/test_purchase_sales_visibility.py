from contextlib import closing
from datetime import date
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from projects.models import DocType, Project, ProjectDocument
from . import models as m


@override_settings(DEPLOY_SITE_ID='factory')
class PurchaseSalesVisibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user(username='price-buyer', role='purchaser', department='采购部')
        cls.director = users.create_user(username='price-director', role='purchaser', position='director', department='市场部')
        cls.sales = users.create_user(username='price-sales', role='sales', department='业务部')
        cls.admin = users.create_user(username='price-admin', role='admin')
        cls.superuser = users.create_user(username='price-root', role='purchaser', is_staff=True, is_superuser=True)
        cls.day = date(2026, 2, 4)
        category = m.Category.objects.create(name='Price test')
        cls.item = m.Item.objects.create(category=category, code='VIS-RM', name='测试物料', purchase_price=Decimal('51.27'))
        cls.product = m.Item.objects.create(category=category, code='VIS-FG', name='测试成品', kind=m.ItemKind.FINISHED)
        m.BomLine.objects.create(product=cls.product, component=cls.item, quantity=1)
        supplier = m.Supplier.objects.create(name='测试供应商')
        customer = m.Customer.objects.create(name='测试客户')
        cls.project = Project.objects.create(code='VIS-PROJ', name='测试非标成品', contract_amount=Decimal('88761.83'))
        cls.purchase = m.PurchaseOrder.objects.create(order_no='VIS-PO', supplier=supplier, order_date=cls.day,
            operator=cls.admin, status=m.PurchaseStatus.APPROVED)
        cls.line = m.PurchaseLine.objects.create(order=cls.purchase, item=cls.item, product=cls.product,
            quantity=2, unit='件', unit_price=Decimal('62.81'))
        m.SupplierPayment.objects.create(purchase_order=cls.purchase, pay_date=cls.day, amount=Decimal('32.49'))
        cls.order = m.CustomerOrder.objects.create(order_no='VIS-SO', customer=customer, operator=cls.admin,
            order_date=cls.day, status=m.CustomerOrderStatus.FORMAL)
        m.CustomerOrderLine.objects.create(order=cls.order, product=cls.product, quantity=1, unit_price=Decimal('83621.94'))
        cls.delivery = m.OutboundOrder.objects.create(order_no='VIS-OUT', delivery_no='VIS-DEL', sales_order_no=cls.order.order_no,
            outbound_type=m.OutboundKind.SALE, customer=customer, outbound_date=cls.day, operator=cls.admin)
        m.OutboundLine.objects.create(order=cls.delivery, item=cls.product, quantity=1, unit_price=Decimal('94317.52'))
        cls.move = m.PurchaseMovement.objects.create(line=cls.line, quantity=1, event_date=cls.day,
            kind=m.PurchaseMovement.Kind.DIRECT, state=m.PurchaseMovement.State.POSTED, customer=customer,
            customer_order=cls.order, outbound=cls.delivery, sale_price=Decimal('94317.52'), actor=cls.admin)

    def workbook_cells(self, response):
        self.assertEqual(response.status_code, 200)
        with closing(response), BytesIO(b''.join(response.streaming_content) if response.streaming else response.content) as source:
            book = load_workbook(source, read_only=True, data_only=True)
            try:
                return [value for sheet in book for row in sheet.values for value in row]
            finally:
                book.close()

    def test_purchase_price_available_but_customer_amounts_do_not_leak(self):
        for buyer in (self.buyer, self.director):
            with self.subTest(buyer=buyer.username):
                self.client.force_login(buyer)
                self.assertTrue(buyer.can_view_purchase_price())
                self.assertFalse(buyer.can_view_sales_amount())
                self.assertFalse(buyer.can_view_project_amount(self.project))
                self.assertContains(self.client.get(reverse('item_price_history', args=[self.item.pk])), '51.27')
                purchase_url = reverse('purchase_detail', args=[self.purchase.pk])
                purchase = self.client.get(purchase_url)
                for amount in ('62.81', '32.49'):
                    self.assertContains(purchase, amount)
                self.assertNotContains(purchase, '94317.52')
                self.assertIn(62.81, self.workbook_cells(self.client.get(purchase_url, {'format': 'xlsx'})))
                for route, pk, secret in (
                    ('product_detail', self.product.pk, '94317.52'),
                    ('customer_order_detail', self.order.pk, '83621.94'),
                    ('delivery_detail', self.delivery.pk, '94317.52'),
                    ('project_detail', self.project.pk, '88761.83'),
                ):
                    self.assertNotContains(self.client.get(reverse(route, args=[pk])), secret)
                self.assertContains(self.client.get(reverse('purchase_shipments'), {'scope': 'all'}), '测试客户')
                for key, order_no, secret in (('orders', self.order.order_no, 83621.94),
                                               ('deliveries', self.delivery.delivery_no, 94317.52)):
                    endpoint = reverse('table_data', args=[key])
                    data = self.client.get(endpoint, {'q': order_no}).json()
                    self.assertNotIn('amount', [col['key'] for col in data['columns']])
                    self.assertIsNone(data['rows'][0]['lines'][0]['price'])
                    self.assertIsNone(data['rows'][0]['lines'][0]['amount'])
                    self.assertNotContains(self.client.get(endpoint, {'q': order_no, 'format': 'print'}), str(secret))
                    cells = self.workbook_cells(self.client.get(endpoint, {'q': order_no, 'format': 'xlsx'}))
                    self.assertNotIn('单价', cells)
                    self.assertNotIn(secret, cells)
                report = self.client.get(reverse('company_cashflow_report'), {'date': self.day.isoformat(), 'scope': 'day'})
                self.assertIn('采购入库额', report.context['headers'])
                self.assertNotIn('订单送货金额', report.context['headers'])
                self.assertNotContains(report, '94317.52')
                self.assertNotIn(94317.52, self.workbook_cells(self.client.get(reverse('annual_summary'), {'year': self.day.year, 'export': 'xlsx'})))
                for endpoint in (reverse('delivery_print', args=[self.delivery.pk]), reverse('delivery_export'),
                                 reverse('delivery_edit', args=[self.delivery.pk]), reverse('purchase_ship_confirm', args=[self.move.pk])):
                    self.assertEqual(self.client.get(endpoint).status_code, 403, endpoint)

    def test_admin_superuser_and_sales_keep_authorized_access(self):
        for user in (self.admin, self.superuser, self.sales):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertTrue(user.can_view_sales_amount())
                self.assertTrue(user.can_view_project_amount(self.project))
                self.assertContains(self.client.get(reverse('product_detail', args=[self.product.pk])), '94317.52')
                self.assertContains(self.client.get(reverse('delivery_print', args=[self.delivery.pk])), '94317.52')
                self.assertContains(self.client.get(reverse('customer_order_detail', args=[self.order.pk])), '83621.94')
                if user.is_admin_role:
                    self.assertContains(self.client.get(reverse('purchase_detail', args=[self.purchase.pk])), '62.81')

    def test_other_site_keeps_its_existing_director_permissions(self):
        with override_settings(DEPLOY_SITE_ID='legacy'):
            self.assertTrue(self.director.can_view_sales_amount())
            self.assertTrue(self.director.can_view_project_amount(self.project))

    def test_customer_and_supplier_attachments_have_separate_access(self):
        with TemporaryDirectory() as private, TemporaryDirectory() as media, override_settings(
            FINANCE_PRIVATE_ROOT=private, MEDIA_ROOT=media,
        ):
            supplier_file = m.PurchaseEvidence.objects.create(order=self.purchase, actor=self.admin,
                original_name='supplier-proof.txt', file=ContentFile(b'supplier', name='supplier-proof.txt'))
            customer_file = m.PurchaseEvidence.objects.create(order=self.purchase, movement=self.move, actor=self.admin,
                original_name='customer-proof.txt', file=ContentFile(b'94317.52', name='customer-proof.txt'))
            delivery_file = m.TableAttachment.objects.create(table='deliveries', object_id=self.delivery.pk, uploaded_by=self.admin,
                original_name='delivery-price.txt', file=ContentFile(b'94317.52', name='delivery-price.txt'))
            contract = ProjectDocument.objects.create(project=self.project, doc_type=DocType.SALES_CONTRACT, title='contract-price',
                file=ContentFile(b'88761.83', name='contract-price.txt'))
            detail_url = reverse('purchase_detail', args=[self.purchase.pk])
            doc_url = reverse('project_documents', args=[self.project.pk])
            self.client.force_login(self.director)
            self.assertContains(self.client.get(detail_url), supplier_file.original_name)
            self.assertNotContains(self.client.get(detail_url), customer_file.original_name)
            self.assertNotContains(self.client.get(reverse('delivery_detail', args=[self.delivery.pk])), customer_file.original_name)
            self.assertEqual(self.client.get(reverse('table_attachments', args=['deliveries', self.delivery.pk])).json()['files'], [])
            self.assertNotContains(self.client.get(doc_url), contract.title)
            blocked = [reverse('purchase_attachment_download', args=[customer_file.pk]),
                       reverse('table_attachment_download', args=[delivery_file.pk]), reverse('document_download', args=[contract.pk])]
            for url in blocked:
                self.assertEqual(self.client.get(url).status_code, 403, url)
            with closing(self.client.get(reverse('purchase_attachment_download', args=[supplier_file.pk]))) as response:
                self.assertEqual(b''.join(response.streaming_content), b'supplier')
            self.client.force_login(self.admin)
            self.assertContains(self.client.get(detail_url), customer_file.original_name)
            self.assertContains(self.client.get(doc_url), contract.title)
            for url in blocked:
                with closing(self.client.get(url)) as response:
                    self.assertEqual(response.status_code, 200, url)
                    self.assertIn(b'.', b''.join(response.streaming_content))
