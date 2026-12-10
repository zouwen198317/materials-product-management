from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape
from openpyxl import load_workbook

from finance.models import FinanceAccount
from .models import BomLine, Category, InboundLine, InboundOrder, Item, ItemKind, StockLedger, Supplier


@override_settings(DEPLOY_SITE_ID='factory')
class FinanceMaterialAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.finance = users.create_user(username='finance-materials', role='finance', department='财务部')
        cls.viewer = users.create_user(username='finance-basic', role='viewer', department='财务部')
        cls.buyer = users.create_user(username='finance-buyer', role='purchaser', department='采购部')
        cls.production = users.create_user(username='finance-production', role='engineer', department='生产部')
        category = Category.objects.create(name='财务统计分类')
        supplier = Supplier.objects.create(code='FIN-SUP', name='财务测试供应商')
        cls.material = Item.objects.create(code='FIN-MAT', name='财务测试物料', category=category,
                                          supplier=supplier, spec='原料技术参数')
        cls.product = Item.objects.create(code='FIN-FG', name='财务测试产品', category=category, kind=ItemKind.FINISHED)
        unpriced = Item.objects.create(code='FIN-NOPRICE', name='待询价物料', category=category)
        BomLine.objects.create(product=cls.product, component=cls.material, quantity=2)
        BomLine.objects.create(product=cls.product, component=unpriced, quantity=1)
        order = InboundOrder.objects.create(order_no='FIN-IN', operator=cls.buyer, supplier=supplier,
                                            inbound_date=date(2026, 12, 1))
        line = InboundLine.objects.create(order=order, item=cls.material, quantity=4, unit_price=Decimal('41.25'))
        StockLedger.apply_inbound(order, [line], operator=cls.buyer)

    def test_finance_navigation_and_filtered_stock_exports(self):
        self.client.force_login(self.finance)
        workspace = self.client.get(reverse('department_workspace', args=['finance']))
        for label in ('产品列表', '产品分类', '非标产品档案', '原料列表', '原料分类', '库存总览（原料与成品）', '库存流水'):
            self.assertContains(workspace, label)
        ledger = self.client.get(reverse('table_page', args=['ledger']))
        self.assertEqual(ledger.context['active_department_name'], '财务部')
        detail = self.client.get(reverse('item_price_history', args=[self.material.pk]))
        self.assertContains(detail, '41.25')
        self.assertContains(detail, '原料技术参数')
        self.assertNotContains(detail, '编辑原料参考价')
        params = {'q': '财务测试物料', 'group': 'supplier'}
        for key in ('items', 'stock'):
            url = reverse('table_data', args=[key])
            data = self.client.get(url, params).json()
            keys = [c['key'] for c in data['columns']]
            self.assertEqual(len(data['rows']), 1)
            values = data['rows'][0]['values']
            self.assertEqual(Decimal(values['stock']), Decimal('4'))
            self.assertFalse(data['rows'][0]['edit'])
            self.assertNotIn('inbound_url', data['rows'][0])
            printing = self.client.get(url, params | {'format': 'print'})
            excel = self.client.get(url, params | {'format': 'xlsx'})
            rows = list(load_workbook(BytesIO(excel.content), read_only=True).active.values)
            if key == 'stock':
                self.assertIn('average_price', keys)
                self.assertNotIn('purchase_price', keys)
                self.assertEqual(values['inventory_value'], '165.00')
                self.assertContains(printing, '165.00')
                self.assertIn(165, rows[1])
            else:
                self.assertNotIn('average_price', keys)
                self.assertNotIn('inventory_value', keys)
                self.assertEqual(values['latest_price'], '41.25')
                self.assertNotContains(printing, '库存估值')
                self.assertNotIn('库存估值', rows[0])
            self.assertNotIn('待询价物料', [value for row in rows for value in row])

    def test_material_profile_and_stock_row_links_are_exact_and_permission_scoped(self):
        self.client.force_login(self.buyer)
        similar = Item.objects.create(code='FIN-MAT-EXTRA', name='相近编码', category=self.material.category)
        profile_url = reverse('dashboard') + '?code=FIN-MAT'
        stock_url = reverse('stock_report') + '?kind=purchased&code=FIN-MAT'
        profile = self.client.get(profile_url)
        self.assertContains(profile, escape(stock_url))
        self.assertNotContains(profile, similar.code)
        stock = self.client.get(stock_url)
        self.assertContains(stock, profile_url)
        self.assertContains(stock, reverse('table_page', args=['ledger']) + f'?item={self.material.pk}')
        self.assertContains(stock, reverse('inbound_create') + f'?item={self.material.pk}')
        self.assertNotContains(stock, similar.code)
        self.assertNotContains(self.client.get(reverse('category_list')), '库存估值')

        report = reverse('table_data', args=['stock'])
        data = self.client.get(report, {'kind': ItemKind.FINISHED}).json()
        self.assertEqual([r['id'] for r in data['rows']], [self.product.pk])
        self.assertNotIn('inbound_url', data['rows'][0])
        self.assertIn({'label': '产品详情', 'url': reverse('product_detail', args=[self.product.pk])},
                      data['rows'][0]['links'])
        self.assertFalse(data['rows'][0]['edit'])
        self.assertFalse(data['rows'][0]['delete'])

        self.client.force_login(self.production)
        row = self.client.get(report, {'code': self.material.code}).json()['rows'][0]
        self.assertNotIn('inbound_url', row)
        self.assertNotIn('average_price', row['values'])
        self.assertNotIn('inventory_value', row['values'])
        self.assertIn({'label': '原料档案', 'url': profile_url}, row['links'])

    def test_product_costs_are_consistent_and_missing_price_not_zero(self):
        self.client.force_login(self.finance)
        detail = self.client.get(reverse('product_detail', args=[self.product.pk]))
        self.assertContains(detail, '82.50')
        self.assertNotContains(detail, '保存产品用料')
        url = reverse('product_list')
        self.assertContains(self.client.get(url, {'format': 'print'}), '82.50')
        export = self.client.get(url, {'q': '财务测试物料', 'format': 'xlsx'})
        book = load_workbook(BytesIO(export.content), read_only=True)
        self.assertEqual(list(book['产品列表'].values)[1][-3:-1], (82.5, 1))
        parts = {row[2]: row for row in list(book['产品用料'].values)[1:]}
        self.assertEqual(parts['FIN-MAT'][-3:], (41.25, '有效入库加权库存计价', 82.5))
        self.assertIsNone(parts['FIN-NOPRICE'][7])
        for restricted in (self.viewer, self.buyer, self.production):
            self.client.force_login(restricted)
            self.assertContains(self.client.get(url), '财务测试产品')
            self.assertNotContains(self.client.get(url, {'format': 'print'}), '82.50')
            response = self.client.get(url, {'format': 'xlsx'})
            restricted_book = load_workbook(BytesIO(response.content), read_only=True)
            self.assertNotIn('估算单价', tuple(restricted_book['产品用料'].values)[0])
        self.assertFalse(self.buyer.can_view_sales_amount())

    def test_read_only_cost_permission_does_not_grant_business_writes(self):
        self.client.force_login(self.finance)
        self.assertTrue(self.finance.can_view_material_cost())
        self.assertFalse(self.finance.can_view_purchase_price())
        self.assertFalse(self.viewer.can_view_material_cost())
        self.assertEqual(self.client.post(reverse('product_detail', args=[self.product.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('product_create')).status_code, 403)
        self.assertEqual(self.client.post(reverse('purchase_create')).status_code, 403)
        for key in ('items', 'products', 'plans', 'inbound', 'payments'):
            self.assertEqual(self.client.post(reverse('table_form', args=[key])).status_code, 403)
        response = self.client.post(reverse('table_form', args=['accounts']), {'name': '财务资料测试账户'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(FinanceAccount.objects.filter(name='财务资料测试账户').exists())
