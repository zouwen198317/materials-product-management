from decimal import Decimal
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.departments import department_navigation
from accounts.models import InternalMessage, Role, User

from . import models as m
from .production_workflow import business_date


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class PublicIssueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = User.objects.create_user('public-issue-buyer', role=Role.PURCHASER, department='采购部')
        cls.engineer = User.objects.create_user('public-issue-engineer', role=Role.ENGINEER, department='工程部')
        cls.producer = User.objects.create_user('public-issue-producer', role=Role.SALES, department='生产部')
        cls.viewer = User.objects.create_user('public-issue-viewer', role=Role.VIEWER, department='采购部')
        cls.supplier = m.Supplier.objects.create(code='PI-SUP', name='领料供应商')
        cls.category = m.Category.objects.create(name='领料测试原料')
        cls.raw = m.Item.objects.create(category=cls.category, code='PI-RAW', name='领用原料', unit='件', supplier=cls.supplier)
        cls.other = m.Item.objects.create(category=cls.category, code='PI-02', name='未配供应商原料', unit='卷')
        cls.finished = m.Category.objects.create(name='领料排除成品', kind=m.ItemKind.FINISHED)
        cls.product = m.Item.objects.create(category=cls.finished, code='PI-PRODUCT', name='领料不可选成品', kind=m.ItemKind.FINISHED)
        m.StockLedger._post(cls.raw, Decimal('10'), m.LedgerType.ADJUST, operator=cls.buyer)

    def payload(self, *rows, **overrides):
        data = {'usage_note': '生产设备试装', 'outbound_date': business_date().isoformat(),
                'issue_purchase_key': uuid4(), 'lines-TOTAL_FORMS': len(rows), 'lines-INITIAL_FORMS': 0}
        for index, (item, quantity) in enumerate(rows):
            data.update({f'lines-{index}-item': item.pk, f'lines-{index}-quantity': quantity,
                         f'lines-{index}-remark': '使用记录'})
        return data | overrides

    def test_three_departments_can_post_raw_issues_only(self):
        issue = reverse('issue_create')
        for user, department in ((self.producer, 'production'), (self.engineer, 'engineering'), (self.buyer, 'procurement')):
            with self.subTest(department=department):
                links = [link for group in department_navigation(user, department) for link in group['links']]
                self.assertIn(reverse('issue_list'), [link['url'] for link in links])
                self.client.force_login(user)
                page = self.client.get(issue)
                self.assertContains(page, self.raw.code)
                self.assertNotContains(page, self.product.code)
                if user == self.engineer:
                    self.assertNotContains(page, '成本单价')
                result = self.client.post(issue, self.payload((self.raw, '1')))
                self.assertEqual(result.status_code, 302)
        self.assertEqual(self.raw.current_stock, 7)
        self.assertFalse(self.buyer.can_run_production())
        self.assertFalse(self.buyer.can_view_sales_amount())
        foreign = m.OutboundOrder.objects.get(operator=self.producer)
        self.assertEqual(self.client.get(reverse('issue_edit', args=[foreign.pk])).status_code, 403)
        self.assertContains(self.client.post(issue, self.payload((self.product, '1'))), '允许的类型')
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(issue, self.payload((self.raw, '1'))).status_code, 403)

    def test_quick_raw_creates_dossier_not_stock_with_duplicate_selection(self):
        self.client.force_login(self.engineer)
        quick = reverse('issue_quick_raw')
        fields = {'category': self.category.pk, 'name': '快速新增原料', 'model_no': '6mm', 'unit': '米',
                  'kind': m.ItemKind.FINISHED, 'purchase_price': '8888', 'is_active': 'on'}
        self.assertContains(self.client.get(reverse('table_catalog')), quick)
        invalid = self.client.post(quick, fields | {'category': self.finished.pk})
        self.assertEqual(invalid.status_code, 400)
        response = self.client.post(quick, fields)
        self.assertEqual(response.status_code, 200, response.content)
        item = m.Item.objects.get(pk=response.json()['id'])
        self.assertEqual((item.kind, item.current_stock, item.purchase_price), (m.ItemKind.PURCHASED, 0, None))
        duplicate = self.client.post(quick, fields)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json()['duplicate']['id'], item.pk)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(quick, fields).status_code, 403)

    def test_shortage_prefills_supplier_groups_and_never_posts_inventory(self):
        self.client.force_login(self.engineer)
        issue = reverse('issue_create')
        data = self.payload((self.raw, '6'), (self.raw, '8'), (self.other, '2'), intent='purchase')
        self.assertContains(self.client.post(issue, data | {'usage_note': ''}), '请填写领料用途')
        self.assertContains(self.client.post(issue, self.payload((self.raw, '2'), intent='purchase')), '库存均足够')
        self.assertContains(self.client.post(issue, self.payload((self.raw, '12'))), '库存不足')
        url = self.client.post(issue, data).url
        self.assertEqual(self.client.post(issue, data).url, url)
        source = m.IssuePurchaseRequest.objects.get()
        self.assertEqual(len(source.payload['groups']), 2)
        group = source.payload['groups'][1]
        self.assertEqual(group['supplier'], self.supplier.pk)
        self.assertEqual(Decimal(group['rows'][0]['quantity']), 4)
        self.assertEqual(self.raw.current_stock, 10)
        self.assertFalse(m.OutboundOrder.objects.exists())
        notice = InternalMessage.objects.get(source_kind='issue_purchase', source_id=source.pk)
        self.assertEqual(notice.deliveries.filter(department='procurement').count(), 1)
        self.assertContains(self.client.get(url), '待采购办理')
        self.assertContains(self.client.get(issue, {'resume_purchase': source.pk}), '生产设备试装')
        new = reverse('purchase_create') + f'?issue_request={source.pk}&group=1'
        self.assertEqual(self.client.get(new).status_code, 403)

        self.client.force_login(self.buyer)
        self.assertContains(self.client.get(reverse('department_messages', args=['procurement'])), url)
        self.assertContains(self.client.get(url), '生成采购单草稿')
        draft = self.client.get(new)
        self.assertEqual(Decimal(draft.context['formset'].forms[0].initial['quantity']), 4)
        self.assertIsNone(draft.context['formset'].forms[0].initial.get('unit_price'))
        purchase = {'key': draft.context['form'].initial['key'], 'revision_check': 1,
                    'supplier': self.supplier.pk, 'order_date': business_date().isoformat(), 'operator_name': '采购员',
                    'lines-TOTAL_FORMS': 1, 'lines-INITIAL_FORMS': 0, 'lines-0-item': self.raw.pk,
                    'lines-0-quantity': '4', 'lines-0-unit_price': '127.83', 'lines-0-purpose': '生产设备试装'}
        self.assertEqual(self.client.post(new, purchase | {'lines-0-unit_price': ''}).status_code, 200)
        saved = self.client.post(new, purchase)
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(self.client.post(new, purchase).url, saved.url)
        order = m.PurchaseOrder.objects.get(issue_request=source)
        self.assertEqual((order.status, order.lines.get().quantity), (m.PurchaseStatus.DRAFT, 4))
        self.assertEqual(self.raw.current_stock, 10)
        self.client.force_login(self.engineer)
        self.assertNotContains(self.client.get(url), '127.83')
        self.assertEqual(self.client.get(saved.url).status_code, 403)
