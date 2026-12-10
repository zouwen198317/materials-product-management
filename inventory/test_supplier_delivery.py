from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import models as m
from .views import _today


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class SupplierDeliveryReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='report-supervisor', role='admin')
        cls.warehouse = users.create_user(username='report-warehouse', role='viewer', department='仓库部')
        cls.sales = users.create_user(username='report-sales', role='sales', department='业务部')
        cls.today = _today()
        cls.supplier = m.Supplier.objects.create(code='SD-SP', name='报表验证供应商')
        cls.item = m.Item.objects.create(code='SD-RAW', name='报表原料', model_no='档案规格', category=m.Category.objects.create(name='报表原料'))
        cls.purchase = m.PurchaseOrder.objects.create(supplier=cls.supplier, order_no='SD-PO', operator=cls.admin,
            operator_name='采购', status=m.PurchaseStatus.APPROVED, order_date=cls.today - timedelta(days=4))
        cls.line = m.PurchaseLine.objects.create(order=cls.purchase, item=cls.item, spec='采购规格', quantity=25, unit_price=Decimal('298.31'))
        cls.receipt = m.InboundOrder.objects.create(supplier=cls.supplier, order_no='SD-RK', receipt_no='SD-SENT-001',
            purchase_no=cls.purchase.order_no, operator=cls.admin, inbound_date=cls.today)
        cls.receipt_line = m.InboundLine.objects.create(order=cls.receipt, item=cls.item, quantity=7, unit_price=Decimal('298.31'))
        m.StockLedger.apply_inbound(cls.receipt, [cls.receipt_line], cls.admin)
        cls.receive = m.PurchaseMovement.objects.create(line=cls.line, kind='receive', state='posted', quantity=7,
            inbound=cls.receipt, event_date=cls.today, confirmed_at=timezone.now(), actor=cls.admin)
        cls.customer = m.Customer.objects.create(code='SD-CUSTOMER', name='不可混入的客户')
        outbound = m.OutboundOrder.objects.create(order_no='SD-OUT', delivery_no='CUSTOMER-TICKET', operator=cls.admin,
            customer=cls.customer, outbound_type=m.OutboundKind.SALE, outbound_date=cls.today)
        m.OutboundLine.objects.create(order=outbound, item=cls.item, quantity=5, unit_price=Decimal('78914.78'))
        cls.direct = m.PurchaseMovement.objects.create(line=cls.line, kind='direct', state='posted', quantity=5,
            outbound=outbound, source_reference='SD-DIRECT-002', event_date=cls.today - timedelta(days=9),
            confirmed_at=timezone.now(), customer=cls.customer, actor=cls.admin, sale_price=Decimal('78914.78'))
        for state in ('pending', 'void'):
            m.PurchaseMovement.objects.create(line=cls.line, kind='direct', state=state, quantity=9, event_date=cls.today,
                source_reference=f'SD-{state}', actor=cls.admin)
        legacy = m.InboundOrder.objects.create(supplier=cls.supplier, order_no='SD-LEGACY', receipt_no='SD-SENT-003',
            purchase_no='OLD-RELATED-BY-TEXT', operator=cls.admin, inbound_date=cls.today)
        cls.legacy_line = m.InboundLine.objects.create(order=legacy, item=cls.item, quantity=2)

    def setUp(self):
        self.client.force_login(self.admin)
        self.report = reverse('delivery_detail_report')

    def records(self, **query):
        response = self.client.get(self.report, query)
        self.assertEqual(response.status_code, 200)
        return [dict((key, value) for key, _, value in cells) for _, cells in response.context['entries']]

    def workbook(self, **query):
        response = self.client.get(self.report, {**query, 'fmt': 'xlsx'})
        self.assertEqual(response.status_code, 200)
        with BytesIO(b''.join(response.streaming_content)) as output:
            book = load_workbook(output)
            rows = list(book.active.values)
            book.close()
        return rows

    def test_received_and_direct_never_double_count_or_cross_with_customers(self):
        rows = self.records(filter_date='no')
        by_number = {row['delivery_no']: row for row in rows}
        self.assertEqual(set(by_number), {'SD-SENT-001', 'SD-SENT-003', 'SD-DIRECT-002'})
        self.assertEqual(by_number['SD-SENT-001']['open_qty'], Decimal(13))
        self.assertEqual(by_number['SD-SENT-001']['ordered'], Decimal(25))
        self.assertEqual(by_number['SD-DIRECT-002']['open_qty'], Decimal(13))
        self.assertIsNone(by_number['SD-SENT-003']['open_qty'])
        self.assertIsNone(by_number['SD-SENT-003']['ordered'])
        self.assertEqual(len(self.records()), 2)
        report = self.client.get(self.report, {'filter_date': 'no'})
        self.assertNotContains(report, self.customer.name)
        self.assertNotContains(report, '78914.78')
        customer_report = self.client.get(reverse('customer_delivery_detail_report'))
        self.assertContains(customer_report, 'CUSTOMER-TICKET')
        self.assertNotContains(customer_report, 'SD-SENT-001')

    def test_source_metadata_filter_excel_and_print_share_the_scope(self):
        stamp_text = f'{self.today:%Y-%m-%d}T13:24:37'
        data = {'is_gift': 'gift', 'legacy_code': '=1+1', 'delivered_at': stamp_text, 'unit_price': '0.154321',
                'tax_included_price': '0.174383', 'specification': '供应商规格'}
        path = reverse('supplier_delivery_fields', args=['receipt', self.receipt_line.pk])
        self.assertEqual(self.client.post(path, data).status_code, 302)
        self.assertContains(self.client.post(path, data), '明细已有更新', status_code=400)
        query = {'delivery_no': 'SENT-001', 'code': '=1+1', 'purchase_no': 'SD-PO'}
        row, = self.records(**query)
        self.assertEqual(row['gift'], '赠品')
        self.assertEqual(row['spec'], '供应商规格')
        self.assertEqual(row['ship_date'], stamp_text.replace('T', ' '))
        headers, result = self.workbook(**query)
        self.assertEqual(headers[1:5], ('是否赠品', '供应商名称', '采购订单号', '送货单号'))
        self.assertEqual(result[6], '=1+1')
        self.assertEqual(Decimal(str(result[12])), Decimal('0.174383'))
        self.assertContains(self.client.get(self.report, {**query, 'fmt': 'print'}), '供应商规格')
        self.assertEqual(m.StockLedger.objects.get(item=self.item).balance_after, 7)
        self.line.refresh_from_db()
        self.assertEqual(self.line.unit_price, Decimal('298.31'))

    def test_prices_are_removed_from_html_excel_print_and_updates_for_warehouse(self):
        self.client.force_login(self.warehouse)
        self.assertNotContains(self.client.get(self.report), '298.31')
        self.assertNotContains(self.client.get(self.report, {'fmt': 'print'}), '含税单价')
        rows = self.workbook(filter_date='no')
        self.assertNotIn('单价', rows[0])
        self.assertTrue(all(298.31 not in row for row in rows))
        path = reverse('supplier_delivery_fields', args=['receipt', self.receipt_line.pk])
        self.assertEqual(self.client.post(path, {'unit_price': '0.01'}).status_code, 403)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.get(self.report).status_code, 403)

    def test_date_basis_and_errors(self):
        period = f'{self.purchase.order_date:%Y/%m/%d} - {self.purchase.order_date:%Y/%m/%d}'
        self.assertEqual(len(self.records(dates=period, date_field='bought')), 2)
        self.assertEqual(self.records(dates=period, date_field='sent'), [])
        self.assertContains(self.client.get(self.report, {'dates': '2026/12/03 - 2026/12/02'}), '不能早于')

    def test_supplier_reconcile_uses_real_lines_and_preserves_back_filters(self):
        m.SupplierDeliveryData.objects.create(receipt_line=self.receipt_line, unit_price=Decimal('0.400000'),
            tax_included_price=Decimal('0.452000'), tax_rate=Decimal('13.00'), specification='供应商规格', legacy_code='SD-OLD')
        self.receipt_line.remark = '实收备注'
        self.receipt_line.save(update_fields=['remark'])
        report = reverse('delivery_reconcile_report')
        response = self.client.get(report, {'code': 'SD-OLD', 'supplier_code': 'sd-sp'})
        self.assertEqual(response.status_code, 200)
        (url, cells), = response.context['rows']
        values = {key: value for key, _, value in cells}
        self.assertEqual(values['date'], self.today)
        self.assertEqual(values['rate'], '13%')
        self.assertEqual(values['amount'], Decimal('2.80'))
        self.assertEqual(values['note'], '实收备注')
        self.assertEqual(values['spec'], '供应商规格')
        self.assertNotContains(response, self.customer.name)
        detail = self.client.get(url)
        self.assertContains(detail, '送货对账明细')
        self.assertContains(detail, reverse('inbound_detail', args=[self.receipt.pk]))
        self.assertContains(detail, reverse('purchase_detail', args=[self.purchase.pk]))
        self.assertIn('supplier_code=sd-sp', detail.context['back_url'])
        customer = self.client.get(reverse('customer_delivery_reconcile_report'))
        self.assertContains(customer, 'CUSTOMER-TICKET')
        self.assertNotContains(customer, self.supplier.name)

    def test_reconcile_print_excel_and_direct_row_preserve_scope(self):
        report = reverse('delivery_reconcile_report')
        query = {'supplier_code': self.supplier.code, 'dates': ''}
        response = self.client.get(report, query)
        self.assertEqual(response.context['page'].paginator.count, 3)
        self.assertContains(response, 'SD-DIRECT-002')
        self.assertNotContains(response, 'CUSTOMER-TICKET')
        path = reverse('delivery_reconcile_detail', args=['direct', self.direct.pk])
        self.assertContains(self.client.get(path), '供应商直发')
        self.assertIsNone(self.client.get(path).context['values']['rate'])
        self.assertContains(self.client.get(report, {**query, 'fmt': 'print'}), 'SD-DIRECT-002')
        excel = self.client.get(report, {**query, 'fmt': 'xlsx'})
        with BytesIO(b''.join(excel.streaming_content)) as output:
            workbook = load_workbook(output)
            rows = list(workbook.active.values)
            workbook.close()
        self.assertEqual(rows[0], ('序号', '供应商', '日期', '送货单', '订单号', '数量', '单位', '单价', '税率',
                                   '金额', '物料编码', '名称', '规格', '备注'))
        self.assertEqual(len(rows), 4)
        self.assertEqual(self.client.get(report, {'supplier_code': 'none'}).context['page'].paginator.count, 0)
        self.assertContains(self.client.get(report, {'dates': 'invalid'}), '请输入起止日期')

    def test_reconcile_acl_covers_rows_print_and_excel(self):
        report = reverse('delivery_reconcile_report')
        detail = reverse('delivery_reconcile_detail', args=['receipt', self.receipt_line.pk])
        self.assertEqual(self.client.get(reverse('delivery_reconcile_detail', args=['bad', self.receipt_line.pk])).status_code, 404)
        for user in (self.sales, self.warehouse):
            self.client.force_login(user)
            for params in ({}, {'fmt': 'xlsx'}, {'fmt': 'print'}):
                self.assertEqual(self.client.get(report, params).status_code, 403)
            self.assertEqual(self.client.get(detail).status_code, 403)
