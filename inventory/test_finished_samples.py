from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from accounts.departments import DEPARTMENT_LABELS
from accounts.models import InternalMessage, Role, User

from . import models as m
from .production_workflow import business_date


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class FinishedSampleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.warehouse = User.objects.create_user('sample-test-warehouse', role=Role.ENGINEER, department='仓库部')
        cls.sales = User.objects.create_user('sample-test-sales', role=Role.SALES, department='业务部')
        cls.engineer = User.objects.create_user('sample-test-engineer', role=Role.ENGINEER, department='工程部')
        cls.admin = User.objects.create_user('sample-test-admin', role=Role.ADMIN)
        cls.product = m.Item.objects.create(code='SAMPLE-T-P', name='样品领用测试成品', unit='台', kind=m.ItemKind.FINISHED,
            category=m.Category.objects.create(name='样品测试成品类', kind=m.ItemKind.FINISHED))
        cls.raw = m.Item.objects.create(code='SAMPLE-T-R', name='样品测试原料',
            category=m.Category.objects.create(name='样品测试原料类'))
        m.StockLedger._post(cls.product, Decimal('10'), m.LedgerType.PRODUCTION_IN, operator=cls.warehouse)
        customer = m.Customer.objects.create(code='SAMPLE-T-C', name='样品测试客户')
        cls.order = m.CustomerOrder.objects.create(customer=customer, order_no='SAMPLE-T-ORDER', operator=cls.sales,
            status=m.CustomerOrderStatus.FORMAL)
        schedule = m.ProductionSchedule.objects.create(order_no='SAMPLE-T-SCH', customer_order=cls.order,
            product=cls.product, quantity=7, due_date=business_date(), delivery_date=business_date(), created_by=cls.warehouse)
        cls.batch = m.FinishedBatch.objects.create(batch_no='SAMPLE-T-B', schedule=schedule, product=cls.product,
            customer=customer, product_name=cls.product.name, product_code=cls.product.code, unit=cls.product.unit,
            quantity=7, remaining=7, production_date=business_date(), delivery_date=business_date(), received_by=cls.warehouse)

    def payload(self, **kwargs):
        return {'key': uuid4(), 'department': 'business', 'product': self.product.pk, 'quantity': '2',
                'purpose': '展会展示'} | kwargs

    def test_all_departments_can_apply_and_no_unassigned_access(self):
        url = reverse('finished_sample_list')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('all_modules')), f'href="{url}"', count=2)
        for code, name in DEPARTMENT_LABELS.items():
            with self.subTest(department=code):
                actor = User.objects.create_user(f'sample-{code}', role=Role.VIEWER, department=name)
                self.client.force_login(actor)
                self.assertContains(self.client.get(reverse('department_workspace', args=[code])), f'href="{url}"', count=2)
                page = self.client.get(url)
                self.assertContains(page, '可领 3 台')
                self.assertNotContains(page, self.raw.code)
                result = self.client.post(url, self.payload(department='invalid'))
                self.assertEqual(result.status_code, 302)
                doc = m.FinishedSampleRequest.objects.get(applicant=actor)
                self.assertEqual(doc.department, code)
        self.client.force_login(User.objects.create_user('sample-unassigned', role=Role.VIEWER))
        self.assertEqual(self.client.post(url, self.payload()).status_code, 403)
        self.assertEqual(self.product.current_stock, 10)

    def test_approval_issue_return_permissions_stock_and_reporting(self):
        listing = reverse('finished_sample_list')
        self.client.force_login(self.sales)
        self.assertContains(self.client.post(listing, self.payload(product=self.raw.pk)), '不能领用原料')
        data = self.payload()
        detail = self.client.post(listing, data).url
        self.assertEqual(self.client.post(listing, data).url, detail)
        doc = m.FinishedSampleRequest.objects.get(key=data['key'])
        self.assertContains(self.client.get(listing, {'q': doc.number, 'status': 'pending', 'format': 'print'}), '展会展示')
        excel = self.client.get(listing, {'q': doc.number, 'format': 'xlsx'})
        self.assertEqual(excel.status_code, 200)
        workbook = load_workbook(BytesIO(excel.content), read_only=True)
        self.assertEqual(list(workbook.active.values)[1][0], doc.number)
        workbook.close()
        self.assertEqual(self.client.post(detail, {'action': 'approve'}).status_code, 403)
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.client.force_login(self.warehouse)
        notice = InternalMessage.objects.get(event_key=f'finished_sample:{doc.pk}:requested')
        self.assertContains(self.client.get(reverse('department_messages', args=['warehouse'])), detail)
        self.assertEqual(self.client.post(detail, {'action': 'issue'}).status_code, 403)
        self.assertEqual(self.client.post(detail, {'action': 'approve', 'note': '通过'}).status_code, 302)
        self.assertTrue(notice.deliveries.get(department='warehouse').handled)
        self.assertEqual(self.product.current_stock, 10)
        self.assertEqual(self.client.post(detail, {'action': 'issue'}).status_code, 302)
        self.assertEqual(self.client.post(detail, {'action': 'issue'}).status_code, 403)
        self.assertEqual(self.product.current_stock, 8)
        self.assertEqual(list(self.product.ledger.filter(ref_id=doc.pk, ref_type='finished_sample')
                              .values_list('ledger_type', flat=True)), [m.LedgerType.SAMPLE_ISSUE])
        stock = self.client.get(reverse('table_data', args=['stock']), {'kind': 'finished', 'q': self.product.code}).json()
        self.assertEqual(Decimal(stock['rows'][0]['values']['sample_net']), -2)
        self.assertEqual(self.client.post(detail, {'action': 'return'}).status_code, 200)
        self.assertEqual(self.client.post(detail, {'action': 'return', 'note': '已核对完整归还'}).status_code, 302)
        self.assertEqual(self.client.post(detail, {'action': 'return', 'note': '重复归还'}).status_code, 403)
        self.assertEqual(self.product.current_stock, 10)
        self.batch.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.batch.remaining, 7)
        self.assertEqual(self.order.status, m.CustomerOrderStatus.FORMAL)
        self.assertFalse(m.OutboundOrder.objects.filter(operator=self.warehouse).exists())

    def test_reserved_stock_and_approved_withdrawal(self):
        self.client.force_login(self.sales)
        listing = reverse('finished_sample_list')
        detail = self.client.post(listing, self.payload(quantity='4')).url
        self.client.force_login(self.warehouse)
        self.assertEqual(self.client.post(detail, {'action': 'approve'}).status_code, 302)
        self.assertContains(self.client.post(detail, {'action': 'issue'}), '客户订单预留批次不可领用')
        self.assertEqual(self.product.current_stock, 10)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.post(detail, {'action': 'cancel'}).status_code, 302)
        self.assertContains(self.client.get(detail), '已撤回')
