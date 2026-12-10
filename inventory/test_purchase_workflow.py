from decimal import Decimal
from io import BytesIO
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import InternalMessage

from . import models as m
from .purchase_contract import M, SHEET, TEMPLATE
from .purchase_services import summarize
from .views import _today
from .views_tables import stock_business_values


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class PurchaseWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='approval', role='admin')
        cls.buyer = users.create_user(username='buyer', role='purchaser')
        cls.sales = users.create_user(username='sales', role='sales')
        cls.finance = users.create_user(username='cashier', role='finance')
        cls.engineer = users.create_user(username='engineer', role='engineer')
        cls.supplier = m.Supplier.objects.create(code='S1', name='采购测试供应商')
        cls.customer = m.Customer.objects.create(code='C1', name='测试收货客户')
        category = m.Category.objects.create(name='测试物料分类')
        cls.item = m.Item.objects.create(code='MAT', name='待采购物料', unit='件', category=category)

    def setUp(self):
        self.today = _today().isoformat()
        self.client.force_login(self.buyer)

    def draft(self):
        body = {'supplier': self.supplier.pk, 'order_date': self.today, 'operator_name': '经办员',
                'key': str(uuid4()), 'revision_check': 1, 'invoice_required': 'on',
                'lines-TOTAL_FORMS': 1, 'lines-INITIAL_FORMS': 0,
                'lines-0-item': self.item.pk, 'lines-0-quantity': '10',
                'lines-0-unit_price': '10', 'lines-0-purpose': '设备备料'}
        return body

    def create_order(self):
        url = reverse('purchase_create')
        body = self.draft()
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, body)
        self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        order = m.PurchaseOrder.objects.get(request_key=body['key'])
        self.assertEqual(order.lines.get().unit, '件')
        self.assertRedirects(self.client.post(url, body), reverse('purchase_detail', args=[order.pk]))
        return order

    def decide(self, order, action, note='', revision=None):
        response = self.client.post(reverse('purchase_decide', args=[order.pk, action]),
            {'revision': order.revision if revision is None else revision, 'note': note})
        order.refresh_from_db()
        return response

    def approve(self, order):
        self.decide(order, 'submit')
        self.client.force_login(self.admin)
        self.decide(order, 'approve')
        self.assertEqual(order.status, m.PurchaseStatus.APPROVED)

    def move(self, order, kind, quantity, **extra):
        key = extra.pop('key', str(uuid4()))
        path = reverse('purchase_move', args=[order.pk, 'receive' if kind == 'receive' else 'out'])
        response = self.client.post(path, {'key': key, 'kind': kind, 'line': order.lines.get().pk,
            'event_date': self.today, 'quantity': quantity, 'confirmed': 'on', **extra})
        return response, m.PurchaseMovement.objects.filter(request_key=key).first()

    def test_named_purchase_order_signer_cannot_be_bypassed(self):
        order = self.create_order()
        self.assertContains(self.client.get(reverse('purchase_detail', args=[order.pk])), '待签核人')
        data = {'revision': order.revision, 'approver': self.admin.pk}
        self.assertEqual(self.client.post(reverse('purchase_decide', args=[order.pk, 'submit']), data).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.approver, self.admin)
        todo = InternalMessage.objects.get(event_key=f'purchase-submit:{order.pk}:{order.revision}')
        self.assertEqual(todo.signer, self.admin)
        other = get_user_model().objects.create_user(username='other-approval-admin', role='admin')
        self.client.force_login(other)
        self.assertEqual(self.decide(order, 'approve').status_code, 403)
        self.assertEqual(self.decide(order, 'return', '原因').status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.decide(order, 'approve', '核对无误').status_code, 302)
        self.assertEqual(order.status, m.PurchaseStatus.APPROVED)
        self.assertEqual(order.decisions.first().approver, self.admin)
        todo.refresh_from_db()
        self.assertEqual(todo.decision, 'approved')

    def test_named_direct_shipment_can_only_be_signed_by_assignee(self):
        order = self.create_order()
        self.approve(order)
        self.client.force_login(self.buyer)
        _, move = self.move(order, 'direct', 2, customer=self.customer.pk, approver=self.sales.pk)
        self.assertEqual(move.approver, self.sales)
        self.assertEqual(move.state, 'pending')
        self.assertFalse(m.OutboundOrder.objects.exists())
        route = reverse('purchase_ship_confirm', args=[move.pk])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(route).status_code, 403)
        self.client.force_login(self.sales)
        self.assertContains(self.client.get(reverse('internal_inbox'), {'tab': 'sign'}), route)
        self.assertEqual(self.client.post(route, {'action': 'return', 'note': '客户未确认'}).status_code, 302)
        move.refresh_from_db()
        self.assertEqual((move.state, move.approval_note), ('void', '客户未确认'))
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertFalse(m.StockLedger.objects.exists())

    def test_returned_purchase_movement_reuses_source_and_posts_only_after_new_approval(self):
        order = self.create_order()
        self.approve(order)
        self.client.force_login(self.buyer)
        _, receipt = self.move(order, 'receive', 4)
        _, original = self.move(order, 'internal', 2, batch=receipt.pk, approver=self.admin.pk, note='生产备料')
        self.client.force_login(self.admin)
        approve = reverse('purchase_ship_confirm', args=[original.pk])
        self.assertEqual(self.client.post(approve, {'action': 'return', 'note': '核对数量'}).status_code, 302)
        retry = reverse('purchase_move_retry', args=[original.pk])
        self.assertEqual(self.client.get(retry).status_code, 403)
        self.client.force_login(self.buyer)
        notice = InternalMessage.objects.get(event_key=f'purchase-shipment-result:{original.pk}')
        self.assertContains(self.client.get(reverse('internal_detail', args=[notice.pk])), retry)
        response = self.client.get(retry)
        initial = response.context['form'].initial
        self.assertEqual((initial['batch'], initial['quantity'], initial['note']), (receipt.pk, 2, '生产备料'))
        payload = {'key': str(uuid4()), 'quantity': '2', 'batch': receipt.pk, 'event_date': self.today,
                   'kind': 'direct', 'line': 0, 'note': '生产备料', 'approver': self.admin.pk}
        reply = self.client.post(retry, payload)
        self.assertEqual(reply.status_code, 302, reply.context and reply.context['form'].errors)
        self.assertEqual(self.client.post(retry, payload | {'key': str(uuid4())}).url, reply.url)
        child = original.line.movements.exclude(pk__in=(original.pk, receipt.pk)).get()
        self.assertEqual((child.kind, child.line_id, child.state), ('internal', original.line_id, 'pending'))
        self.assertEqual(self.item.ledger.first().balance_after, 4)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse('purchase_ship_confirm', args=[child.pk]), {}).status_code, 302)
        self.assertEqual(self.item.ledger.first().balance_after, 2)

    def test_named_purchase_issue_waits_to_deduct_stock(self):
        order = self.create_order()
        self.approve(order)
        self.client.force_login(self.buyer)
        _, receipt = self.move(order, 'receive', 4)
        _, move = self.move(order, 'internal', 2, batch=receipt.pk, approver=self.admin.pk)
        self.assertEqual(move.state, 'pending')
        self.assertEqual(self.item.ledger.first().balance_after, 4)
        route = reverse('purchase_ship_confirm', args=[move.pk])
        self.client.force_login(self.admin)
        for _ in range(2):
            self.assertEqual(self.client.post(route, {'action': 'approve', 'note': '同意领用'}).status_code, 302)
        self.assertEqual(m.OutboundOrder.objects.count(), 1)
        self.assertEqual(self.item.ledger.first().balance_after, 2)

    def test_purchased_shipment_lifecycle_reaches_finance(self):
        order = self.create_order()
        self.approve(order)
        self.client.force_login(self.buyer)
        _, direct = self.move(order, 'direct', 2, customer=self.customer.pk)
        self.client.force_login(self.sales)
        confirm = reverse('purchase_ship_confirm', args=[direct.pk])
        self.assertEqual(self.client.post(confirm, {'event_date': self.today, 'sale_price': '99',
                                                   'confirmed': 'on'}).status_code, 302)
        direct.refresh_from_db()
        self.assertTrue(InternalMessage.objects.filter(event_key=f'delivery:{direct.outbound_id}:posted',
                                                        deliveries__recipient=self.finance).exists())
        signature = reverse('purchase_ship_sign', args=[direct.pk])
        for _ in range(2):
            self.assertEqual(self.client.post(signature, {'signed_by': '客户收货人'}).status_code, 302)
        self.assertEqual(InternalMessage.objects.filter(event_key=f'delivery:{direct.outbound_id}:signed',
                                                         deliveries__department='finance').count(), 1)

    def test_validation_and_versioned_approval(self):
        body = self.draft()
        body.update({'supplier': '', 'lines-0-purpose': ''})
        response = self.client.post(reverse('purchase_create'), body)
        self.assertContains(response, '请选择供应商')
        self.assertFalse(m.PurchaseOrder.objects.exists())
        order = self.create_order()
        self.decide(order, 'submit')
        version = order.revision
        self.assertEqual(self.decide(order, 'approve').status_code, 403)
        self.client.force_login(self.admin)
        self.decide(order, 'return', '确认用途')
        self.decide(order, 'submit')
        self.decide(order, 'approve', revision=version)
        self.assertEqual(order.status, m.PurchaseStatus.PENDING)
        self.decide(order, 'approve')
        self.assertEqual(order.status, m.PurchaseStatus.APPROVED)
        self.assertFalse(m.StockLedger.objects.exists())

    def test_matching_purchase_delivery_updates_order_and_correction_does_not_touch_stock(self):
        order = self.create_order()
        # A historically purchased sales SKU can match an order exactly; an
        # unrelated raw item must not be treated as an alias for a finished SKU.
        category = m.Category.objects.create(name='外采成品测试', kind=m.ItemKind.FINISHED)
        finished = m.Item.objects.create(code='FIN-PUR', name='外采成品', category=category, kind=m.ItemKind.FINISHED)
        customer_order = m.CustomerOrder.objects.create(order_no='CO-DIRECT', customer=self.customer, operator=self.sales)
        m.CustomerOrderLine.objects.create(order=customer_order, product=finished, quantity=2, unit_price=99)
        customer_order.status = m.CustomerOrderStatus.FORMAL
        customer_order.save(update_fields=['status'])
        self.approve(order)
        self.client.force_login(self.buyer)
        rejected, move = self.move(order, 'direct', 2, customer=self.customer.pk, customer_order=customer_order.pk)
        self.assertContains(rejected, '产品编码不一致')
        self.assertIsNone(move)
        order.lines.update(item=finished)
        _, move = self.move(order, 'direct', 2, customer=self.customer.pk, customer_order=customer_order.pk)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.post(reverse('purchase_ship_confirm', args=[move.pk]), {
            'event_date': self.today, 'sale_price': '99', 'confirmed': 'on',
        }).status_code, 302)
        move.refresh_from_db()
        customer_order.refresh_from_db()
        self.assertEqual(customer_order.status, m.CustomerOrderStatus.DELIVERED)
        sign = reverse('purchase_ship_sign', args=[move.pk])
        self.assertContains(self.client.get(reverse('delivery_detail', args=[move.outbound_id])), '登记签收')
        self.client.post(sign, {'signed_by': '客户签收人'})
        customer_order.refresh_from_db()
        self.assertEqual(customer_order.status, m.CustomerOrderStatus.RECEIVED)
        self.client.force_login(self.admin)
        void = reverse('purchase_move_void', args=[move.pk])
        self.client.post(void, {'note': '误发'})
        move.refresh_from_db()
        self.assertEqual(move.state, m.PurchaseMovement.State.POSTED)
        self.client.post(sign, {'action': 'revoke', 'reason': '误签'})
        customer_order.refresh_from_db()
        self.assertEqual(customer_order.status, m.CustomerOrderStatus.DELIVERED)
        self.client.post(void, {'note': '单据登记错误'})
        customer_order.refresh_from_db()
        self.assertEqual(customer_order.status, m.CustomerOrderStatus.FORMAL)
        self.assertFalse(finished.ledger.exists())

    def test_purchase_approval_notifies_original_parties(self):
        order = self.create_order()
        self.decide(order, 'submit')
        todo = InternalMessage.objects.get(event_key=f'purchase-submit:{order.pk}:{order.revision}')
        self.assertTrue(todo.deliveries.filter(recipient=self.admin).exists())
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('internal_inbox'), {'tab': 'sign'}), order.order_no)
        self.decide(order, 'approve', '可采购')
        todo.refresh_from_db()
        self.assertEqual(todo.decision, 'approved')
        self.assertTrue(todo.deliveries.get(department='general_office').handled)
        result = InternalMessage.objects.get(event_key=f'purchase-result:{order.pk}:{order.revision}')
        self.assertEqual(result.body, '可采购')
        self.assertTrue(result.deliveries.filter(recipient=self.buyer).exists())

    def test_linked_notice_and_purchase_receipt_offer_only_authorized_followups(self):
        order = self.create_order()
        self.approve(order)
        self.client.force_login(self.buyer)
        compose = reverse('internal_linked_notice', args=['purchase', order.pk])
        self.assertContains(self.client.get(compose), order.order_no)
        sent = self.client.post(compose, {'key': str(uuid4()), 'title': '准备收货', 'users': [self.engineer.pk],
                                          'departments': ['procurement']})
        self.assertEqual(sent.status_code, 302)
        result = self.client.get(sent.url)
        url = reverse('purchase_move', args=[order.pk, 'receive'])
        self.assertContains(result, url)
        self.assertEqual(self.client.get(url).context['form'].initial['quantity'], 10)
        notice = result.context['item']
        self.assertEqual((notice.source_kind, notice.source_id), ('purchase', order.pk))
        self.client.force_login(self.engineer)
        self.assertNotContains(self.client.get(sent.url), '转办单据')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(compose).status_code, 404)
        self.client.force_login(self.buyer)
        _, receipt = self.move(order, 'receive', '4')
        message = InternalMessage.objects.get(event_key=f'purchase-received:{receipt.pk}')
        response = self.client.get(reverse('department_message_detail', args=['procurement', message.pk]))
        href, = [url for url, label in response.context['document_actions'] if '办理出库' in label]
        prefill = self.client.get(href).context['form'].initial
        self.assertEqual((prefill['batch'].pk, prefill['line'].pk, prefill['quantity']), (receipt.pk, receipt.line_id, 4))
        self.assertNotContains(response, '登记供应商付款')
        self.client.force_login(self.finance)
        response = self.client.get(reverse('department_message_detail', args=['finance', message.pk]))
        invoice, = [url for url, label in response.context['document_actions'] if '批次发票' in label]
        self.assertEqual(self.client.get(invoice).context['form'].initial['inbound_order'].pk, receipt.inbound_id)
        self.assertContains(response, '登记供应商付款')
        self.assertNotContains(response, '办理出库')
        self.client.force_login(self.admin)
        self.client.post(reverse('purchase_move_void', args=[receipt.pk]), {'note': '误入库'})
        response = self.client.get(reverse('department_message_detail', args=['procurement', message.pk]))
        self.assertNotContains(response, '转办单据')

    def test_purchase_list_defaults_to_all_and_drafts_are_separate_from_stock(self):
        draft = self.create_order()
        completed = self.create_order()
        self.approve(completed)
        _, receipt = self.move(completed, 'receive', '10')
        self.assertIsNotNone(receipt)
        cancelled = self.create_order()
        self.decide(cancelled, 'cancel', '不再需要')
        url = reverse('purchase_list')
        self.assertContains(self.client.get(reverse('procurement_home')), '采购单列表')
        listing = self.client.get(url)
        self.assertContains(listing, '＋新建采购单')
        self.assertContains(listing, reverse('purchase_create'))
        self.assertContains(listing, reverse('purchase_edit', args=[draft.pk]))
        self.assertContains(listing, reverse('purchase_delete', args=[draft.pk]))
        self.assertContains(listing, self.supplier.name)
        for order in (draft, completed, cancelled):
            self.assertContains(listing, order.order_no)
        self.assertContains(listing, 'CNY 100.00')
        self.assertNotContains(self.client.get(url, {'scope': 'open'}), completed.order_no)
        self.assertEqual(m.InboundOrder.objects.count(), 1)
        self.assertEqual(m.StockLedger.objects.count(), 1)

    def test_confirmation_receipt_and_return_to_waiting(self):
        def check_shared_stock(expected):
            for key in ('items', 'stock'):
                result = self.client.get(reverse('table_data', args=[key]), {'code': self.item.code}).json()
                self.assertEqual(result['count'], 1)
                self.assertEqual(Decimal(result['rows'][0]['values']['stock']), expected)

        order = self.create_order()
        self.approve(order)
        check_shared_stock(0)
        listing = reverse('purchase_list')
        receive = reverse('purchase_move', args=[order.pk, 'receive'])
        form = self.client.get(receive)
        self.assertContains(form, 'receipt-dialog')
        self.assertContains(form, self.supplier.name)
        self.assertContains(self.move(order, 'receive', '10', confirmed='')[0], '请确认已经收到货物')
        self.assertFalse(m.StockLedger.objects.exists())
        self.assertContains(self.client.get(listing, {'scope': 'waiting'}), order.order_no)
        self.assertNotContains(self.client.get(listing, {'scope': 'stocked'}), order.order_no)
        _, move = self.move(order, 'receive', '10')
        self.assertEqual(self.item.current_stock, 10)
        check_shared_stock(10)
        self.assertNotContains(self.client.get(listing, {'scope': 'waiting'}), order.order_no)
        self.assertContains(self.client.get(listing, {'scope': 'stocked'}), order.order_no)
        self.assertContains(self.client.get(reverse('stock_report')), listing)
        self.assertContains(self.client.get(reverse('inbound_list')), listing)
        void = reverse('purchase_move_void', args=[move.pk])
        self.assertContains(self.client.get(reverse('inbound_detail', args=[move.inbound_id])), void)
        self.assertContains(self.client.get(void), '冲销入库并退回待入库')
        self.assertEqual(self.client.post(void, {'note': '误收测试'}).status_code, 302)
        self.assertEqual(self.item.current_stock, 0)
        check_shared_stock(0)
        self.assertContains(self.client.get(listing, {'scope': 'waiting'}), order.order_no)
        self.assertNotContains(self.client.get(listing, {'scope': 'stocked'}), order.order_no)
        move.refresh_from_db()
        self.assertEqual(move.state, m.PurchaseMovement.State.VOID)

    def test_material_summary_excludes_cancelled_and_counts_unstocked_purchases(self):
        first = self.create_order()
        second = self.create_order()
        cancelled = self.create_order()
        second.lines.update(quantity=30, unit_price=20)
        self.client.force_login(self.admin)
        self.decide(cancelled, 'cancel', '试单作废')
        listing = reverse('purchase_list')
        response = self.client.get(listing, {'view': 'item'})
        row, = response.context['materials']
        self.assertEqual((row['ordered'], row['received'], row['remaining'], row['price_sum'], row['average'], row['amount']),
                         (40, 0, 40, 30, Decimal('17.50'), 700))
        self.assertContains(response, first.order_no)
        excel = self.client.get(listing, {'format': 'xlsx'})
        workbook = load_workbook(BytesIO(excel.content), read_only=True)
        self.assertEqual(workbook['采购物料汇总']['J2'].value, 700)

    def test_edit_then_delete_only_pristine_drafts_with_audit(self):
        order = self.create_order()
        line = order.lines.get()
        edit = reverse('purchase_edit', args=[order.pk])
        delete = reverse('purchase_delete', args=[order.pk])
        body = {**self.draft(), 'key': str(order.request_key), 'lines-0-id': line.pk,
                'lines-INITIAL_FORMS': 1, 'lines-0-unit_price': '12.50'}
        self.assertRedirects(self.client.post(edit, body), reverse('purchase_detail', args=[order.pk]))
        line.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(line.amount, Decimal('125.00'))
        self.assertEqual(self.client.post(delete, {'revision': order.revision}).status_code, 403)
        self.client.force_login(self.admin)
        m.PurchaseEvidence.objects.create(order=order, file='purchase/test', original_name='凭证', actor=self.admin)
        self.assertNotContains(self.client.get(reverse('purchase_list')), delete)
        self.client.post(delete, {'revision': order.revision})
        self.assertTrue(m.PurchaseOrder.objects.filter(pk=order.pk).exists())
        order.evidence.all().delete()
        self.assertContains(self.client.get(delete), '确认删除')
        self.client.post(delete, {'revision': order.revision - 1})
        self.assertTrue(m.PurchaseOrder.objects.filter(pk=order.pk).exists())
        self.assertRedirects(self.client.post(delete, {'revision': order.revision}), reverse('purchase_list'))
        self.assertFalse(m.PurchaseOrder.objects.filter(pk=order.pk).exists())
        self.assertFalse(m.PurchaseLine.objects.filter(pk=line.pk).exists())
        self.assertTrue(m.TableOperationAudit.objects.filter(actor=self.admin.username,
            table='inventory.PurchaseOrder', action='删除', object_id=str(order.pk)).exists())

    def test_contract_matches_print_template_and_paginates_without_dropping_lines(self):
        order = self.create_order()
        order.expected_date = _today()
        order.terms = '月结30天'
        order.invoice_required = False
        order.save()
        self.item.name = '=测试物料'
        self.item.save(update_fields=['name'])
        m.PurchaseLine.objects.bulk_create([m.PurchaseLine(order=order, item=self.item, spec=f'S-{i}',
            unit='件', quantity=Decimal('2.50'), unit_price=Decimal('4.00'), purpose='备料') for i in range(2, 9)])
        url = reverse('purchase_detail', args=[order.pk]) + '?format=xlsx'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(order.order_no, response['Content-Disposition'])
        output = b''.join(response.streaming_content)
        workbook = load_workbook(BytesIO(output))
        self.assertEqual(workbook.sheetnames, ['购销合同 1', '购销合同 2'])
        sheet, last = workbook.worksheets
        self.assertEqual(sheet['A3'].value, f'供方：{self.supplier.name}')
        self.assertIn('需方：', sheet['A4'].value)
        self.assertIn(order.order_no, sheet['A5'].value)
        self.assertEqual(sheet['A5'].alignment.horizontal, 'right')
        self.assertIn(order.terms, sheet['A22'].value)
        self.assertIn('不要求', sheet['A23'].value)
        self.assertEqual(sheet['A9'].data_type, 's')
        self.assertEqual(sheet['A9'].value, '=测试物料')
        self.assertEqual(sheet['H9'].value.date(), order.expected_date)
        self.assertEqual(sheet['H15'].value.date(), order.expected_date)
        self.assertEqual(sheet['E15'].value, 2.5)
        self.assertEqual(sheet['G15'].value, 10)
        self.assertEqual(sheet['D16'].value, 160)
        self.assertEqual(last['C9'].value, 'S-8')
        self.assertEqual(last['D16'].value, 10)
        self.assertIn('¥170.00', last['A5'].value)
        self.assertIsNone(last['A10'].value)
        for page in workbook.worksheets:
            self.assertIn('$A$1:$I$44', page.print_area)
        with ZipFile(BytesIO(output)) as exported, ZipFile(TEMPLATE) as template:
            original = ET.fromstring(template.read(SHEET))
            for part in (SHEET, 'xl/worksheets/sheet2.xml'):
                generated = ET.fromstring(exported.read(part))
                for field in ('dimension', 'cols', 'pageMargins', 'pageSetup', 'sheetFormatPr'):
                    self.assertEqual(ET.tostring(generated.find(M + field)), ET.tostring(original.find(M + field)))
            self.assertFalse(any('printerSettings' in part for part in exported.namelist()))
            self.assertNotIn('xl/sharedStrings.xml', exported.namelist())
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_receipt_direct_shipping_and_separate_cashflow(self):
        order = self.create_order()
        self.approve(order)
        self.client.force_login(self.finance)
        payment = reverse('purchase_financial', args=[order.pk, 'payment'])
        payload = {'key': str(uuid4()), 'amount': '25', 'pay_date': self.today, 'method': '转账'}
        self.assertContains(self.client.post(payment, payload), '请明确确认为预付款')
        payload['prepay'] = 'on'
        for _ in range(2):
            self.assertEqual(self.client.post(payment, payload).status_code, 302)
        self.assertEqual(order.payments.count(), 1)
        self.assertEqual(summarize(order)['prepaid'], Decimal('25'))
        self.client.force_login(self.buyer)
        _, receipt = self.move(order, 'receive', '4', warehouse='公司仓库')
        self.assertIsNotNone(receipt)
        _, direct = self.move(order, 'direct', '6', customer=self.customer.pk)
        self.assertIsNotNone(direct)
        self.assertIsNone(self.move(order, 'receive', '1')[1])
        self.assertContains(self.client.get(reverse('inbound_detail', args=[receipt.inbound_id])), '原采购单')
        self.client.force_login(self.sales)
        self.assertContains(self.client.get(reverse('purchase_shipments')), self.item.name)
        confirm = reverse('purchase_ship_confirm', args=[direct.pk])
        sale = {'event_date': self.today, 'sale_price': '33.33', 'source_reference': 'TRACK-TEST', 'confirmed': 'on'}
        for _ in range(2):
            response = self.client.post(confirm, sale)
            self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        direct.refresh_from_db()
        self.assertEqual(m.OutboundOrder.objects.count(), 1)
        self.assertEqual(m.StockLedger.objects.get(item=self.item).balance_after, 4)
        stock_business_values([self.item])
        self.assertEqual((self.item.valid_in, self.item.valid_out, self.item.adjustments), (4, 0, 0))
        detail = reverse('delivery_detail', args=[direct.outbound_id])
        self.assertContains(self.client.get(detail), 'TRACK-TEST')
        self.assertEqual(self.client.get(reverse('purchase_detail', args=[order.pk])).status_code, 403)
        self.client.force_login(self.buyer)
        self.assertNotContains(self.client.get(detail), '33.33')
        listing = reverse('purchase_list')
        self.assertContains(self.client.get(listing), order.order_no)
        self.assertNotContains(self.client.get(listing, {'scope': 'open'}), order.order_no)
        self.assertContains(self.client.get(listing, {'scope': 'due'}), order.order_no)
        self.assertContains(self.client.get(listing, {'scope': 'all', 'format': 'print'}), order.order_no)
        response = self.client.get(listing, {'scope': 'all', 'format': 'xlsx'})
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        self.assertIn('履约明细', workbook.sheetnames)
        self.assertEqual(self.client.get(reverse('payment_create', args=[receipt.inbound_id])).status_code, 404)
        self.client.force_login(self.finance)
        invoice = reverse('purchase_financial', args=[order.pk, 'invoice'])
        data = {'inbound_order': receipt.inbound_id, 'invoice_no': 'INV-TEST', 'invoice_date': self.today,
                'invoice_type': '普通发票', 'amount': '41', 'tax_amount': '2'}
        self.assertContains(self.client.post(invoice, data), '不能超过本入库批次金额')
        self.assertEqual(self.client.post(invoice, {**data, 'amount': '40'}).status_code, 302)
        stats = summarize(order)
        self.assertEqual((stats['ordered'], stats['paid'], stats['owed'], stats['invoiced']), (100, 25, 75, 40))
        self.assertEqual(self.client.post(reverse('receipt_create', args=[direct.outbound_id]),
            {'receipt_date': self.today, 'amount': '50'}).status_code, 302)
        report = self.client.get(reverse('company_cashflow_report'), {'from': self.today, 'to': self.today})
        self.assertContains(report, '供应商付款')
        self.assertContains(report, '采购直发')
        self.assertTrue(m.Receipt.objects.filter(order=direct.outbound, amount=50).exists())
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse('delivery_delete', args=[direct.outbound_id])).status_code, 302)
        self.assertEqual(m.StockLedger.objects.count(), 1)

    def test_warehouse_outbound_retry_and_void(self):
        order = self.create_order()
        self.approve(order)
        _, batch = self.move(order, 'receive', 10)
        self.assertIsNotNone(batch)
        key = str(uuid4())
        _, issue = self.move(order, 'internal', 10, batch=batch.pk, key=key)
        self.assertIsNotNone(issue)
        response, retry = self.move(order, 'internal', 10, batch=batch.pk, key=key)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(issue.pk, retry.pk)
        batch.refresh_from_db()
        self.assertEqual(batch.stock_left, 0)
        self.assertRedirects(self.client.post(reverse('issue_delete', args=[issue.outbound_id])),
                             reverse('issue_detail', args=[issue.outbound_id]))
        void = lambda m: self.client.post(reverse('purchase_move_void', args=[m.pk]), {'note': '测试错单冲销'})
        void(batch)
        batch.refresh_from_db()
        self.assertEqual(batch.state, m.PurchaseMovement.State.POSTED)
        void(issue)
        batch.refresh_from_db()
        self.assertEqual(batch.stock_left, 10)
        void(batch)
        batch.refresh_from_db()
        self.assertEqual(batch.state, m.PurchaseMovement.State.VOID)
        self.assertEqual(m.StockLedger.objects.filter(item=self.item).latest('pk').balance_after, 0)

    def test_supplier_scope_and_generic_stock_debit(self):
        first = self.create_order()
        self.approve(first)
        _, first_batch = self.move(first, 'receive', 4)
        second_supplier = m.Supplier.objects.create(code='S2', name='另一家供应商')
        self.client.force_login(self.buyer)
        body = {**self.draft(), 'supplier': second_supplier.pk}
        self.assertEqual(self.client.post(reverse('purchase_create'), body).status_code, 302)
        second = m.PurchaseOrder.objects.get(request_key=body['key'])
        self.approve(second)
        _, second_batch = self.move(second, 'receive', 6)
        self.assertIsNone(self.move(second, 'internal', 1, batch=first_batch.pk)[1])
        m.StockLedger._post(item=self.item, change_qty=Decimal('-5'), ledger_type=m.LedgerType.OUTBOUND)
        first_batch.refresh_from_db()
        second_batch.refresh_from_db()
        self.assertEqual((first_batch.stock_left, second_batch.stock_left), (0, 5))
        detail = self.client.get(reverse('supplier_detail', args=[second_supplier.pk]))
        self.assertContains(detail, second.order_no)
        self.assertNotContains(detail, first.order_no)
        self.assertRedirects(self.client.post(reverse('inbound_delete', args=[second_batch.inbound_id])),
                             reverse('inbound_detail', args=[second_batch.inbound_id]))
        self.assertEqual(m.StockLedger.objects.filter(item=self.item).latest('pk').balance_after, 5)

    def test_legacy_direct_shipment_can_be_returned_without_posting(self):
        from .internal_notices import shipment_notice
        from .purchase_services import available

        order = m.PurchaseOrder.objects.create(order_no='LEGACY-RETURN', supplier=self.supplier,
            operator=self.buyer, status=m.PurchaseStatus.APPROVED)
        line = order.lines.create(item=self.item, quantity=10, unit_price=10)
        move = m.PurchaseMovement.objects.create(line=line, kind='direct', quantity=2, event_date=self.today,
                                                customer=self.customer, actor=self.buyer)
        shipment_notice(move, self.buyer)
        url = reverse('purchase_ship_confirm', args=[move.pk])
        self.assertEqual(self.client.post(url, {'action': 'return', 'note': '未获授权'}).status_code, 403)
        self.client.force_login(self.sales)
        self.assertContains(self.client.get(url), 'value="return"')
        response = self.client.post(url, {'action': 'return', 'note': '  '})
        self.assertIn('note', response.context['form'].errors)
        move.refresh_from_db()
        self.assertEqual(move.state, 'pending')
        self.assertEqual(available(line), 8)
        self.assertEqual(self.client.post(url, {'action': 'return', 'note': '客户未确认'}).status_code, 302)
        move.refresh_from_db()
        self.assertEqual((move.state, move.void_reason), ('void', '客户未确认'))
        self.assertEqual(available(line), 10)
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertFalse(m.StockLedger.objects.exists())
        todo = InternalMessage.objects.get(event_key=f'purchase-shipment:{move.pk}')
        self.assertEqual(todo.decision, 'returned')
        result = InternalMessage.objects.get(event_key=f'purchase-shipment-result:{move.pk}')
        self.assertEqual(result.body, '客户未确认')
        self.assertTrue(result.deliveries.filter(recipient=self.buyer).exists())
