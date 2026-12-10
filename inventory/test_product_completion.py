from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from . import models as m
from .views import _today


class ProductCompletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='completion-admin', role='admin')
        cls.sales = users.create_user(username='completion-sales', role='sales', department='业务部')
        cls.buyer = users.create_user(username='completion-buyer', role='purchaser', department='采购部', position='director')
        cls.production = users.create_user(username='completion-prod', role='engineer', department='生产部')
        cls.engineer = users.create_user(username='completion-eng', role='engineer', department='工程部')
        cls.viewer = users.create_user(username='completion-viewer', role='viewer', department='业务部')
        cls.finance = users.create_user(username='completion-finance', role='finance', department='财务部')
        category = m.Category.objects.create(name='完成计划测试类目')
        cls.product = m.Item.objects.create(code='JBR-COMP-FG', name='完成计划测试成品', kind=m.ItemKind.FINISHED, category=category)
        cls.material = m.Item.objects.create(code='JBR-COMP-MAT', name='完成计划测试原料', category=category, purchase_price=Decimal('9723.41'))
        cls.other_product = m.Item.objects.create(code='JBR-COMP-ALT', name='其他成品', kind=m.ItemKind.FINISHED, category=category)
        m.BomLine.objects.create(product=cls.product, component=cls.material, quantity=Decimal('2.5'))
        m.StockLedger._post(cls.material, Decimal('7'), m.LedgerType.ADJUST, operator=cls.admin)
        cls.customer = m.Customer.objects.create(code='JBR-COMP-C1', name='完成计划客户甲')
        cls.other_customer = m.Customer.objects.create(code='JBR-COMP-C2', name='完成计划客户乙')
        cls.order = m.CustomerOrder.objects.create(order_no='JBR-COMP-SO', customer=cls.customer, operator=cls.sales)
        m.CustomerOrderLine.objects.create(order=cls.order, product=cls.product, quantity=12, unit_price=Decimal('12937.61'))
        cls.delivery = m.OutboundOrder.objects.create(order_no='JBR-COMP-OUT', delivery_no='JBR-COMP-DLV', customer=cls.customer,
            operator=cls.sales, outbound_type=m.OutboundKind.SALE, sales_order_no=cls.order.order_no)
        m.OutboundLine.objects.create(order=cls.delivery, item=cls.product, quantity=4, unit_price=Decimal('12937.61'))
        cls.due = _today() + timedelta(days=5)

    def create_data(self, **changes):
        return {'batch_name': '完成计划测试第1批', 'customer': self.customer.pk, 'purpose': 'formal', 'quantity': '4',
                'due_date': self.due.isoformat(), 'order': self.order.pk, 'delivery': self.delivery.pk, **changes}

    def create_plan(self, **changes):
        self.client.force_login(self.sales)
        url = reverse('product_completion_create', args=[self.product.pk])
        response = self.client.post(url, self.create_data(**changes))
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None))
        return m.ProductCompletionPlan.objects.get(product=self.product, batch_name=changes.get('batch_name', '完成计划测试第1批'))

    def plan_url(self, plan):
        return reverse('product_completion_detail', args=[self.product.pk, plan.pk])

    def mark(self, plan, actor, stage, *, checked=True, upload=None, note=''):
        self.client.force_login(actor)
        data = {'action': stage, f'{stage}-note': note}
        if checked:
            data[f'{stage}-checked'] = 'on'
        if upload:
            data[f'{stage}-attachment'] = upload
        return self.client.post(self.plan_url(plan), data)

    def test_product_page_lists_customers_and_due_dates_without_exposing_prices_in_plan(self):
        first = self.create_plan(delivery='')
        second = self.create_plan(batch_name='完成计划测试送样', customer=self.other_customer.pk, order='', delivery='', purpose='sample',
                                  due_date=(self.due + timedelta(days=5)).isoformat())
        for user in (self.buyer, self.production, self.engineer, self.viewer, self.finance):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(reverse('product_list'), {'q': self.customer.name})
                self.assertContains(response, self.customer.name)
                self.assertContains(response, self.due.isoformat())
                self.assertContains(response, self.plan_url(first))
                detail = self.client.get(reverse('product_detail', args=[self.product.pk]))
                self.assertContains(detail, self.plan_url(second))
                self.assertContains(detail, self.other_customer.name)
                plan = self.client.get(self.plan_url(first))
                self.assertContains(plan, '缺 3')
                self.assertNotContains(plan, '12937.61')
                self.assertNotContains(plan, '9723.41')
        m.StockLedger._post(self.material, Decimal('3'), m.LedgerType.ADJUST, operator=self.admin)
        self.assertContains(self.client.get(self.plan_url(first)), '当前库存够用')

    def test_create_and_relationship_validation(self):
        url = reverse('product_completion_create', args=[self.product.pk])
        for user in (self.viewer, self.buyer, self.production, self.engineer):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url, self.create_data()).status_code, 403)
        self.client.force_login(self.sales)
        self.assertContains(self.client.post(url, self.create_data(customer=self.other_customer.pk)), '订单客户必须与计划客户一致')
        wrong_product_url = reverse('product_completion_create', args=[self.other_product.pk])
        response = self.client.post(wrong_product_url, self.create_data())
        self.assertIn('order', response.context['form'].errors)
        self.assertIn('delivery', response.context['form'].errors)
        self.assertFalse(m.ProductCompletionPlan.objects.filter(product__in=(self.product, self.other_product)).exists())

    def test_department_handoff_cancellation_and_print(self):
        plan = self.create_plan()
        s = m.CompletionStage
        stock_before = self.material.current_stock
        self.assertEqual(self.mark(plan, self.sales, s.SCHEDULED).status_code, 403)
        self.assertEqual(self.mark(plan, self.viewer, s.BUSINESS_RECEIVED).status_code, 403)
        self.assertContains(self.mark(plan, self.sales, s.BUSINESS_RECEIVED), '请先确认')
        steps = ((self.buyer, s.NEED_PURCHASE), (self.buyer, s.ORDERED), (self.buyer, s.STOCK_READY),
                 (self.production, s.SCHEDULED), (self.production, s.PRODUCED), (self.engineer, s.TESTED),
                 (self.sales, s.BUSINESS_RECEIVED), (self.sales, s.DELIVERY_READY), (self.sales, s.CUSTOMER_SIGNED))
        for user, stage in steps:
            self.assertEqual(self.mark(plan, user, stage).status_code, 302)
            checkpoint = plan.checks.get(stage=stage)
            self.assertTrue(checkpoint.checked)
            self.assertEqual(checkpoint.event_date, _today())
            self.assertEqual(checkpoint.updated_by, user)
        self.assertEqual(self.material.current_stock, stock_before)
        self.assertContains(self.mark(plan, self.production, s.PRODUCED, checked=False), '请先取消')
        self.assertContains(self.client.get(self.plan_url(plan) + '?format=print'), '客户已回签')
        self.assertNotContains(self.client.get(self.plan_url(plan) + '?format=print'), '保存节点')
        self.client.force_login(self.sales)
        self.assertEqual(self.client.post(self.plan_url(plan), {'action': 'cancel'}).status_code, 302)
        plan.refresh_from_db()
        self.assertFalse(plan.cancelled)
        self.assertEqual(self.mark(plan, self.sales, s.CUSTOMER_SIGNED, checked=False).status_code, 302)
        self.assertEqual(self.client.post(self.plan_url(plan), {'action': 'cancel'}).status_code, 302)
        plan.refresh_from_db()
        self.assertTrue(plan.cancelled)
        self.assertEqual(self.mark(plan, self.production, s.PRODUCED).status_code, 403)

    def test_engineering_testing_list_tracks_existing_plan_nodes_and_protects_commercial_data(self):
        with TemporaryDirectory() as path, override_settings(PRODUCT_PLAN_FILE_ROOT=path):
            plan = self.create_plan()
            self.create_plan(batch_name='已取消测试批次')
            m.ProductCompletionPlan.objects.filter(batch_name='已取消测试批次').update(cancelled=True)
            s = m.CompletionStage
            url = reverse('product_test_list')
            self.client.force_login(self.engineer)
            pending = self.client.get(url, {'status': 'pending', 'q': plan.product.code})
            self.assertContains(pending, self.plan_url(plan) + '#tested')
            self.assertNotContains(pending, '已取消测试批次')
            self.assertNotContains(pending, '12937.61')
            self.assertEqual(self.client.post(self.plan_url(plan), {'action': 'header'}).status_code, 403)
            self.assertEqual(self.mark(plan, self.engineer, s.BUSINESS_RECEIVED).status_code, 403)
            self.assertEqual(self.mark(plan, self.engineer, s.TESTED).status_code, 302)
            self.assertContains(self.client.get(url, {'status': 'report'}), self.plan_url(plan) + '#test_report')
            self.assertEqual(self.mark(plan, self.engineer, s.TEST_REPORT, upload=SimpleUploadedFile(
                'engineering-report.pdf', b'test report')).status_code, 302)
            self.assertContains(self.client.get(url, {'status': 'done', 'format': 'print'}), plan.batch_name)
            export = self.client.get(url, {'status': 'done', 'format': 'xlsx'})
            with BytesIO(export.content) as stream:
                book = load_workbook(stream, read_only=True)
                self.assertIn('报告已归档', list(book['产品测试'].values)[1])
                book.close()
            self.assertContains(self.client.get(self.plan_url(plan)), 'engineering-report.pdf')
            self.client.force_login(self.buyer)
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_private_files_and_masked_export(self):
        with TemporaryDirectory() as path, override_settings(PRODUCT_PLAN_FILE_ROOT=path):
            plan = self.create_plan()
            s = m.CompletionStage
            self.assertEqual(self.mark(plan, self.engineer, s.TESTED).status_code, 302)
            self.assertContains(self.mark(plan, self.engineer, s.TEST_REPORT), '请先上传测试报告')
            report = SimpleUploadedFile('tests.png', b'test report')
            self.assertEqual(self.mark(plan, self.engineer, s.TEST_REPORT, upload=report).status_code, 302)
            proof = SimpleUploadedFile('signed.pdf', b'commercial proof')
            self.assertEqual(self.mark(plan, self.sales, s.DELIVERY_READY, upload=proof, note='内部金额 12937.61').status_code, 302)
            report, proof = list(m.ProductCompletionAttachment.objects.filter(checkpoint__plan=plan).order_by('pk'))
            report_url = reverse('product_completion_file', args=[self.product.pk, plan.pk, report.pk])
            proof_url = reverse('product_completion_file', args=[self.product.pk, plan.pk, proof.pk])
            self.client.force_login(self.buyer)
            view = self.client.get(self.plan_url(plan))
            self.assertContains(view, 'tests.png')
            self.assertNotContains(view, 'signed.pdf')
            self.assertNotContains(view, '12937.61')
            response = self.client.get(report_url)
            self.assertEqual(b''.join(response.streaming_content), b'test report')
            self.assertTrue(response['Content-Disposition'].startswith('attachment'))
            self.assertEqual(self.client.get(proof_url).status_code, 403)
            response = self.client.get(self.plan_url(plan) + '?format=xlsx')
            book = load_workbook(BytesIO(response.content), read_only=True)
            try:
                self.assertNotIn('内部金额 12937.61', [cell for row in book['计划节点'].values for cell in row])
            finally:
                book.close()
            self.client.force_login(self.admin)
            self.assertEqual(b''.join(self.client.get(proof_url).streaming_content), b'commercial proof')
            invalid_url = reverse('product_completion_file', args=[self.other_product.pk, plan.pk, proof.pk])
            self.assertEqual(self.client.get(invalid_url).status_code, 404)
            self.client.logout()
            self.assertEqual(self.client.get(report_url).status_code, 302)
