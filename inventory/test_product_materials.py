from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import PermissionGrant, Position

from .models import BomLine, Category, Item, ItemKind, PlanningLine, StockLedger


class ProductMaterialsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.production = users.create_user(username='product-production', role='engineer', department='生产部', position='director')
        cls.engineer = users.create_user(username='product-engineer', role='engineer', department='工程部')
        cls.sales = users.create_user(username='product-market', role='sales', department='市场部')
        cls.business = users.create_user(username='product-business', role='engineer', department='业务部')
        cls.admin = users.create_user(username='product-admin', role='admin')
        cls.buyer = users.create_user(username='product-purchaser', role='purchaser', department='采购部')
        cls.viewer = users.create_user(username='product-viewer', role='viewer')
        cls.business_viewer = users.create_user(username='product-business-viewer', role='viewer', department='业务部')
        cls.category = Category.objects.create(name='产品测试分类')
        cls.product_category = Category.objects.create(name='成品分类', kind=ItemKind.FINISHED)
        cls.component = Item.objects.create(code='RM-ONE', name='专用螺丝', category=cls.category, unit='个',
                                           purchase_price=Decimal('314.17'))
        cls.product = Item.objects.create(code='FG-ONE', name='测试成品', category=cls.product_category,
                                         unit='台', kind=ItemKind.FINISHED)
        BomLine.objects.create(product=cls.product, component=cls.component, quantity=2)
        PlanningLine.objects.create(product=cls.product, item=cls.component, line_type='material',
                                    quantity=2, unit_price=Decimal('314.17'))

    def test_shared_product_list_and_permission_scoped_material_prices(self):
        url = reverse('product_detail', args=[self.product.pk])
        for account, department, visible in ((self.production, 'production', False), (self.engineer, 'engineering', False),
                (self.sales, 'business', True), (self.buyer, 'procurement', False), (self.admin, None, True)):
            with self.subTest(account=account.username):
                self.client.force_login(account)
                if department:
                    self.assertContains(self.client.get(reverse('department_workspace', args=[department])), '产品列表')
                self.assertContains(self.client.get(reverse('product_list'), {'q': '专用螺丝'}), self.product.name)
                response = self.client.get(url)
                (self.assertNotContains if account == self.buyer else self.assertContains)(response, '＋添加原料')
                self.assertContains(response, '专用螺丝')
                check = self.assertContains if visible else self.assertNotContains
                check(response, '314.17')
                check(response, '628.34')
                if not visible:
                    self.assertIsNone(response.context['rows'][0]['price'])
                plan = self.client.get(reverse('table_data', args=['plans']), {'product': self.product.pk})
                check(plan, '314.17')
                if department:
                    self.assertEqual(self.client.session['active_department'], department)
        self.client.force_login(self.production)
        export = self.client.get(reverse('product_list'), {'q': '专用螺丝', 'format': 'xlsx'})
        book = load_workbook(BytesIO(export.content), read_only=True)
        self.assertEqual(book['产品用料']['D2'].value, '专用螺丝')
        self.assertNotContains(self.client.get(reverse('table_data', args=['products'])), 'purchase_price')
        self.assertRedirects(self.client.get(reverse('item_price_history', args=[self.component.pk])), reverse('dashboard'))
        self.assertNotContains(self.client.get(reverse('stock_report')), '库存计价单价')

    def product_data(self, code='FG-TWO'):
        return {'code': code, 'name': '新成品', 'category': self.product_category.pk, 'unit': '台',
                'kind': ItemKind.FINISHED, 'min_stock': '0', 'is_active': 'on'}

    def test_create_navigation_and_endpoint_follow_product_permissions(self):
        create = reverse('product_create')
        product_list = reverse('product_list')
        inline = reverse('table_form', args=['products'])
        for account in (self.sales, self.business, self.admin, self.production, self.engineer,
                        self.buyer, self.viewer, self.business_viewer):
            with self.subTest(user=account.username):
                allowed = account in (self.sales, self.business, self.admin, self.engineer)
                self.client.force_login(account)
                response = self.client.get(product_list)
                self.assertContains(response, self.product.name)
                sidebar = response.content.decode().split('<aside class="sidebar">')[1].split('</aside>')[0]
                self.assertNotIn(f'href="{create}"', sidebar)
                if allowed:
                    self.assertContains(response, f'href="{create}"', count=1)
                else:
                    self.assertNotContains(response, f'href="{create}"')
                    self.assertContains(response, 'disabled title="没有新建产品权限"')
                catalog = self.client.get(reverse('table_catalog')).json()['tables']['products']
                self.assertEqual(catalog['can_add'], allowed)
                self.assertEqual(self.client.get(create).status_code, 200 if allowed else 403)
                self.assertEqual(self.client.get(inline).status_code, 200 if allowed else 403)
                if not allowed:
                    self.assertEqual(self.client.post(create, self.product_data()).status_code, 403)
                    self.assertEqual(self.client.post(inline, self.product_data()).status_code, 403)
        self.assertFalse(Item.objects.filter(code='FG-TWO').exists())

    def test_purchaser_cannot_create_or_convert_products_through_material_forms(self):
        self.client.force_login(self.buyer)
        item_create = reverse('item_create')
        item_edit = reverse('item_edit', args=[self.component.pk])
        inline = reverse('table_form', args=['items'])
        self.assertContains(self.client.get(item_create), 'disabled')
        self.assertEqual(self.client.get(item_create, {'kind': ItemKind.FINISHED}).status_code, 403)
        for endpoint in (item_create, item_edit, inline, f'{inline}?id={self.component.pk}'):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.client.post(endpoint, self.product_data()).status_code, 403)
        payload = self.product_data(code='RM-TWO')
        payload.update(kind=ItemKind.PURCHASED, name='新采购物料', category=self.category.pk)
        self.assertEqual(self.client.post(inline, payload).status_code, 200)
        self.assertEqual(Item.objects.get(code='RM-TWO').kind, ItemKind.PURCHASED)
        self.component.refresh_from_db()
        self.assertEqual(self.component.kind, ItemKind.PURCHASED)
        self.assertFalse(Item.objects.filter(code='FG-TWO').exists())

    def test_existing_product_can_be_edited_without_creation_permission(self):
        self.client.force_login(self.production)
        table = self.client.get(reverse('table_page', args=['products']))
        self.assertNotContains(table, 'id="jbr-new"')
        edit = f'{reverse("table_form", args=["products"])}?id={self.product.pk}'
        self.assertEqual(self.client.get(edit).status_code, 200)
        payload = self.product_data(code=self.product.code)
        self.assertEqual(self.client.post(edit, payload).status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.name, payload['name'])

    def test_engineering_can_define_products_and_bom_without_commercial_authority(self):
        self.client.force_login(self.engineer)
        response = self.client.post(reverse('product_create'), self.product_data() | {
            'purchase_price': '9999', 'stock_qty': '100', 'spec': '研发版本 1',
        })
        product = Item.objects.get(code='FG-TWO')
        url = reverse('product_detail', args=[product.pk])
        self.assertRedirects(response, url)
        self.assertEqual((product.kind, product.spec, product.purchase_price), (ItemKind.FINISHED, '研发版本 1', None))
        self.assertEqual(product.current_stock, 0)
        edit = reverse('product_edit', args=[product.pk])
        self.assertRedirects(self.client.post(edit, self.product_data() | {'spec': '研发版本 2'}), url)
        product.refresh_from_db()
        self.assertEqual(product.spec, '研发版本 2')
        self.assertRedirects(self.client.post(url, {
            'bom-TOTAL_FORMS': '1', 'bom-INITIAL_FORMS': '0', 'bom-0-component': self.component.pk,
            'bom-0-quantity': '3', 'bom-0-remark': '研发物料',
        }), url)
        self.assertEqual(product.bom_lines.get().component, self.component)
        self.assertEqual(self.client.get(reverse('table_form', args=['product-categories'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('product_completion_create', args=[product.pk])).status_code, 403)
        self.assertEqual(self.client.session['active_department'], 'engineering')

    def test_engineering_stock_prices_require_purchase_authorization(self):
        self.engineer.position = Position.DIRECTOR
        self.engineer.save(update_fields=['position'])
        self.assertTrue(self.engineer.is_high_position)
        self.client.force_login(self.engineer)
        stock = reverse('stock_report')
        data = reverse('table_data', args=['stock'])
        detail = reverse('product_detail', args=[self.product.pk])
        for kind, item in ((ItemKind.PURCHASED, self.component), (ItemKind.FINISHED, self.product)):
            params = {'kind': kind, 'code': item.code}
            html = self.client.get(stock, params)
            self.assertContains(html, item.code)
            self.assertNotContains(html, '库存计价单价')
            result = self.client.get(data, params).json()
            self.assertEqual([r['values']['code'] for r in result['rows']], [item.code])
            self.assertNotIn('average_price', [c['key'] for c in result['columns']])
            self.assertNotContains(self.client.get(data, params | {'format': 'print'}), '库存估值')
            export = self.client.get(data, params | {'format': 'xlsx'})
            with BytesIO(export.content) as stream:
                book = load_workbook(stream, read_only=True)
                self.assertNotIn('库存计价单价', next(book.active.values))
                book.close()
        self.assertNotContains(self.client.get(detail), '314.17')
        self.assertFalse(self.engineer.can_view_sales_amount())
        setattr(self.engineer, PermissionGrant.PURCHASE, True)
        self.engineer.save(update_fields=[PermissionGrant.PURCHASE])
        self.assertContains(self.client.get(stock, {'kind': 'purchased', 'code': self.component.code}), '库存计价单价')
        granted_detail = self.client.get(detail)
        self.assertContains(granted_detail, '314.17')
        self.assertNotContains(granted_detail, '最近销售单价')

    def test_create_product_and_select_material_without_price_or_stock_updates(self):
        self.client.force_login(self.sales)
        create = reverse('product_create')
        self.assertEqual(self.client.post(create, {**self.product_data(), 'kind': ItemKind.PURCHASED}).status_code, 403)
        response = self.client.post(create, {**self.product_data(), 'purchase_price': '100'})
        self.assertEqual(response.status_code, 302)
        product = Item.objects.get(code='FG-TWO')
        self.assertEqual(product.kind, ItemKind.FINISHED)
        self.assertIsNone(product.purchase_price)
        self.client.force_login(self.production)
        url = reverse('product_detail', args=[product.pk])
        body = {'bom-TOTAL_FORMS': '1', 'bom-INITIAL_FORMS': '0', 'bom-0-component': self.component.pk,
                'bom-0-quantity': '3', 'bom-0-remark': '使用三颗'}
        self.assertRedirects(self.client.post(url, body), url)
        self.assertEqual(product.bom_lines.get().quantity, 3)
        self.assertFalse(StockLedger.objects.exists())
        self.client.force_login(self.viewer)
        self.assertContains(self.client.get(url), '专用螺丝')
        self.assertNotContains(self.client.get(url), '＋添加原料')
        self.assertEqual(self.client.post(url, body).status_code, 403)

    def test_raw_material_rows_follow_product_name_and_do_not_become_products(self):
        second = Item.objects.create(code='RM-CABLE', name='线材', category=self.category, unit='米')
        BomLine.objects.create(product=self.product, component=second, quantity=Decimal('0.500'), remark='预留长度')
        self.client.force_login(self.production)
        url = reverse('product_detail', args=[self.product.pk])
        product_list = self.client.get(reverse('product_list'))
        self.assertContains(product_list, f'<a href="{url}#product-materials">2 种</a>', html=True)
        self.assertNotContains(product_list, second.code)
        response = self.client.get(url)
        markup = response.content.decode()
        title = markup.index(f'>{self.product.name}</h1>')
        materials = markup.index('id="product-materials"')
        editor = markup.index('id="product-materials-editor"')
        completion = markup.index('id="completion"')
        self.assertLess(title, materials)
        self.assertLess(materials, editor)
        self.assertLess(editor, completion)
        saved = markup[materials:editor]
        self.assertIn('原料明细（2 种）', saved)
        self.assertIn(self.component.code, saved)
        self.assertIn(second.code, saved)
        self.assertIn('0.500', saved)
        self.assertIn('预留长度', saved)
        self.assertNotContains(response, 'id="product-materials-editor" open')

    def test_invalid_bom_keeps_editor_open_and_changes_uncommitted(self):
        removed = self.product.bom_lines.get()
        second = Item.objects.create(code='RM-CABLE', name='线材', category=self.category, unit='米')
        added = Item.objects.create(code='RM-TAPE', name='胶带', category=self.category, unit='卷')
        edited = BomLine.objects.create(product=self.product, component=second, quantity=1)
        self.client.force_login(self.production)
        url = reverse('product_detail', args=[self.product.pk])
        body = {'bom-TOTAL_FORMS': '3', 'bom-INITIAL_FORMS': '2',
                'bom-0-id': removed.pk, 'bom-0-component': self.component.pk, 'bom-0-quantity': '2', 'bom-0-DELETE': 'on',
                'bom-1-id': edited.pk, 'bom-1-component': second.pk, 'bom-1-quantity': '0', 'bom-1-remark': '修改用量',
                'bom-2-component': added.pk, 'bom-2-quantity': '3', 'bom-2-remark': '本次添加'}
        response = self.client.post(url, body)
        self.assertContains(response, 'id="product-materials-editor" open')
        self.assertContains(response, '修改用量')
        self.assertContains(response, '本次添加')
        self.assertTrue(response.context['formset'][1].errors['quantity'])
        self.assertTrue(response.context['formset'][0]['DELETE'].value())
        self.assertEqual(self.product.bom_lines.count(), 2)
        edited.refresh_from_db()
        self.assertEqual(edited.quantity, 1)

        self.assertRedirects(self.client.post(url, {**body, 'bom-1-quantity': '0.500'}), url)
        self.assertEqual(dict(self.product.bom_lines.values_list('component_id', 'quantity')),
                         {second.pk: Decimal('0.500'), added.pk: Decimal('3')})
        self.assertFalse(StockLedger.objects.exists())
