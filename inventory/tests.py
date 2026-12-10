from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import (AssemblyOrder, BomLine, Category, Customer, InboundLine,
                     InboundOrder, Item, ItemKind, LedgerType, OutboundLine,
                     CustomerOrder, CustomerOrderStatus, ItemPriceHistory,
                     OutboundOrder, OutboundKind, Receipt,
                     Supplier, SupplierPayment, StockLedger,
                     last_purchase_price)
from .pricing import inventory_value, item_purchase_price_map
from .views_payable import SupplierPaymentForm
from .views_sales import DeliveryForm, ReceiptForm
from .line_forms import InboundLineForm, OutboundLineForm


class InventoryPriceHistoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='buyer', password='test', role='admin')
        self.category = Category.objects.create(name='测试分类')
        self.item = Item.objects.create(
            category=self.category, code='T-001', name='测试物料')

    def inbound(self, order_no, inbound_date, price, quantity=1):
        order = InboundOrder.objects.create(
            order_no=order_no, inbound_date=inbound_date, operator=self.user)
        return InboundLine.objects.create(
            order=order, item=self.item, quantity=quantity,
            unit_price=Decimal(price))

    def test_item_current_price_tracks_latest_dated_inbound(self):
        self.inbound('IN-OLD', date(2026, 1, 1), '10.00')
        newest = self.inbound('IN-NEW', date(2026, 2, 1), '12.50')
        self.item.refresh_from_db()
        self.assertEqual(self.item.purchase_price, Decimal('12.50'))
        self.assertEqual(self.item.purchase_price_date, date(2026, 2, 1))

        newest.delete()
        self.item.refresh_from_db()
        self.assertEqual(self.item.purchase_price, Decimal('10.00'))
        self.assertEqual(self.item.purchase_price_date, date(2026, 1, 1))

    def test_current_reference_price_clears_after_last_priced_inbound_is_deleted(self):
        line = self.inbound('IN-LAST', date(2026, 1, 1), '10.00')
        line.order.delete()
        self.item.refresh_from_db()
        self.assertIsNone(self.item.purchase_price)
        self.assertIsNone(self.item.purchase_price_date)

    def test_changing_project_issue_item_refreshes_cost_snapshot(self):
        other = Item.objects.create(
            category=self.category, code='T-002', name='另一物料')
        self.inbound('IN-PRICE-A', date(2026, 1, 1), '10.00')
        order_b = InboundOrder.objects.create(
            order_no='IN-PRICE-B', inbound_date=date(2026, 1, 2), operator=self.user)
        InboundLine.objects.create(
            order=order_b, item=other, quantity=1, unit_price=Decimal('20.00'))
        issue = OutboundOrder.objects.create(
            order_no='OUT-PRICE-SWAP', outbound_type=OutboundKind.PROJECT,
            outbound_date=date(2026, 1, 3), operator=self.user)
        line = OutboundLine.objects.create(order=issue, item=self.item, quantity=1)
        self.assertEqual(line.unit_price, Decimal('10.00'))
        line.item = other
        line.save()
        self.assertEqual(line.unit_price, Decimal('20.00'))

    def test_payment_forms_reject_zero_negative_and_overpayment(self):
        sale = OutboundOrder.objects.create(
            order_no='SALE-VALIDATE', outbound_type=OutboundKind.SALE,
            outbound_date=date(2026, 2, 1), operator=self.user)
        OutboundLine.objects.create(
            order=sale, item=self.item, quantity=1, unit_price=Decimal('100.00'))
        self.assertFalse(ReceiptForm({'receipt_date': '2026-02-02', 'amount': '0'}, order=sale).is_valid())
        self.assertFalse(ReceiptForm({'receipt_date': '2026-02-02', 'amount': '-1'}, order=sale).is_valid())
        self.assertFalse(ReceiptForm({'receipt_date': '2026-02-02', 'amount': '100.01'}, order=sale).is_valid())
        self.assertTrue(ReceiptForm({'receipt_date': '2026-02-02', 'amount': '100'}, order=sale).is_valid())


        purchase = InboundOrder.objects.create(
            order_no='PURCHASE-VALIDATE', inbound_date=date(2026, 2, 1), operator=self.user)
        InboundLine.objects.create(
            order=purchase, item=self.item, quantity=1, unit_price=Decimal('100.00'))
        self.assertFalse(SupplierPaymentForm({'pay_date': '2026-02-02', 'amount': '100.01'}, order=purchase).is_valid())
        self.assertTrue(SupplierPaymentForm({'pay_date': '2026-02-02', 'amount': '100'}, order=purchase).is_valid())


    def test_line_forms_reject_negative_prices_and_delivery_discount_over_total(self):
        inbound = InboundLineForm({
            'item': str(self.item.pk), 'quantity': '1', 'unit_price': '-0.01',
            'remark': '',
        })
        self.assertFalse(inbound.is_valid())

        outbound = OutboundLineForm({
            'item': str(self.item.pk), 'quantity': '1', 'unit_price': '-0.01',
            'remark': '',
        })
        self.assertFalse(outbound.is_valid())

        customer = Customer.objects.create(code='C-DISCOUNT', name='优惠测试客户')
        sale = OutboundOrder.objects.create(
            order_no='SALE-DISCOUNT-VALIDATE', outbound_type=OutboundKind.SALE,
            outbound_date=date(2026, 2, 1), operator=self.user,
            customer=customer)
        OutboundLine.objects.create(
            order=sale, item=self.item, quantity=1, unit_price=Decimal('100.00'))
        form = DeliveryForm({
            'customer': str(customer.pk), 'sales_order_no': '', 'delivery_no': '',
            'outbound_date': '2026-02-01', 'contact_person': '',
            'contact_phone': '', 'delivery_address': '', 'discount': '101.00',
        }, instance=sale)
        self.assertFalse(form.is_valid())

    def test_delivery_edit_cannot_reassign_customer_or_reduce_total_below_receipts(self):
        customer = Customer.objects.create(code='C-EDIT-A', name='原客户')
        another_customer = Customer.objects.create(code='C-EDIT-B', name='新客户')
        sale = OutboundOrder.objects.create(
            order_no='SALE-EDIT-RECEIPT', outbound_type=OutboundKind.SALE,
            outbound_date=date(2026, 2, 1), operator=self.user,
            customer=customer)
        OutboundLine.objects.create(
            order=sale, item=self.item, quantity=1, unit_price=Decimal('100.00'))
        Receipt.objects.create(
            order=sale, receipt_date=date(2026, 2, 2), amount=Decimal('50.00'))
        self.client.force_login(self.user)
        url = reverse('delivery_edit', args=[sale.pk])

        response = self.client.post(url, {
            'customer': str(another_customer.pk), 'sales_order_no': '',
            'delivery_no': sale.delivery_no, 'outbound_date': '2026-02-01',
            'contact_person': '', 'contact_phone': '', 'delivery_address': '',
            'discount': '0.00',
        })
        self.assertContains(response, '已有收款记录，不能更换客户')
        sale.refresh_from_db()
        self.assertEqual(sale.customer, customer)

        response = self.client.post(url, {
            'customer': str(customer.pk), 'sales_order_no': '',
            'delivery_no': sale.delivery_no, 'outbound_date': '2026-02-01',
            'contact_person': '', 'contact_phone': '', 'delivery_address': '',
            'discount': '60.00',
        })
        self.assertContains(response, '修改后的送货应收金额')
        self.assertContains(response, '不能低于已收金额')
        sale.refresh_from_db()
        self.assertEqual(sale.discount, Decimal('0.00'))

    def test_inbound_edit_cannot_reassign_supplier_or_reduce_total_below_payments(self):
        supplier = Supplier.objects.create(code='S-EDIT-A', name='原供应商')
        another_supplier = Supplier.objects.create(code='S-EDIT-B', name='新供应商')
        purchase = InboundOrder.objects.create(
            order_no='IN-EDIT-PAYMENT', inbound_date=date(2026, 2, 1),
            operator=self.user, supplier=supplier)
        line = InboundLine.objects.create(
            order=purchase, item=self.item, quantity=1,
            unit_price=Decimal('100.00'))
        SupplierPayment.objects.create(
            order=purchase, pay_date=date(2026, 2, 2), amount=Decimal('50.00'))
        self.client.force_login(self.user)
        url = reverse('inbound_edit', args=[purchase.pk])

        def payload(supplier_id, unit_price):
            return {
                'supplier': str(supplier_id), 'supplier_new': '',
                'purchase_no': '', 'receipt_no': '', 'inbound_date': '2026-02-01',
                'note': '', 'lines-TOTAL_FORMS': '4', 'lines-INITIAL_FORMS': '1',
                'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-id': str(line.pk), 'lines-0-item': str(self.item.pk),
                'lines-0-quantity': '1', 'lines-0-unit_price': unit_price,
                'lines-0-remark': '',
            }

        response = self.client.post(url, payload(another_supplier.pk, '100.00'))
        self.assertContains(response, '已有付款记录，不能更换供应商')
        purchase.refresh_from_db()
        self.assertEqual(purchase.supplier, supplier)

        response = self.client.post(url, payload(supplier.pk, '40.00'))
        self.assertContains(response, '修改后的入库金额')
        line.refresh_from_db()
        self.assertEqual(line.unit_price, Decimal('100.00'))

    def test_fractional_bom_consumption_is_posted_without_rounding(self):
        product = Item.objects.create(
            category=self.category, code='T-FRAC-P', name='小数生产成品',
            kind=ItemKind.FINISHED)
        StockLedger._post(
            item=self.item, change_qty=Decimal('1.000'),
            ledger_type=LedgerType.ADJUST, ref_type='test', ref_no='OPEN-FRAC',
            operator=self.user)
        BomLine.objects.create(
            product=product, component=self.item, quantity=Decimal('0.500'))
        order = AssemblyOrder.objects.create(
            order_no='ASM-FRACTIONAL', product=product,
            quantity=Decimal('1.000'), operator=self.user)

        StockLedger.apply_assembly(order, operator=self.user)

        self.assertEqual(self.item.current_stock, Decimal('0.500'))
        self.assertEqual(product.current_stock, Decimal('1.000'))

    def test_delivery_with_receipts_cannot_be_deleted_cascading_payment_history(self):
        sale = OutboundOrder.objects.create(
            order_no='SALE-KEEP-RECEIPT', outbound_type=OutboundKind.SALE,
            outbound_date=date(2026, 2, 1), operator=self.user)
        OutboundLine.objects.create(
            order=sale, item=self.item, quantity=1, unit_price=Decimal('100.00'))
        receipt = Receipt.objects.create(
            order=sale, receipt_date=date(2026, 2, 2), amount=Decimal('50.00'))
        self.client.force_login(self.user)

        response = self.client.post(reverse('delivery_delete', args=[sale.pk]))

        self.assertRedirects(response, reverse('delivery_list'))
        self.assertTrue(OutboundOrder.objects.filter(pk=sale.pk).exists())
        self.assertTrue(Receipt.objects.filter(pk=receipt.pk).exists())

    def test_inbound_with_payments_cannot_be_deleted_cascading_payment_history(self):
        purchase = InboundOrder.objects.create(
            order_no='PURCHASE-KEEP-PAYMENT', inbound_date=date(2026, 2, 1),
            operator=self.user)
        InboundLine.objects.create(
            order=purchase, item=self.item, quantity=1,
            unit_price=Decimal('100.00'))
        payment = SupplierPayment.objects.create(
            order=purchase, pay_date=date(2026, 2, 2),
            amount=Decimal('50.00'))
        self.client.force_login(self.user)

        response = self.client.post(reverse('inbound_delete', args=[purchase.pk]))

        self.assertRedirects(response, reverse('inbound_list'))
        self.assertTrue(InboundOrder.objects.filter(pk=purchase.pk).exists())
        self.assertTrue(SupplierPayment.objects.filter(pk=payment.pk).exists())

    def test_stock_report_excludes_void_documents_and_separates_adjustments(self):
        from io import BytesIO

        from openpyxl import load_workbook

        wrong = InboundOrder.objects.create(
            order_no='IN-WRONG-FLOW', inbound_date=date(2026, 2, 1),
            operator=self.user)
        wrong_line = InboundLine.objects.create(
            order=wrong, item=self.item, quantity=10)
        StockLedger.apply_inbound(wrong, [wrong_line], operator=self.user)
        self.client.force_login(self.user)
        self.client.post(reverse('inbound_delete', args=[wrong.pk]))

        valid_inbound = InboundOrder.objects.create(
            order_no='IN-VALID-FLOW', inbound_date=date(2026, 2, 2),
            operator=self.user)
        valid_line = InboundLine.objects.create(
            order=valid_inbound, item=self.item, quantity=8)
        StockLedger.apply_inbound(valid_inbound, [valid_line], operator=self.user)
        valid_line.quantity = 6
        valid_line.save()
        StockLedger.apply_inbound_fix(
            valid_inbound, {self.item.pk: -2}, operator=self.user)
        issue = OutboundOrder.objects.create(
            order_no='OUT-VALID-FLOW', outbound_type=OutboundKind.PROJECT,
            outbound_date=date(2026, 2, 3), operator=self.user)
        issue_line = OutboundLine.objects.create(
            order=issue, item=self.item, quantity=3)
        StockLedger.apply_outbound(issue, [issue_line], operator=self.user)
        issue_line.quantity = 2
        issue_line.save()
        StockLedger._post(
            item=self.item, change_qty=1, ledger_type=LedgerType.ADJUST,
            ref_type='issue_edit', ref_id=issue.pk, ref_no=issue.order_no,
            operator=self.user, note='领料单明细更正')
        StockLedger._post(
            item=self.item, change_qty=2, ledger_type=LedgerType.ADJUST,
            ref_type='stocktake', ref_no='ST-1', operator=self.user,
            note='盘点差异')

        response = self.client.get(reverse('table_data', args=['stock']))
        payload = response.json()
        row = next(row['values'] for row in payload['rows']
                   if row['values']['code'] == self.item.code)
        self.assertEqual(tuple(Decimal(row[name]) for name in
                               ('valid_in', 'valid_out', 'adjustments')),
                         (Decimal('6'), Decimal('2'), Decimal('2')))
        self.assertEqual(Decimal(row['stock']), Decimal('6'))
        self.assertContains(self.client.get(reverse('stock_report')),
                            '冲销/更正/盘点')

        exported = self.client.get(reverse('export_stock'))
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        sheet = workbook.active
        headers = [cell.value for cell in sheet[1]]
        self.assertIn('更正/盘点净调整', headers)
        self.assertEqual([sheet.cell(2, col).value for col in (7, 8, 9, 10, 11)],
                         [0, 6, 2, 2, 6])


    def test_weighted_reference_price_and_inventory_value(self):
        self.inbound('IN-A', date(2026, 1, 1), '10.00', quantity=2)
        self.inbound('IN-B', date(2026, 2, 1), '16.00', quantity=1)
        prices = item_purchase_price_map([self.item.pk])[self.item.pk]
        self.assertEqual(prices['average_price'], Decimal('12.00'))
        self.assertEqual(prices['latest_price'], Decimal('16.00'))
        self.assertEqual(inventory_value(3, prices['average_price']), Decimal('36.00'))
        self.assertEqual(last_purchase_price(self.item.pk, date(2026, 1, 15)), Decimal('10.00'))

    def test_manual_price_confirmation_clears_warning_until_new_abnormal_inbound(self):
        self.inbound('IN-BASE', date(2026, 1, 1), '100.00')
        latest = self.inbound('IN-HIGH', date(2026, 2, 1), '200.00')
        StockLedger.apply_inbound(latest.order, [latest], operator=self.user)
        self.client.force_login(self.user)

        prices = item_purchase_price_map([self.item.pk])
        self.assertTrue(prices[self.item.pk]['price_warning'])
        items = reverse('table_data', args=['items'])
        values = self.client.get(items).json()['rows'][0]['values']
        self.assertEqual(values['price_warning'], '价差超限，请核对')
        stock = self.client.get(reverse('table_data', args=['stock'])).json()['rows'][0]['values']
        self.assertNotIn('price_warning', stock)

        ItemPriceHistory.objects.create(
            item=self.item, unit_price=Decimal('200.00'),
            effective_date=date(2026, 2, 1),
            source=ItemPriceHistory.Source.MANUAL,
            changed_by=self.user,
        )
        self.assertFalse(item_purchase_price_map([self.item.pk])[
            self.item.pk]['price_warning'])
        values = self.client.get(items).json()['rows'][0]['values']
        self.assertEqual(values['price_warning'], '正常')

        self.inbound('IN-NEW-HIGH', date(2026, 3, 1), '400.00')
        self.assertTrue(item_purchase_price_map([self.item.pk])[
            self.item.pk]['price_warning'])

    def test_project_issue_snapshots_price_at_issue_date(self):
        self.inbound('IN-A', date(2026, 1, 1), '10.00')
        self.inbound('IN-B', date(2026, 3, 1), '18.00')
        order = OutboundOrder.objects.create(
            order_no='OUT-OLD', outbound_type=OutboundKind.PROJECT,
            outbound_date=date(2026, 2, 1), operator=self.user)
        line = OutboundLine.objects.create(
            order=order, item=self.item, quantity=1)
        self.assertEqual(line.unit_price, Decimal('10.00'))

    def test_reference_prices_and_grouped_stock_valuation_have_separate_tables(self):
        line = self.inbound('IN-PRICE', date(2026, 2, 1), '900.00', quantity=2)
        StockLedger.apply_inbound(line.order, [line], operator=self.user)
        self.client.force_login(self.user)
        items = self.client.get(reverse('table_data', args=['items']), {'code': self.item.code}).json()
        profile = items['rows'][0]['values']
        self.assertEqual(profile['purchase_price'], '900.00')
        self.assertEqual(profile['purchase_price_date'], '2026-02-01')
        self.assertNotIn('inventory_value', profile)

        categories = self.client.get(reverse('table_data', args=['categories'])).json()
        self.assertNotIn('category_inventory_value', [column['key'] for column in categories['columns']])

        stock = self.client.get(reverse('table_data', args=['stock']), {
            'kind': ItemKind.PURCHASED, 'category': self.category.pk, 'group': 'category',
        }).json()
        row = next(r['values'] for r in stock['rows'] if r['values']['code'] == self.item.code)
        self.assertEqual(row['average_price'], '900.00')
        self.assertEqual(row['inventory_value'], '1800.00')
        self.assertEqual(stock['groups'][0]['totals']['inventory_value']['value'], '1800.00')

    def test_bulk_delete_controls_are_enabled_only_for_admins(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'data-admin-bulk-delete="true"')
        self.assertContains(response, '批量删除')
        self.assertContains(response, '全选本表可删除记录')

        viewer = get_user_model().objects.create_user(
            username='viewer', password='test', role='viewer')
        self.client.force_login(viewer)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'data-admin-bulk-delete="false"')

    def test_admin_deleting_receipt_recalculates_delivery_received_amount(self):
        customer = Customer.objects.create(code='C-REC', name='收款客户')
        order = OutboundOrder.objects.create(
            order_no='SALE-REC', outbound_type=OutboundKind.SALE,
            customer=customer, operator=self.user, received_amount=Decimal('50.00'))
        receipt = Receipt.objects.create(
            order=order, amount=Decimal('50.00'), operator=self.user)
        self.client.force_login(self.user)

        response = self.client.post(reverse('receipt_delete', args=[receipt.pk]))

        self.assertRedirects(response, reverse('delivery_detail', args=[order.pk]))
        self.assertFalse(Receipt.objects.filter(pk=receipt.pk).exists())
        order.refresh_from_db()
        self.assertEqual(order.received_amount, Decimal('0'))

    def test_price_history_page_renders_and_keeps_price_permission(self):
        self.inbound('IN-HISTORY', date(2026, 2, 1), '900.00', quantity=2)
        url = reverse('item_price_history', args=[self.item.pk])
        self.client.force_login(self.user)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '完整价格变更记录')
        self.assertContains(response, '900.00')

        viewer = get_user_model().objects.create_user(
            username='price-viewer', password='test', role='viewer')
        self.client.force_login(viewer)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)

    def test_inbound_list_shows_unit_price_only_to_purchase_price_viewers(self):
        supplier = Supplier.objects.create(name='测试供应商')
        order = InboundOrder.objects.create(
            order_no='IN-LIST', supplier=supplier, operator=self.user)
        InboundLine.objects.create(
            order=order, item=self.item, quantity=2,
            unit_price=Decimal('25.00'))
        self.client.force_login(self.user)
        response = self.client.get(reverse('inbound_list'))
        self.assertEqual(response.status_code, 200)
        payload = self.client.get(reverse('table_data', args=['inbound'])).json()
        row = next(row for row in payload['rows']
                   if row['values']['order_no'] == 'IN-LIST')
        self.assertEqual(row['values']['amount'], '50.00')
        self.assertEqual(row['lines'][0]['price'], '25.00')

        viewer = get_user_model().objects.create_user(
            username='viewer', password='test', role='viewer')
        self.client.force_login(viewer)
        response = self.client.get(reverse('inbound_list'))
        self.assertEqual(response.status_code, 200)
        payload = self.client.get(reverse('table_data', args=['inbound'])).json()
        row = next(row for row in payload['rows']
                   if row['values']['order_no'] == 'IN-LIST')
        self.assertIsNone(row['lines'][0]['price'])
        self.assertNotIn('amount', row['values'])

    def test_inbound_create_can_add_supplier_inline(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('inbound_create'), {
            'supplier': '', 'supplier_new': '现场新增供应商',
            'purchase_no': 'PO-NEW', 'receipt_no': 'DN-NEW',
            'inbound_date': '2026-03-01', 'note': '',
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-item': str(self.item.pk), 'lines-0-quantity': '2',
            'lines-0-unit_price': '30.00', 'lines-0-remark': '',
        })
        self.assertEqual(response.status_code, 302)
        supplier = Supplier.objects.get(name='现场新增供应商')
        saved = InboundOrder.objects.get(supplier=supplier)
        self.assertEqual(saved.lines.get().unit_price, Decimal('30.00'))

    def test_supplier_detail_separates_purchase_and_related_issue_records(self):
        supplier = Supplier.objects.create(name='详情供应商')
        order = InboundOrder.objects.create(
            order_no='IN-SUP', supplier=supplier, operator=self.user)
        InboundLine.objects.create(
            order=order, item=self.item, quantity=1,
            unit_price=Decimal('40.00'))
        self.client.force_login(self.user)
        response = self.client.get(reverse('supplier_detail', args=[supplier.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '采购入库记录')
        self.assertContains(response, '相关物料领用记录')
        self.assertContains(response, '¥40.00')

    def test_correcting_inbound_price_preserves_inactive_history(self):
        line = self.inbound('IN-CORRECT', date(2026, 3, 1), '10.00')
        line.unit_price = Decimal('12.00')
        line.save()
        events = list(ItemPriceHistory.objects.filter(item=self.item)
                      .order_by('id'))
        self.assertEqual(len(events), 2)
        self.assertFalse(events[0].active)
        self.assertTrue(events[1].active)
        self.item.refresh_from_db()
        self.assertEqual(self.item.purchase_price, Decimal('12.00'))

    def test_issue_detail_edit_updates_stock_by_delta(self):
        from projects.models import Project

        inbound = InboundOrder.objects.create(
            order_no='IN-STOCK-EDIT', inbound_date=date(2026, 3, 1),
            operator=self.user)
        received = InboundLine.objects.create(
            order=inbound, item=self.item, quantity=5,
            unit_price=Decimal('10.00'))
        StockLedger.apply_inbound(inbound, [received], operator=self.user)
        project = Project.objects.create(code='PR-EDIT', name='可编辑领料项目')
        issue = OutboundOrder.objects.create(
            order_no='OUT-EDIT', outbound_type=OutboundKind.PROJECT,
            project=project, outbound_date=date(2026, 3, 2), operator=self.user)
        issued = OutboundLine.objects.create(
            order=issue, item=self.item, quantity=4,
            unit_price=Decimal('10.00'))
        StockLedger.apply_outbound(issue, [issued], operator=self.user)

        self.client.force_login(self.user)
        response = self.client.post(reverse('issue_edit', args=[issue.pk]), {
            'project': str(project.pk), 'customer': '', 'device': '',
            'receiver': '', 'outbound_date': '2026-03-02', 'usage_note': '',
            'lines-TOTAL_FORMS': '4', 'lines-INITIAL_FORMS': '1',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-id': str(issued.pk), 'lines-0-item': str(self.item.pk),
            'lines-0-quantity': '2', 'lines-0-unit_price': '10.00',
            'lines-0-remark': '',
            'lines-1-item': '', 'lines-1-quantity': '',
            'lines-1-unit_price': '', 'lines-1-remark': '',
            'lines-2-item': '', 'lines-2-quantity': '',
            'lines-2-unit_price': '', 'lines-2-remark': '',
            'lines-3-item': '', 'lines-3-quantity': '',
            'lines-3-unit_price': '', 'lines-3-remark': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(issue.lines.get().quantity, 2)
        self.assertEqual(self.item.current_stock, 3)

    def test_outbound_history_searches_material_and_shows_edit_delete_actions(self):
        from projects.models import Project

        project = Project.objects.create(code='PR-HISTORY', name='历史记录项目')
        order = OutboundOrder.objects.create(
            order_no='OUT-HISTORY', outbound_type=OutboundKind.PROJECT,
            project=project, outbound_date=date(2026, 3, 5), operator=self.user,
            usage_note='测试领料历史',
        )
        OutboundLine.objects.create(
            order=order, item=self.item, quantity=3, unit_price=Decimal('10.00'))
        self.client.force_login(self.user)

        response = self.client.get(reverse('issue_list'), {'q': self.item.code})
        self.assertEqual(response.status_code, 200)
        payload = self.client.get(reverse('table_data', args=['issues']),
                                  {'q': self.item.code}).json()
        row = next(row for row in payload['rows']
                   if row['values']['order_no'] == order.order_no)
        self.assertIn('T-001 测试物料', row['lines'][0]['name'])
        self.assertEqual(Decimal(row['lines'][0]['quantity']), Decimal('3'))
        self.assertTrue(row['edit'])
        self.assertTrue(row['delete'])

    def test_deleting_outbound_history_restores_stock(self):
        inbound = InboundOrder.objects.create(
            order_no='IN-DELETE-HISTORY', operator=self.user)
        received = InboundLine.objects.create(
            order=inbound, item=self.item, quantity=5,
            unit_price=Decimal('10.00'))
        StockLedger.apply_inbound(inbound, [received], operator=self.user)
        order = OutboundOrder.objects.create(
            order_no='OUT-DELETE-HISTORY', outbound_type=OutboundKind.PROJECT,
            operator=self.user)
        issued = OutboundLine.objects.create(
            order=order, item=self.item, quantity=3,
            unit_price=Decimal('10.00'))
        StockLedger.apply_outbound(order, [issued], operator=self.user)
        self.client.force_login(self.user)

        response = self.client.post(reverse('issue_delete', args=[order.pk]))

        self.assertEqual(response.status_code, 302)
        self.assertFalse(OutboundOrder.objects.filter(pk=order.pk).exists())
        self.assertEqual(self.item.current_stock, 5)


class ProductMaterialIssuePresetTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='product-preset-admin', password='test', role='admin')
        self.category = Category.objects.create(name='产品预设分类')
        self.material = Item.objects.create(
            category=self.category, code='PP-MAT', name='产品配套物料')
        self.product = Item.objects.create(
            category=self.category, code='PP-PROD', name='可选型号产品',
            kind=ItemKind.FINISHED, model_no='MODEL-X')
        BomLine.objects.create(
            product=self.product, component=self.material,
            quantity=Decimal('1.250'), remark='产品标准用料')
        self.client.force_login(self.user)

    def test_product_bom_prefills_scaled_issue_lines_without_decrementing_stock(self):
        response = self.client.get(
            reverse('issue_create'),
            {'product': self.product.pk, 'quantity': '3'})

        self.assertEqual(response.status_code, 200)
        formset = response.context['formset']
        self.assertEqual(int(formset.forms[0]['item'].value()), self.material.pk)
        self.assertEqual(formset.forms[0]['quantity'].value(), Decimal('3.750'))
        self.assertEqual(response.context['preset_product'], self.product)
        self.assertEqual(self.material.current_stock, 0)


class EngineerPriceVisibilityTests(TestCase):
    def setUp(self):
        self.engineer = get_user_model().objects.create_user(
            username='production-engineer', password='test',
            role='engineer', department='生产部')
        self.category = Category.objects.create(name='工程师权限分类')
        self.material = Item.objects.create(
            category=self.category, code='ENG-MAT', name='工程师测试物料',
            purchase_price=Decimal('12.50'))
        self.product = Item.objects.create(
            category=self.category, code='ENG-PROD', name='工程师测试产品',
            kind=ItemKind.FINISHED)
        self.assembly = AssemblyOrder.objects.create(
            order_no='ENG-ASSEMBLY', product=self.product, quantity=1,
            operator=self.engineer, unit_cost=Decimal('99.00'))
        self.client.force_login(self.engineer)

    def test_engineer_can_issue_but_cannot_view_costs_on_production_pages(self):
        self.assertTrue(self.engineer.can_outbound())
        self.assertFalse(self.engineer.can_view_purchase_price())

        for name, kwargs in (
            ('production_home', {}),
            ('assembly_list', {}),
            ('assembly_detail', {'pk': self.assembly.pk}),
            ('product_detail', {'pk': self.product.pk}),
        ):
            with self.subTest(page=name):
                response = self.client.get(reverse(name, kwargs=kwargs))
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, '99.00')
                self.assertNotContains(response, '最近销售单价')

    def test_engineer_cannot_submit_assembly_unit_cost(self):
        response = self.client.get(reverse('assembly_create'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="unit_cost"')

        from .views_production import AssemblyForm
        form = AssemblyForm({
            'product': str(self.product.pk), 'quantity': '1',
            'assemble_date': '2026-11-21', 'unit_cost': '0.01', 'note': '',
        }, show_price=False)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.save(commit=False).unit_cost)

    def test_engineer_cannot_view_project_material_cost_or_purchase_export(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from projects.models import Project

        project = Project.objects.create(code='ENG-COST', name='成本权限测试')
        issue = OutboundOrder.objects.create(
            order_no='ENG-ISSUE', outbound_type=OutboundKind.PROJECT,
            project=project, operator=self.engineer)
        OutboundLine.objects.create(
            order=issue, item=self.material, quantity=2,
            unit_price=Decimal('12.50'))

        list_response = self.client.get(reverse('project_list'))
        detail_response = self.client.get(
            reverse('project_detail', args=[project.pk]))
        self.assertNotContains(list_response, '材料成本（元）')
        self.assertNotContains(detail_response, '成本单价')
        self.assertNotContains(detail_response, '25.00')

        purchase = InboundOrder.objects.create(
            order_no='ENG-INBOUND', operator=self.engineer)
        InboundLine.objects.create(
            order=purchase, item=self.material, quantity=1,
            unit_price=Decimal('12.50'))
        export_response = self.client.get(reverse('inbound_export'))
        workbook = load_workbook(BytesIO(export_response.content), read_only=True)
        headers = list(workbook.active.values)[0]
        self.assertNotIn('单价', headers)
        self.assertNotIn('金额', headers)

    def test工程部与生产部工程师均有领料权限(self):
        for department in ('工程部', '生产部'):
            with self.subTest(department=department):
                self.engineer.department = department
                self.assertTrue(self.engineer.can_outbound())


class AssemblyVoidTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            username='assembly-admin', password='test', role='admin')
        self.category = Category.objects.create(name='组装测试分类')
        self.component = Item.objects.create(
            category=self.category, code='ASM-C', name='组装原料',
            kind=ItemKind.PURCHASED)
        self.product = Item.objects.create(
            category=self.category, code='ASM-P', name='组装成品',
            kind=ItemKind.FINISHED)

    def test_void_reverses_posted_quantities_even_after_bom_changes(self):
        StockLedger._post(
            item=self.component, change_qty=10, ledger_type=LedgerType.ADJUST,
            ref_type='test', ref_no='OPEN', operator=self.admin)
        bom = BomLine.objects.create(
            product=self.product, component=self.component, quantity=Decimal('2'))
        order = AssemblyOrder.objects.create(
            order_no='ASM-VOID-TEST', product=self.product, quantity=Decimal('1'),
            operator=self.admin)
        StockLedger.apply_assembly(order, operator=self.admin)
        bom.quantity = Decimal('4')
        bom.save(update_fields=['quantity'])

        self.client.force_login(self.admin)
        response = self.client.post(reverse('assembly_delete', args=[order.pk]))
        self.assertRedirects(response, reverse('assembly_list'))
        self.assertFalse(AssemblyOrder.objects.filter(pk=order.pk).exists())
        self.assertEqual(self.component.current_stock, 10)
        self.assertEqual(self.product.current_stock, 0)
        self.assertEqual(StockLedger.objects.filter(
            ref_type='assembly_void', ref_id=order.pk).count(), 2)


class CustomerOrderWorkflowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='order-sales', password='test', role='admin')
        self.client.force_login(self.user)
        self.customer = Customer.objects.create(code='CO-CUST', name='客户订单测试')
        category = Category.objects.create(name='订单产品分类')
        self.product = Item.objects.create(
            category=category, code='CO-P001', name='测试产品',
            kind=ItemKind.FINISHED)

    def test_customer_order_stages_do_not_post_stock(self):
        response = self.client.post(reverse('customer_order_create'), {
            'customer': self.customer.pk,
            'status': CustomerOrderStatus.TO_SAMPLE,
            'order_date': '2026-11-21', 'note': '',
            'lines-TOTAL_FORMS': '3', 'lines-INITIAL_FORMS': '0',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-product': self.product.pk,
            'lines-0-quantity': '5', 'lines-0-remark': '先打样',
            'lines-1-product': '', 'lines-1-quantity': '', 'lines-1-remark': '',
            'lines-2-product': '', 'lines-2-quantity': '', 'lines-2-remark': '',
        })
        self.assertEqual(response.status_code, 302)
        order = CustomerOrder.objects.get()
        self.assertEqual(order.status, CustomerOrderStatus.TO_SAMPLE)
        self.assertEqual(order.lines.get().product, self.product)
        self.assertFalse(StockLedger.objects.exists())
        business = self.client.get(reverse('customer_business'), {
            'q': order.order_no,
        })
        self.assertEqual(business.status_code, 200)
        self.assertEqual(business.context['rows'][0]['customer_order_count'], 1)
        self.assertEqual(self.client.get(reverse(
            'customer_order_list')).status_code, 200)
        detail = self.client.get(reverse(
            'customer_order_detail', args=[order.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, '已送样待确认')

        response = self.client.post(reverse(
            'customer_order_detail', args=[order.pk]), {
                'status': CustomerOrderStatus.SAMPLE_SENT,
            })
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, CustomerOrderStatus.SAMPLE_SENT)
        self.assertFalse(StockLedger.objects.exists())

    def test_customer_order_detail_can_add_update_and_remove_product_lines(self):
        from .models import CustomerOrderLine

        second = Item.objects.create(
            category=self.product.category, code='CO-P002', name='第二产品',
            kind=ItemKind.FINISHED)
        order = CustomerOrder.objects.create(
            order_no='CO-LINES', customer=self.customer,
            status=CustomerOrderStatus.TO_SAMPLE, operator=self.user)
        original = CustomerOrderLine.objects.create(
            order=order, product=self.product, quantity=2, remark='旧备注')

        page = self.client.get(reverse('customer_order_detail', args=[order.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '+ 添加产品')

        response = self.client.post(
            reverse('customer_order_detail', args=[order.pk]), {
                'action': 'save_lines', 'customer': self.customer.pk,
                'status': CustomerOrderStatus.TO_SAMPLE,
                'order_date': order.order_date.isoformat(), 'note': '',
                'lines-TOTAL_FORMS': '4', 'lines-INITIAL_FORMS': '1',
                'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-id': original.pk, 'lines-0-product': second.pk,
                'lines-0-quantity': '3', 'lines-0-remark': '修改后的要求',
                'lines-1-product': '', 'lines-1-quantity': '', 'lines-1-remark': '',
                'lines-2-product': self.product.pk, 'lines-2-quantity': '5',
                'lines-2-remark': '新增产品',
                'lines-3-product': '', 'lines-3-quantity': '', 'lines-3-remark': '',
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(order.lines.count(), 2)
        original.refresh_from_db()
        self.assertEqual(original.product, second)
        self.assertEqual(original.quantity, Decimal('3'))
        self.assertTrue(order.lines.filter(product=self.product, quantity=5).exists())
        self.assertFalse(StockLedger.objects.exists())

        response = self.client.post(
            reverse('customer_order_detail', args=[order.pk]), {
                'action': 'save_lines', 'customer': self.customer.pk,
                'status': order.status, 'order_date': order.order_date.isoformat(),
                'note': '', 'lines-TOTAL_FORMS': '5', 'lines-INITIAL_FORMS': '2',
                'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-id': original.pk, 'lines-0-product': second.pk,
                'lines-0-quantity': '3', 'lines-0-remark': '修改后的要求',
                'lines-0-DELETE': 'on',
                'lines-1-id': order.lines.get(product=self.product).pk,
                'lines-1-product': self.product.pk, 'lines-1-quantity': '5',
                'lines-1-remark': '新增产品',
                'lines-2-product': '', 'lines-2-quantity': '', 'lines-2-remark': '',
                'lines-3-product': '', 'lines-3-quantity': '', 'lines-3-remark': '',
                'lines-4-product': '', 'lines-4-quantity': '', 'lines-4-remark': '',
            })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(order.lines.filter(pk=original.pk).exists())
        self.assertEqual(order.lines.count(), 1)
        self.assertFalse(StockLedger.objects.exists())

    def test_customer_order_detail_rejects_empty_products_and_unauthorized_edit(self):
        from .models import CustomerOrderLine

        order = CustomerOrder.objects.create(
            order_no='CO-EMPTY-GUARD', customer=self.customer,
            status=CustomerOrderStatus.TO_SAMPLE, operator=self.user)
        product_line = CustomerOrderLine.objects.create(
            order=order, product=self.product, quantity=1)
        empty_response = self.client.post(
            reverse('customer_order_detail', args=[order.pk]), {
                'action': 'save_lines', 'customer': self.customer.pk,
                'status': order.status, 'order_date': order.order_date.isoformat(),
                'note': '', 'lines-TOTAL_FORMS': '4', 'lines-INITIAL_FORMS': '1',
                'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-id': product_line.pk, 'lines-0-product': self.product.pk,
                'lines-0-quantity': '1', 'lines-0-remark': '',
                'lines-0-DELETE': 'on',
                'lines-1-product': '', 'lines-1-quantity': '', 'lines-1-remark': '',
                'lines-2-product': '', 'lines-2-quantity': '', 'lines-2-remark': '',
                'lines-3-product': '', 'lines-3-quantity': '', 'lines-3-remark': '',
            })
        self.assertEqual(empty_response.status_code, 200)
        self.assertTrue(order.lines.filter(pk=product_line.pk).exists())

        viewer = get_user_model().objects.create_user(
            username='order-viewer', password='test', role='viewer')
        self.client.force_login(viewer)
        denied = self.client.post(
            reverse('customer_order_detail', args=[order.pk]), {
                'action': 'save_lines', 'customer': self.customer.pk,
            })
        self.assertEqual(denied.status_code, 403)

    def test_customer_order_product_lines_lock_after_formal_delivery(self):
        from .models import CustomerOrderLine

        order = CustomerOrder.objects.create(
            order_no='CO-LOCKED', customer=self.customer,
            status=CustomerOrderStatus.FORMAL, operator=self.user)
        line = CustomerOrderLine.objects.create(
            order=order, product=self.product, quantity=2)
        OutboundOrder.objects.create(
            order_no='DEL-LOCKED', delivery_no='SH-LOCKED',
            sales_order_no=order.order_no, outbound_type=OutboundKind.SALE,
            customer=self.customer, operator=self.user)
        response = self.client.post(
            reverse('customer_order_detail', args=[order.pk]), {
                'action': 'save_lines', 'customer': self.customer.pk,
                'status': order.status, 'order_date': order.order_date.isoformat(),
                'note': '', 'lines-TOTAL_FORMS': '4', 'lines-INITIAL_FORMS': '1',
                'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000',
                'lines-0-id': line.pk, 'lines-0-product': self.product.pk,
                'lines-0-quantity': '4', 'lines-0-remark': '',
                'lines-1-product': '', 'lines-1-quantity': '', 'lines-1-remark': '',
                'lines-2-product': '', 'lines-2-quantity': '', 'lines-2-remark': '',
                'lines-3-product': '', 'lines-3-quantity': '', 'lines-3-remark': '',
            })
        self.assertEqual(response.status_code, 200)
        line.refresh_from_db()
        self.assertEqual(line.quantity, Decimal('2'))
    def test_sales_dashboard_periods_and_order_search_use_delivery_amounts(self):
        CustomerOrder.objects.create(
            order_no='CO-ANALYTICS-1', customer=self.customer,
            status=CustomerOrderStatus.FORMAL, order_date=date(2026, 11, 20),
            operator=self.user,
        )
        delivery = OutboundOrder.objects.create(
            order_no='CK-ANALYTICS-1', delivery_no='SH-ANALYTICS-1',
            sales_order_no='CO-ANALYTICS-1', outbound_type=OutboundKind.SALE,
            customer=self.customer, outbound_date=date(2026, 11, 21),
            received_amount=Decimal('5.00'), operator=self.user,
        )
        OutboundLine.objects.create(
            order=delivery, item=self.product, quantity=2,
            unit_price=Decimal('10.00'),
        )

        for period in ('week', 'month', 'year'):
            response = self.client.get(reverse('sales_home'), {
                'period': period, 'date': '2026-11-21', 'q': 'CO-ANALYTICS-1',
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['total_amount'], Decimal('20.00'))
            self.assertEqual(response.context['result_count'], 1)
            self.assertEqual(response.context['result_unpaid'], Decimal('15.00'))
            self.assertContains(response, '销售看板')

        response = self.client.get(reverse('customer_order_list'), {
            'q': 'CO-ANALYTICS-1',
        })
        self.assertEqual(response.status_code, 200)
        payload = self.client.get(reverse('table_data', args=['orders']), {
            'q': 'CO-ANALYTICS-1',
        }).json()
        self.assertEqual(payload['count'], 1)
        row = payload['rows'][0]
        columns = [column['key'] for column in payload['columns']]
        values = dict(zip(columns, row['cells']))
        self.assertEqual(values['business_amount'], '20.00')
        self.assertIn('实际送货金额', [column['label'] for column in payload['columns']])

    def test_customer_business_search_finds_sales_only_customers_by_order_no(self):
        delivery = OutboundOrder.objects.create(
            order_no='CK-CUSTOMER-SEARCH', delivery_no='SH-CUSTOMER-SEARCH',
            sales_order_no='CO-CUSTOMER-SEARCH', outbound_type=OutboundKind.SALE,
            customer=self.customer, outbound_date=date(2026, 11, 21),
            operator=self.user,
        )
        OutboundLine.objects.create(
            order=delivery, item=self.product, quantity=1,
            unit_price=Decimal('36.00'),
        )

        response = self.client.get(reverse('customer_business'), {
            'q': 'CO-CUSTOMER-SEARCH',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['rows']), 1)
        self.assertEqual(response.context['rows'][0]['customer'], self.customer)
        self.assertEqual(response.context['rows'][0]['sales_total'], Decimal('36.00'))

    def test_sales_amounts_remain_hidden_from_users_without_sales_amount_access(self):
        viewer = get_user_model().objects.create_user(
            username='sales-board-viewer', password='test', role='viewer',
            department='业务部')
        self.client.force_login(viewer)

        dashboard = self.client.get(reverse('sales_home'))
        orders = self.client.get(reverse('customer_order_list'))

        self.assertEqual(dashboard.status_code, 200)
        self.assertNotContains(dashboard, '销售金额')
        self.assertNotContains(dashboard, '未收金额')
        self.assertEqual(orders.status_code, 200)
        self.assertNotContains(orders, '关联送货金额')


class SupplierAnalyticsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='supplier-analytics', password='test', role='admin')
        self.client.force_login(self.user)
        self.supplier = Supplier.objects.create(name='统计供应商')
        self.category = Category.objects.create(name='统计物料分类')
        self.item = Item.objects.create(
            category=self.category, code='AN-MAT-1', name='统计物料',
            supplier=self.supplier)

    def test_supplier_list_totals_and_inbound_search_are_available(self):
        order = InboundOrder.objects.create(
            order_no='IN-ANALYTICS-1', purchase_no='PO-ANALYTICS-1',
            supplier=self.supplier, operator=self.user,
            inbound_date=date(2026, 11, 20),
        )
        InboundLine.objects.create(
            order=order, item=self.item, quantity=3,
            unit_price=Decimal('4.50'),
        )

        suppliers = self.client.get(reverse('supplier_list'))
        self.assertEqual(suppliers.status_code, 200)
        payload = self.client.get(reverse('table_data', args=['suppliers'])).json()
        row = next(row for row in payload['rows'] if row['id'] == self.supplier.pk)
        values = dict(zip((column['key'] for column in payload['columns']), row['cells']))
        self.assertEqual(values['business_count'], 1)
        self.assertEqual(values['business_amount'], '13.50')

        inbound = self.client.get(reverse('inbound_list'), {
            'q': 'AN-MAT-1', 'supplier': str(self.supplier.pk),
            'from': '2026-11-01', 'to': '2026-11-30',
        })
        self.assertEqual(inbound.status_code, 200)
        payload = self.client.get(reverse('table_data', args=['inbound']), {
            'q': 'AN-MAT-1', 'supplier': str(self.supplier.pk),
            'from': '2026-11-01', 'to': '2026-11-30',
        }).json()
        self.assertEqual(payload['totals']['amount']['value'], '13.50')
