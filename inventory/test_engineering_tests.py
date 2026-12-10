from io import BytesIO
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import InternalMessage, Role
from .models import Category, EngineeringTestRequest, Item, ItemKind, StockLedger, Supplier, TableOperationAudit


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class EngineeringTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.production = users.create_user('test-request-production', role=Role.ENGINEER, department='生产部')
        cls.procurement = users.create_user('test-request-procurement', role=Role.PURCHASER, department='采购部')
        cls.engineering = users.create_user('test-request-engineering', role=Role.ENGINEER, department='工程部')
        cls.viewer = users.create_user('test-request-readonly', role=Role.VIEWER, department='工程部')
        cls.other = users.create_user('test-request-business', role=Role.SALES, department='业务部')
        cls.supplier = Supplier.objects.create(code='TR-SUP', name='送检供应商')
        cls.material = Item.objects.create(code='TR-MAT', name='测试原料', model_no='TR-16',
            category=Category.objects.create(name='送检原料类'), purchase_price='317.34')
        cls.product = Item.objects.create(code='TR-FG', name='测试成品', kind=ItemKind.FINISHED,
            category=Category.objects.create(name='送检成品类', kind=ItemKind.FINISHED))

    def payload(self, item):
        return {'key': str(uuid4()), 'item': item.pk, 'batch': 'LOT-TEST', 'requirements': '核对尺寸与外观'}

    def create(self, actor, route, data):
        self.client.force_login(actor)
        response = self.client.post(reverse(route), data)
        self.assertEqual(response.status_code, 302)
        doc = EngineeringTestRequest.objects.get(idempotency_key=data['key'])
        self.assertEqual(response.url, self.detail(doc))
        return doc

    def detail(self, doc):
        return reverse('engineering_test_detail', args=[doc.pk])

    def test_department_routes_validate_type_supplier_permission_and_retry(self):
        count_before = EngineeringTestRequest.objects.count()
        for actor, department, route in ((self.production, 'production', 'production_test_requests'),
                                         (self.procurement, 'procurement', 'procurement_test_requests'),
                                         (self.engineering, 'engineering', 'engineering_test_requests')):
            self.client.force_login(actor)
            workspace = self.client.get(reverse('department_workspace', args=[department]))
            self.assertContains(workspace, f'href="{reverse(route)}"')
        made = self.payload(self.product)
        doc = self.create(self.production, 'production_test_requests', made)
        self.assertEqual(doc.report_label, '测试报告')
        self.assertEqual(self.client.post(reverse('production_test_requests'), made).url, self.detail(doc))
        self.assertEqual(EngineeringTestRequest.objects.count(), count_before + 1)
        self.assertEqual(InternalMessage.objects.filter(source_kind='engineering_test', source_id=doc.pk).count(), 1)
        self.create(self.production, 'production_test_requests', self.payload(self.material))
        self.assertEqual(self.client.get(reverse('procurement_test_requests')).status_code, 403)
        self.client.force_login(self.procurement)
        url = reverse('procurement_test_requests')
        self.assertNotContains(self.client.get(url), self.product.code)
        self.assertContains(self.client.post(url, self.payload(self.product) | {'supplier': self.supplier.pk}),
                            '选择一个有效的选项')
        response = self.client.post(url, self.payload(self.material))
        self.assertIn('supplier', response.context['form'].errors)
        self.assertContains(response, '核对尺寸与外观')
        raw = self.create(self.procurement, 'procurement_test_requests', self.payload(self.material) | {'supplier': self.supplier.pk})
        self.assertEqual((raw.department, raw.supplier, raw.report_label), ('procurement', self.supplier, '材料承认报告'))
        self.assertEqual(self.client.get(self.detail(doc)).status_code, 404)
        self.assertEqual(self.client.post(self.detail(raw), {'action': 'accept'}).status_code, 403)

    def test_report_required_private_and_notifies_correct_parties_for_each_department(self):
        stock_before = StockLedger.objects.count()
        workflows = ((self.production, 'production_test_requests', 'production', self.payload(self.product), '测试报告'),
                     (self.procurement, 'procurement_test_requests', 'procurement',
                      self.payload(self.material) | {'supplier': self.supplier.pk}, '材料承认报告'))
        with TemporaryDirectory() as storage, override_settings(PRODUCT_PLAN_FILE_ROOT=storage):
            for actor, route, department, data, label in workflows:
                with self.subTest(department=department):
                    doc = self.create(actor, route, data)
                    detail = self.detail(doc)
                    download = reverse('engineering_test_report', args=[doc.pk])
                    self.client.force_login(self.viewer)
                    self.assertEqual(self.client.post(detail, {'action': 'accept'}).status_code, 403)
                    self.client.force_login(self.engineering)
                    self.assertContains(self.client.get(reverse('department_messages', args=['engineering'])), detail)
                    self.assertEqual(self.client.get(download).status_code, 404)
                    self.assertEqual(self.client.post(detail, {'action': 'report'}).status_code, 403)
                    self.assertEqual(self.client.post(detail, {'action': 'accept'}).status_code, 302)
                    self.assertContains(self.client.get(detail), '出具' + label)
                    self.assertNotContains(self.client.get(detail), '317.34')
                    report = {'action': 'report', 'result': 'fail', 'result_note': '未达到尺寸要求'}
                    missing = self.client.post(detail, report)
                    self.assertIn('report', missing.context['form'].errors)
                    self.assertContains(missing, '未达到尺寸要求')
                    doc.refresh_from_db()
                    self.assertEqual(doc.status, 'testing')
                    self.assertEqual(self.client.post(detail, report | {
                        'report': SimpleUploadedFile('result.pdf', b'private sample report')}).status_code, 302)
                    doc.refresh_from_db()
                    self.assertEqual((doc.status, doc.result, doc.accepted_by, doc.reported_by),
                                     ('completed', 'fail', self.engineering, self.engineering))
                    self.assertEqual(self.client.post(detail, report).status_code, 403)
                    self.assertTrue(InternalMessage.objects.get(event_key=f'engineering-test:{doc.pk}:requested')
                                    .deliveries.get(department='engineering').handled)
                    deliveries = InternalMessage.objects.get(event_key=f'engineering-test:{doc.pk}:reported').deliveries
                    self.assertEqual(set(deliveries.values_list('recipient_id', 'department')), {(actor.pk, ''), (None, department)})
                    self.assertTrue(TableOperationAudit.objects.filter(action='出具' + label, object_id=str(doc.pk)).exists())
                    self.client.force_login(self.other)
                    self.assertEqual(self.client.get(detail).status_code, 404)
                    self.assertEqual(self.client.get(download).status_code, 404)
                    self.client.force_login(actor)
                    self.assertContains(self.client.get(reverse('internal_inbox')), detail)
                    file = self.client.get(download)
                    self.assertEqual(b''.join(file.streaming_content), b'private sample report')
                    self.assertTrue(file['Content-Disposition'].startswith('attachment'))
                    self.assertContains(self.client.get(detail, {'format': 'print'}), '未达到尺寸要求')
                    self.assertContains(self.client.get(reverse(route), {'q': doc.number, 'status': 'completed'}), '下载' + label)
                    export = self.client.get(reverse(route), {'q': doc.number, 'status': 'completed', 'format': 'xlsx'})
                    with BytesIO(export.content) as stream:
                        book = load_workbook(stream, read_only=True)
                        rows = list(book.active.values)
                        self.assertEqual(len(rows), 2)
                        self.assertEqual((rows[1][0], rows[1][-1]), (doc.number, 'result.pdf'))
                        book.close()
        self.assertEqual(StockLedger.objects.count(), stock_before)

    def test_only_applicant_or_admin_can_withdraw_pending_request(self):
        doc = self.create(self.production, 'production_test_requests', self.payload(self.material))
        self.client.force_login(self.engineering)
        self.assertEqual(self.client.post(self.detail(doc), {'action': 'cancel'}).status_code, 403)
        self.client.force_login(self.production)
        self.assertEqual(self.client.post(self.detail(doc), {'action': 'cancel'}).status_code, 302)
        self.client.force_login(self.engineering)
        self.assertEqual(self.client.post(self.detail(doc), {'action': 'accept'}).status_code, 403)
        doc.refresh_from_db()
        self.assertEqual(doc.status, 'cancelled')

    def test_engineering_can_return_pending_request_with_reason(self):
        doc = self.create(self.production, 'production_test_requests', self.payload(self.material))
        path = self.detail(doc)
        data = {'action': 'return', 'reason': '请补充批次标签'}
        self.assertNotContains(self.client.get(path), '确认退回')
        self.assertEqual(self.client.post(path, data).status_code, 403)
        self.client.force_login(self.engineering)
        self.assertContains(self.client.get(path), '确认退回')
        invalid = self.client.post(path, {'action': 'return', 'reason': '  '})
        self.assertIn('reason', invalid.context['return_form'].errors)
        doc.refresh_from_db()
        self.assertEqual(doc.status, 'pending')
        self.assertEqual(self.client.post(path, data).status_code, 302)
        doc.refresh_from_db()
        self.assertEqual((doc.status, doc.returned_by, doc.return_reason), ('returned', self.engineering, data['reason']))
        self.assertIsNotNone(doc.returned_at)
        self.assertEqual(self.client.post(path, {'action': 'accept'}).status_code, 403)
        self.assertEqual(self.client.post(path, data).status_code, 403)
        request = InternalMessage.objects.get(event_key=f'engineering-test:{doc.pk}:requested')
        self.assertTrue(request.deliveries.get(department='engineering').handled)
        result = InternalMessage.objects.get(event_key=f'engineering-test:{doc.pk}:returned')
        self.assertCountEqual(result.deliveries.values_list('recipient_id', 'department'), [
            (None, 'production'), (self.production.pk, ''),
        ])
        self.client.force_login(self.production)
        self.assertContains(self.client.get(path), doc.return_reason)
        self.assertContains(self.client.get(reverse('production_test_requests'), {'status': 'returned'}), doc.number)
