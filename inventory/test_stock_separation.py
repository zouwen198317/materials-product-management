from decimal import Decimal
from io import BytesIO
from urllib.parse import quote
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from projects.models import Project

from . import models as m
from .production_workflow import business_date


@override_settings(DEPLOY_SITE_ID='factory', PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class StockSeparationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser('separation-admin', password='isolated-test')
        cls.worker = users.create_user('separation-worker', role='engineer', department='生产部')
        cls.raw_category = m.Category.objects.create(name='区分测试原料分类')
        cls.finished_category = m.Category.objects.create(name='区分测试成品分类', kind=m.ItemKind.FINISHED)
        cls.raw = m.Item.objects.create(code='SEP-RAW-KG', name='测试原料千克', category=cls.raw_category, unit='千克')
        cls.raw_each = m.Item.objects.create(code='SEP-RAW-EACH', name='测试原料个', category=cls.raw_category, unit='个')
        cls.product = m.Item.objects.create(code='SEP-FG', name='测试成品', category=cls.finished_category,
                                            kind=m.ItemKind.FINISHED, unit='个')
        cls.project = Project.objects.create(name='区分测试非标档案', code='SEP-PROJECT')
        cls.customer = m.Customer.objects.create(code='SEP-C', name='区分测试客户')
        for item, qty in ((cls.raw, '10'), (cls.raw_each, '2'), (cls.product, '4')):
            m.StockLedger._post(item, Decimal(qty), m.LedgerType.ADJUST, operator=cls.admin)

    def issue_payload(self, item, prefix='lines'):
        return {'outbound_date': business_date().isoformat(), 'usage_note': '测试库存边界', f'{prefix}-TOTAL_FORMS': '1',
                f'{prefix}-INITIAL_FORMS': '0', f'{prefix}-0-item': item.pk, f'{prefix}-0-quantity': '1'}

    def test_admin_cannot_change_type_or_move_existing_stock_to_another_category_tree(self):
        self.client.force_login(self.admin)
        url = reverse('admin:inventory_item_change', args=[self.raw.pk])
        self.assertNotContains(self.client.get(url), 'name="kind"')
        payload = {'kind': 'finished', 'category': self.finished_category.pk, 'code': self.raw.code,
                   'name': self.raw.name, 'unit': self.raw.unit, 'min_stock': 0, 'is_active': 'on', '_save': 'Save'}
        result = self.client.post(url, payload)
        self.assertContains(result, '原料只能选原料分类')
        self.raw.refresh_from_db()
        self.assertEqual((self.raw.kind, self.raw.category_id, self.raw.current_stock),
                         (m.ItemKind.PURCHASED, self.raw_category.pk, 10))
        result = self.client.post(url, payload | {'category': self.raw_category.pk, 'note': '合法的资料修改'})
        self.assertEqual(result.status_code, 302)
        self.raw.refresh_from_db()
        self.assertEqual((self.raw.kind, self.raw.note), (m.ItemKind.PURCHASED, '合法的资料修改'))

    def test_normal_and_project_requisitions_only_offer_and_post_raw_materials(self):
        self.client.force_login(self.worker)
        issue = reverse('issue_create')
        project_issue = reverse('project_issue', args=[self.project.pk])
        self.assertNotContains(self.client.get(issue), f'value="{self.product.pk}" data-unit=')
        self.assertContains(self.client.post(issue, self.issue_payload(self.product)), '不属于此单据允许的类型')
        self.assertContains(self.client.post(project_issue, self.issue_payload(self.product, 'issue_lines')),
                            '不属于此单据允许的类型')
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertEqual(self.product.current_stock, 4)
        self.assertEqual(self.client.post(issue, self.issue_payload(self.raw)).status_code, 302)
        saved = m.OutboundOrder.objects.get()
        self.assertEqual(self.raw.current_stock, 9)
        revise = self.issue_payload(self.product) | {'lines-INITIAL_FORMS': '1', 'lines-0-id': saved.lines.get().pk}
        self.assertContains(self.client.post(reverse('issue_edit', args=[saved.pk]), revise), '不属于此单据允许的类型')
        self.assertEqual((saved.lines.get().item_id, self.raw.current_stock, self.product.current_stock),
                         (self.raw.pk, 9, 4))

    def test_old_pending_requisition_cannot_post_if_its_item_is_now_a_finished_product(self):
        self.client.force_login(self.worker)
        url = reverse('issue_create')
        response = self.client.post(url, self.issue_payload(self.raw) | {
            'approver': self.admin.pk, 'approval_key': str(uuid4()),
        })
        self.assertEqual(response.status_code, 302)
        approval = m.OutboundApproval.objects.get()
        payload = approval.payload
        payload['lines'][0]['item_id'] = self.product.pk
        approval.save(update_fields=['payload'])
        self.client.force_login(self.admin)
        self.assertContains(self.client.post(response.url, {'action': 'approved'}), '不属于原料')
        approval.refresh_from_db()
        self.assertEqual(approval.status, m.OutboundApproval.Status.PENDING)
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertEqual(self.product.current_stock, 4)

    def test_stock_posting_rejects_wrong_type_and_sales_still_deducts_the_selected_stock(self):
        with self.assertRaisesMessage(ValidationError, '不属于原料'):
            m.StockLedger._post(self.product, Decimal('1'), m.LedgerType.INBOUND, operator=self.admin)
        with self.assertRaisesMessage(ValidationError, '不属于成品'):
            m.StockLedger._post(self.raw, Decimal('1'), m.LedgerType.PRODUCTION_IN, operator=self.admin)
        with self.assertRaisesMessage(ValidationError, '不属于原料'):
            m.StockLedger._post(self.product, Decimal('-1'), m.LedgerType.PRODUCTION_OUT, operator=self.admin)
        self.client.force_login(self.admin)
        for item in (self.product, self.raw):
            response = self.client.post(reverse('delivery_create'), self.issue_payload(item) | {
                'customer': self.customer.pk, 'discount': '0', 'lines-0-unit_price': '10',
            })
            self.assertEqual(response.status_code, 302)
        self.assertEqual((self.raw.current_stock, self.raw_each.current_stock, self.product.current_stock), (9, 2, 3))

    def test_stock_units_split_in_page_groups_print_and_excel(self):
        self.client.force_login(self.admin)
        url = reverse('table_data', args=['stock'])

        def quantities(totals):
            return {row['label']: Decimal(row['value']) for row in totals.values() if '现存量' in row['label']}

        for kind, expected in (
            ('purchased', {'原料 · 现存量（千克）': 10, '原料 · 现存量（个）': 2}),
            ('finished', {'成品 · 现存量（个）': 4}),
        ):
            with self.subTest(kind=kind):
                query = {'kind': kind, 'q': 'SEP-', 'group': 'category'}
                result = self.client.get(url, query).json()
                self.assertNotIn('stock', result['totals'])
                self.assertEqual(quantities(result['totals']), expected)
                self.assertEqual(quantities(result['page_totals']), expected)
                self.assertEqual({label: val for group in result['groups']
                                  for label, val in quantities(group['totals']).items()}, expected)
                printing = self.client.get(url, query | {'format': 'print'})
                export = self.client.get(url, query | {'format': 'xlsx'})
                with BytesIO(export.content) as data:
                    rows = list(load_workbook(data, read_only=True).active.values)
                for label, qty in expected.items():
                    self.assertContains(printing, label)
                    self.assertTrue(any(row[:2] == (label, qty) for row in rows))
                if kind == 'finished':
                    self.assertNotIn('inbound_url', result['rows'][0])

    def test_stock_scope_names_match_lists_print_and_downloads(self):
        self.client.force_login(self.admin)
        page_url = reverse('stock_report')
        data_url = reverse('table_data', args=['stock'])
        for kind, title, expected in (
            ('', '原料库存', {self.raw.code, self.raw_each.code}),
            ('purchased', '原料库存', {self.raw.code, self.raw_each.code}),
            ('finished', '产品库存', {self.product.code}),
        ):
            with self.subTest(kind=kind):
                params = {'q': 'SEP-'} | ({'kind': kind} if kind else {})
                scope = kind or 'purchased'
                scoped_url = f'{page_url}?kind={scope}'
                page = self.client.get(page_url, params)
                self.assertContains(page, f'<h2>{title}</h2>')
                self.assertContains(page, f'<title>{title} - ')
                content = page.content.decode().split('<section id="jbr-table"', 1)[1].split('</section>', 1)[0]
                self.assertNotIn('aria-label="库存范围"', content)
                self.assertNotIn(reverse('finished_batch_list'), content)
                other_scope = 'purchased' if scope == 'finished' else 'finished'
                self.assertNotIn(f'{page_url}?kind={other_scope}', content)
                self.assertNotIn(f'href="{reverse("table_page", args=["ledger"])}"', content)
                self.assertContains(page, f'href="{scoped_url}">清除筛选</a>')
                self.assertContains(page, f'<input type="hidden" name="kind" value="{scope}">', html=True)
                self.assertEqual({row['values']['code'] for row in page.context['initial_rows']}, expected)
                if kind == 'finished':
                    self.assertNotContains(page, '＋其他原料入库')
                    self.assertNotContains(page, 'name="supplier"')
                else:
                    self.assertContains(page, '＋其他原料入库')

                printing = self.client.get(data_url, params | {'format': 'print'})
                self.assertContains(printing, f' · {title}</h1>')
                for code in (self.raw.code, self.raw_each.code, self.product.code):
                    check = self.assertContains if code in expected else self.assertNotContains
                    check(printing, f'<td>{code}</td>')

                export = self.client.get(data_url, params | {'format': 'xlsx'})
                self.assertIn(quote(title + '.xlsx'), export['Content-Disposition'])
                legacy = self.client.get(reverse('export_stock'), {'kind': kind})
                for response in (export, legacy):
                    with BytesIO(response.content) as stream:
                        sheet = load_workbook(stream, read_only=True).active
                        self.assertEqual(sheet.title, title)
                        codes = {row[0] for row in sheet.values if str(row[0]).startswith('SEP-')}
                        self.assertEqual(codes, expected)

        self.assertContains(self.client.get(reverse('finished_batch_list')), '<h2>成品批次仓</h2>')
        for url in (page_url, data_url, reverse('export_stock')):
            self.assertEqual(self.client.get(url, {'kind': 'unknown'}).status_code, 400)
