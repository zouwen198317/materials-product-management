from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from . import models as m
from .views import _today
from .views_workspaces import REFERENCE_TILES


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class WorkspacePortalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='portal-admin', role='admin')
        cls.warehouse = users.create_user(username='portal-warehouse', role='viewer', department='仓库部')
        cls.buyer = users.create_user(username='portal-buyer', role='purchaser', department='采购部')
        cls.engineer = users.create_user(username='portal-engineer', role='engineer', department='工程部')
        cls.customer = m.Customer.objects.create(code='CL-1', name='对账测试客户')
        cls.supplier = m.Supplier.objects.create(code='SUP-1', name='来料测试供应商')
        finished_category = m.Category.objects.create(name='成品分类', kind=m.ItemKind.FINISHED)
        raw_category = m.Category.objects.create(name='原料分类')
        cls.finished = m.Item.objects.create(code='FG-1', name='测试成品', unit='件', category=finished_category, kind=m.ItemKind.FINISHED)
        cls.raw = m.Item.objects.create(code='MT-1', name='测试原料', unit='千克', category=raw_category)
        cls.today = _today()
        cls.order = m.CustomerOrder.objects.create(order_no='CO-PORTAL', customer=cls.customer, operator=cls.admin,
            status=m.CustomerOrderStatus.FORMAL, delivery_due_date=cls.today - timedelta(days=2))
        m.CustomerOrderLine.objects.create(order=cls.order, product=cls.finished, quantity=10)
        for number, quantity, sample in (('SH-PORTAL-1', 3, False), ('SH-PORTAL-2', 5, True)):
            doc = m.OutboundOrder.objects.create(order_no=number, delivery_no=number, operator=cls.admin,
                customer=cls.customer, outbound_type=m.OutboundKind.SALE, sales_order_no=cls.order.order_no,
                outbound_date=cls.today, is_sample=sample)
            m.OutboundLine.objects.create(order=doc, item=cls.finished, quantity=quantity, unit_price=20)
            if not sample:
                cls.delivery = doc
        incoming = m.InboundOrder.objects.create(order_no='RK-PORTAL', supplier=cls.supplier,
                                                   operator=cls.admin, inbound_date=cls.today)
        cls.line = m.InboundLine.objects.create(order=incoming, item=cls.raw, quantity=5, unit_price=12)

    def setUp(self):
        self.client.force_login(self.admin)

    def test_every_reference_tile_opens_and_old_module_list_stays(self):
        response = self.client.get(reverse('workspace_home'))
        self.assertTemplateUsed(response, 'inventory/workspace_portal.html')
        self.assertTemplateUsed(response, 'inventory/_sidebar.html')
        self.assertTemplateUsed(response, 'inventory/_workspace_tabs.html')
        self.assertContains(response, '所有模块')
        self.assertContains(response, '个人信息平台')
        self.assertContains(response, '部门信息平台')
        tiles = response.context['reference_tiles']
        self.assertEqual([tile['label'] for tile in tiles], [label for label, _ in REFERENCE_TILES])
        self.assertTrue(all(group['links'] for section in response.context['other_sections'] for group in section['groups']))
        for tile in tiles:
            with self.subTest(label=tile['label']):
                self.assertContains(response, f'class="portal-tile" href="{tile["url"]}"', count=1)
                self.assertEqual(self.client.get(tile['url']).status_code, 200)
        self.assertTemplateUsed(self.client.get(reverse('all_modules')), 'inventory/workspace.html')

    def test_sidebar_and_message_panels_survive_business_navigation(self):
        for route in (reverse('workspace_home'), reverse('all_modules'),
                      reverse('department_workspace', args=['business']), reverse('customer_order_list'),
                      reverse('table_page', args=['customer-purchase-plans']), reverse('delivery_list'),
                      reverse('delivery_monthly_report')):
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertTemplateUsed(response, 'inventory/_sidebar.html')
                self.assertContains(response, '个人信息箱')
                self.assertContains(response, '部门信息面板')
                self.assertIn('production', {department['code'] for department in response.context['available_departments']})

        self.client.force_login(self.buyer)
        home = self.client.get(reverse('workspace_home'))
        self.assertContains(home, '采购部信息面板')
        self.assertNotContains(home, '业务部信息面板')
        for route in (reverse('department_messages', args=['procurement']), reverse('internal_inbox')):
            box = self.client.get(route)
            self.assertContains(box, '发起签核')
        self.assertContains(self.client.get(reverse('internal_inbox'), {'tab': 'sign'}), '待签核')
        self.assertEqual(self.client.get(reverse('department_messages', args=['business'])).status_code, 403)

    def test_shortcuts_use_existing_chinese_module_entries(self):
        home = self.client.get(reverse('workspace_home'))
        for shortcut in ('WMS', 'QMS', 'SRM'):
            self.assertNotContains(home, f'>{shortcut}<')
        for label, path in (('库存总览（原料与成品）', reverse('stock_report')),
                            ('供应商列表', reverse('supplier_list')), ('产品测试', reverse('product_test_list'))):
            self.assertContains(home, f'href="{path}">{label}</a>')
            self.assertEqual(self.client.get(path).status_code, 200)
        shipper = get_user_model().objects.create_user(username='portal-shipper', role='viewer', department='发货部')
        self.client.force_login(shipper)
        shipping = self.client.get(reverse('department_workspace', args=['shipping']))
        self.assertContains(shipping, f'href="{reverse("stock_report")}">库存总览（原料与成品）</a>')
        self.assertEqual(self.client.get(reverse('stock_report')).status_code, 200)

    def test_material_arrival_tile_opens_supplier_receipts(self):
        url = reverse('inbound_list')
        home = self.client.get(reverse('workspace_home'))
        tile = next(tile for tile in home.context['reference_tiles'] if tile['url'] == url)
        self.assertEqual(tile['label'], '物料到货')
        self.assertContains(home, '<span>物料到货</span>')
        response = self.client.get(url, {'supplier': self.supplier.pk})
        self.assertContains(response, '<h2>物料到货</h2>')
        self.assertContains(response, '供应商来料入库（采购入库单）')
        self.assertContains(response, self.line.order.order_no)
        self.assertContains(response, self.raw.name)
        print_view = self.client.get(url, {'supplier': self.supplier.pk, 'format': 'print'})
        self.assertEqual(print_view.context['table_title'], '采购入库单')

    def test_overdue_counts_formal_shipments_only(self):
        response = self.client.get(reverse('overdue_delivery_report'))
        row, _ = response.context['rows'][0]
        self.assertEqual(row[:4], ('CO-PORTAL', self.customer.name, self.finished.code, self.finished.name))
        self.assertEqual(row[6:], (Decimal(10), Decimal(3), Decimal(7), 2))

    def test_monthly_export_print_and_money_permission(self):
        path = reverse('customer_delivery_monthly_report')
        month = self.today.strftime('%Y-%m')
        response = self.client.get(path, {'fmt': 'xlsx', 'month': month, 'q': self.customer.name})
        workbook = load_workbook(BytesIO(b''.join(response.streaming_content)))
        self.assertEqual(tuple(cell.value for cell in workbook.active[2]),
                         (self.customer.name, month, 2, 160, 0, 160, 0))
        workbook.close()
        response = self.client.get(path, {'fmt': 'print', 'month': month})
        self.assertTrue(response.context['printing'])
        self.client.force_login(self.warehouse)
        self.assertNotContains(self.client.get(reverse('workspace_home')), '月度对账单')
        self.assertEqual(self.client.get(path).status_code, 403)
        detail = self.client.get(reverse('customer_delivery_detail_report'))
        self.assertContains(detail, self.finished.name)
        self.assertNotContains(detail, '应收（人民币）')

    def test_supplier_return_records_and_counting_do_not_post_stock(self):
        self.client.force_login(self.buyer)
        self.assertContains(self.client.get(reverse('workspace_home')), '送货单对账')
        self.assertNotContains(self.client.get(reverse('workspace_home')), '客户送货对账')
        self.assertEqual(self.client.get(reverse('customer_delivery_reconcile_report')).status_code, 403)
        self.assertContains(self.client.get(reverse('incoming_count_report')), '实点数量')
        stock = m.StockLedger.objects.count()
        path = reverse('table_form', args=['supplier-returns'])
        data = {'reference': 'RETURN-1', 'receipt_line': self.line.pk, 'return_date': self.today,
                'quantity': '6', 'status': 'pending', 'reason': '测试'}
        self.assertEqual(self.client.post(path, data).status_code, 400)
        data['quantity'] = '2'
        self.assertEqual(self.client.post(path, data).status_code, 200)
        self.assertEqual(m.SupplierReturnRecord.objects.get().quantity, 2)
        self.assertEqual(m.StockLedger.objects.count(), stock)

    @patch('inventory.views_workspace_reports.run')
    def test_carton_number_range_and_acl(self, encoder):
        encoder.return_value.stdout = b'\x89PNG\r\n\x1a\n'
        path = reverse('delivery_carton_labels')
        response = self.client.get(path, {'delivery_no': self.delivery.delivery_no, 'start': 3, 'count': 2})
        self.assertEqual([label[0] for label in response.context['labels']], [3, 4])
        image = response.context['labels'][0][2]
        response = self.client.get(image)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertIn(f'--data=JBR-{self.delivery.pk}-0003', encoder.call_args.args[0])
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.get(image).status_code, 403)
