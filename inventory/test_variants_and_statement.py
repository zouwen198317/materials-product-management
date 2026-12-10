from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from accounts.models import Role, User
from . import models as m
from .customer_statement import TEMPLATE, statement_workbook


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class VariantsAndStatementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user('variant-admin', role=Role.ADMIN)
        cls.buyer = User.objects.create_user('variant-buyer', role=Role.PURCHASER)
        cls.raw = m.Category.objects.create(name='原料分类')
        cls.finished = m.Category.objects.create(name='成品分类', kind=m.ItemKind.FINISHED)
        cls.supplier = m.Supplier.objects.create(name='原料供应商', code='V-SUP')
        cls.item = m.Item.objects.create(category=cls.raw, name='电容', code='V-001', model_no='10uF', manufacturer='甲厂')
        cls.product = m.Item.objects.create(category=cls.finished, kind=m.ItemKind.FINISHED, name='转换器', code='P-001', model_no='24V')

    def test_table_confirms_variants_and_keeps_unique_codes(self):
        self.client.force_login(self.admin)
        url = reverse('table_form', args=['items'])
        data = dict(category=self.raw.pk, name='电容', code='V-002', model_no='10uF', manufacturer='甲厂', unit='个', min_stock=0, is_active='on')
        exact = self.client.post(url, data)
        self.assertEqual(exact.status_code, 409)
        self.assertEqual(exact.json()['duplicate']['id'], self.item.pk)
        data['spec'] = '直径 12 mm'
        different = self.client.post(url, data)
        self.assertEqual(different.status_code, 409)
        token = different.json()['confirm_variant']['token']
        self.assertEqual(self.client.post(url, data | {'variant_confirmation_token': token, 'spec': '直径 15 mm'}).status_code, 409)
        self.assertFalse(m.Item.objects.filter(code='V-002').exists())
        saved = self.client.post(url, data | {'variant_confirmation_token': token})
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertIn('直径 12 mm', saved.json()['label'])
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(m.Item.objects.filter(name='电容').count(), 2)
        self.assertEqual(self.client.post(f'{url}?id={saved.json()["id"]}', data | {'note': '备注'}).status_code, 200)

    def test_quick_raw_supports_supplier_variants(self):
        self.client.force_login(self.buyer)
        url = reverse('issue_quick_raw')
        data = dict(category=self.raw.pk, name='电容', model_no='10uF', unit='个', manufacturer='甲厂', supplier=self.supplier.pk)
        pending = self.client.post(url, data)
        self.assertEqual(pending.status_code, 409)
        token = pending.json()['confirm_variant']['token']
        saved = self.client.post(url, data | {'variant_confirmation_token': token})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(m.Item.objects.get(pk=saved.json()['id']).supplier, self.supplier)
        self.assertEqual(self.client.post(url, data).json()['duplicate']['id'], saved.json()['id'])

    def test_product_form_same_name_different_model(self):
        self.client.force_login(self.admin)
        url = reverse('product_create')
        data = dict(category=self.finished.pk, name='转换器', code='P-002', model_no='48V', unit='个', min_stock=0, is_active='on')
        response = self.client.post(url, data)
        self.assertContains(response, '确认同名档案')
        token = response.context['form'].variant_confirmation['token']
        self.assertEqual(self.client.post(url, data | {'variant_confirmation_token': token}).status_code, 302)
        self.assertEqual(m.Item.objects.get(code='P-002').kind, m.ItemKind.FINISHED)

    def test_import_respects_headers_and_requires_confirmation_for_variants(self):
        self.client.force_login(self.buyer)
        book = Workbook()
        book.active.append(['原料分类', '生产厂家', '技术参数', '原料名称', '原料编码', '供应商', '尺寸规格', '导热系数'])
        book.active.append([self.raw.name, '乙厂', '15 mm', '电容', 'V-IMPORT', self.supplier.name, '50×15 mm', '3 W/(m·K)'])
        contents = BytesIO()
        book.save(contents)
        url = reverse('import_items')
        for confirmed in ('', 'on'):
            file = SimpleUploadedFile('variants.xlsx', contents.getvalue())
            self.assertEqual(self.client.post(url, {'file': file, 'confirm_same_name': confirmed}).status_code, 302)
            self.assertEqual(m.Item.objects.filter(code='V-IMPORT').exists(), bool(confirmed))
        item = m.Item.objects.get(code='V-IMPORT')
        self.assertEqual((item.manufacturer, item.spec, item.supplier), ('乙厂', '15 mm', self.supplier))
        self.assertEqual((item.size_spec, item.thermal_conductivity), ('50×15 mm', '3 W/(m·K)'))

    def test_attribute_suggestions_and_counts_stay_in_their_catalog(self):
        self.item.thermal_conductivity = '2 W/(m·K)'
        self.item.save()
        self.product.thermal_conductivity = '5 W/(m·K)'
        self.product.save()
        self.client.force_login(self.admin)
        form = reverse('table_form', args=['items'])
        html = self.client.get(form).json()['html']
        self.assertIn('value="2 W/(m·K)"', html)
        self.assertNotIn('value="5 W/(m·K)"', html)
        data = dict(category=self.raw.pk, name='电容', code='V-THERM', model_no='10uF', manufacturer='甲厂',
                    unit='个', min_stock=0, is_active='on', thermal_conductivity='12 W/(m·K)', size_spec='5 mm')
        confirm = self.client.post(form, data)
        self.assertEqual(confirm.status_code, 409)
        self.assertEqual(self.client.post(form, data | {
            'variant_confirmation_token': confirm.json()['confirm_variant']['token']}).status_code, 200)
        self.assertContains(self.client.get(reverse('dashboard')), '按导热系数')
        raw_list = reverse('table_data', args=['items'])
        scope = {'category': self.raw.pk, 'group': 'thermal_conductivity'}
        payload = self.client.get(raw_list, scope).json()
        self.assertEqual({(x['label'], x['count']) for x in payload['groups']}, {('2 W/(m·K)', 1), ('12 W/(m·K)', 1)})
        exact = scope | {'thermal_conductivity': '2 W/(m·K)'}
        self.assertEqual(self.client.get(raw_list, exact).json()['count'], 1)
        export = self.client.get(raw_list, exact | {'format': 'xlsx'})
        values = list(load_workbook(BytesIO(export.content)).active.values)
        self.assertIn('导热系数', values[0])
        self.assertIn('2 W/(m·K)', values[1])
        self.assertNotIn('V-THERM', {row[0] for row in values})
        product = self.client.get(reverse('product_list'), {'q': '转换器', 'attr': 'thermal_conductivity', 'value': '5 W/(m·K)'})
        self.assertContains(product, '5 W/(m·K) · 1 条')
        self.assertEqual(product.context['page'].paginator.count, 1)
        self.assertNotContains(product, '12 W/(m·K)')

    def test_statement_scope_template_totals_and_print_permission(self):
        self.client.force_login(self.admin)
        customer = m.Customer.objects.create(name='客户甲', code='C-001')
        other = m.Customer.objects.create(name='其他客户', code='C-002')
        order = m.CustomerOrder.objects.create(order_no='SO-001', customer=customer, operator=self.admin, customer_po_no='PO-客户')
        m.CustomerOrderLine.objects.create(order=order, product=self.product, quantity=10, customer_item_code='=客户编码')
        for index, owner, day, price, discount in (
            (1, customer, date(2026, 9, 1), '2.25', '0.30'), (2, customer, date(2026, 9, 30), None, '0'),
            (3, other, date(2026, 9, 1), '888', '0'), (4, customer, date(2026, 10, 1), '999', '0'),
        ):
            shipment = m.OutboundOrder.objects.create(order_no=f'ST-{index}', customer=owner, operator=self.admin,
                outbound_type=m.OutboundKind.SALE, sales_order_no=order.order_no, discount=Decimal(discount), outbound_date=day)
            m.OutboundLine.objects.create(order=shipment, item=self.product, quantity=2, unit_price=price)
        url = reverse('customer_statement', args=[customer.pk])
        month = {'month': '2026-09'}
        report = self.client.get(reverse('customer_delivery_monthly_report'), month)
        self.assertContains(report, url + '?month=2026-09')
        html = self.client.get(url, month)
        self.assertEqual(html.context['total'], Decimal('4.20'))
        self.assertEqual(html.context['missing'], 1)
        export = self.client.get(url, month | {'fmt': 'xlsx'})
        sheet = load_workbook(BytesIO(b''.join(export.streaming_content))).active
        self.assertEqual((sheet['P11'].value, sheet['K12'].value, sheet['P12'].value, sheet['P12'].data_type),
                         ('产品编码', 'PO-客户', '=客户编码', 's'))
        self.assertEqual((sheet['AS12'].value, sheet['AS13'].value, sheet['AS14'].value, sheet['AS38'].value), (4.5, -0.3, None, 4.2))
        self.assertEqual(sheet['T38'].value, '肆元贰角')
        self.assertIn('$A$1:$AY$46', str(sheet.print_area))
        self.assertIsNone(load_workbook(TEMPLATE).active['G6'].value)
        workbook = load_workbook(statement_workbook(customer, date(2026, 9, 1), html.context['page'].object_list * 10))
        self.assertEqual(len(workbook.worksheets), 2)
        self.assertIn('42.00', workbook.worksheets[-1]['N39'].value)
        with patch('inventory.purchase_contract.workbook_to_pdf', return_value=b'%PDF-') as converter:
            response = self.client.get(url, month | {'fmt': 'print'})
            self.assertEqual(response['Content-Type'], 'application/pdf')
            self.assertEqual(load_workbook(converter.call_args.args[0]).active['AS38'].value, 4.2)
            self.client.force_login(self.buyer)
            for mode in ('', 'xlsx', 'print'):
                self.assertEqual(self.client.get(url, month | {'fmt': mode}).status_code, 403)
