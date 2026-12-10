from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory

from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import InternalDecision, InternalMessage, User
from accounts.views_internal_messages import document_link
from . import models as m, monthly_purchase as service
from .views import _today


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class MonthlyPurchaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.month = (_today().replace(day=1) - timedelta(days=1)).replace(day=1)
        cls.month_text = cls.month.strftime('%Y-%m')
        cls.buyer = User.objects.create_user(username='monthly-buyer', role='purchaser', department='采购部')
        cls.supervisor = User.objects.create_user(username='monthly-supervisor', role='purchaser', department='采购部', position='supervisor')
        cls.finance = User.objects.create_user(username='monthly-finance', role='finance', department='财务部')
        cls.sales = User.objects.create_user(username='monthly-sales', role='sales', department='业务部')
        cls.supplier = m.Supplier.objects.create(code='M-SUP', name='隔离月结供应商', payment_terms='月结90天')
        cls.item = m.Item.objects.create(code='M-RAW', name='月结原料', category=m.Category.objects.create(name='月结原料'))
        cls.purchase = m.PurchaseOrder.objects.create(order_no='M-PO', supplier=cls.supplier, order_date=cls.month,
            operator=cls.buyer, operator_name='采购', status=m.PurchaseStatus.APPROVED)
        line = m.PurchaseLine.objects.create(order=cls.purchase, item=cls.item, quantity=100, unit_price=10, unit='Pcs')
        inbound = m.InboundOrder.objects.create(order_no='M-RK', receipt_no='M-RT', supplier=cls.supplier,
            operator=cls.buyer, purchase_no='M-PO', inbound_date=cls.month)
        cls.part = m.InboundLine.objects.create(order=inbound, item=cls.item, quantity=7, unit_price=10)
        m.PurchaseMovement.objects.create(line=line, inbound=inbound, actor=cls.buyer, kind='receive', state='posted',
            quantity=7, event_date=cls.month)
        customer = m.Customer.objects.create(code='M-SALES', name='月结不含客户')
        outbound = m.OutboundOrder.objects.create(order_no='M-OUT', operator=cls.buyer, customer=customer,
            outbound_type=m.OutboundKind.SALE, outbound_date=cls.month)
        m.PurchaseMovement.objects.create(line=line, outbound=outbound, actor=cls.buyer, kind='direct', state='posted',
            quantity=3, event_date=cls.month, source_reference='M-SH', sale_price=63)
        m.PurchaseMovement.objects.create(line=line, actor=cls.buyer, kind='direct', state='pending', quantity=8, event_date=cls.month)
        returned = m.SupplierReturnRecord.objects.create(reference='M-RETURN', receipt_line=cls.part, quantity=3,
            returned_quantity=3, return_date=cls.month, status='sent', reason='隔离退回')
        m.SupplierReturnShipment.objects.create(return_record=returned, date=cls.month, quantity=1)
        m.SupplierReturnShipment.objects.create(return_record=returned, date=_today(), quantity=2)
        m.SupplierPayment.objects.create(purchase_order=cls.purchase, amount=40, operator=cls.finance, pay_date=cls.month)

    def setUp(self):
        self.client.force_login(self.buyer)
        self.path = reverse('purchase_monthly_detail', args=[self.supplier.pk, self.month_text])
        self.report = reverse('delivery_monthly_report')
        field = m.MonthlyPurchaseStatement._meta.get_field('attachment')
        original = field.storage
        temp = TemporaryDirectory()
        field.storage = FileSystemStorage(location=temp.name)
        self.addCleanup(temp.cleanup)
        self.addCleanup(setattr, field, 'storage', original)

    def submit(self, revision=0):
        return self.client.post(self.path, {'action': 'submit', 'revision': revision, 'buyer': self.buyer.pk,
            'supervisor': self.supervisor.pk, 'finance': self.finance.pk, 'supplier_amount': '92',
            'attachment': SimpleUploadedFile('supplier.pdf', b'%PDF-1.4\n')})

    def test_list_counts_source_flow_and_cross_month_returns(self):
        page = self.client.get(self.report, {'month': self.month_text, 'terms': '90'})
        _, _, cells = page.context['page'][0]
        self.assertEqual(dict(cells)['统计金额'], Decimal('90.00'))
        self.assertNotContains(page, '月结不含客户')
        self.assertContains(self.client.get(self.path), 'M-RETURN')
        exported = self.client.get(self.report, {'month': self.month_text, 'fmt': 'xlsx', 'selected': self.supplier.pk})
        book = load_workbook(BytesIO(b''.join(exported.streaming_content)))
        self.assertEqual(book.active['E2'].value, 90)
        book.close()
        today = _today().replace(day=1)
        self.assertEqual(service.totals(service.monthly_lines(today)[self.supplier.pk])[2], Decimal('-20.00'))
        self.client.force_login(self.sales)
        self.assertEqual(self.client.get(self.report).status_code, 403)
        self.assertEqual(self.client.get(self.path).status_code, 403)

    def test_staged_confirmation_notifications_and_no_auto_payment(self):
        self.assertEqual(self.submit().status_code, 302)
        record = m.MonthlyPurchaseStatement.objects.get()
        pending = InternalMessage.objects.get(source_kind=service.SOURCE, decision=InternalDecision.PENDING)
        self.assertEqual(pending.signer_id, self.buyer.pk)
        self.assertEqual(document_link(self.buyer, service.SOURCE, record.pk)[0], self.path)
        self.assertIsNone(document_link(self.sales, service.SOURCE, record.pk))
        self.assertContains(self.client.get(self.path), '下载供应商确认附件')
        self.assertNotContains(self.client.get(self.path), '源单与提交时不一致')
        attach = reverse('purchase_monthly_attachment', args=[record.pk])
        download = self.client.get(attach)
        self.assertIn('supplier.pdf', download['Content-Disposition'])
        download.close()
        self.client.force_login(self.finance)
        self.assertEqual(self.client.post(self.path, {'action': 'confirm', 'revision': 1}).status_code, 403)
        for index, actor in enumerate((self.buyer, self.supervisor, self.finance), 1):
            self.client.force_login(actor)
            if actor == self.finance:
                self.assertContains(self.client.get(self.path), '40.00')
                self.assertContains(self.client.post(self.path, {'action': 'confirm', 'revision': index, 'payable': '91'}),
                                    '请填写原因', status_code=400)
            self.assertEqual(self.client.post(self.path, {'action': 'confirm', 'revision': index, 'payable': '91',
                'payable_reason': '核对差额', 'note': '同意'}).status_code, 302)
        record.refresh_from_db()
        self.assertEqual((record.status, record.payable), ('confirmed', Decimal('91.00')))
        self.assertEqual(m.SupplierPayment.objects.count(), 1)
        self.assertEqual(record.claims.count(), 3)
        self.assertEqual(record.actions.count(), 4)
        self.assertFalse(InternalMessage.objects.filter(source_kind=service.SOURCE, decision=InternalDecision.PENDING).exists())

    def test_drift_blocks_confirm_until_returned_and_resubmitted(self):
        self.assertEqual(self.submit().status_code, 302)
        m.SupplierDeliveryData.objects.create(receipt_line=self.part, unit_price=11)
        self.assertContains(self.client.get(self.path), '保留提交时的快照')
        self.assertContains(self.client.post(self.path, {'action': 'confirm', 'revision': '1'}), '请退回', status_code=400)
        self.assertEqual(self.client.post(self.path, {'action': 'return', 'revision': '1', 'note': '单价变更'}).status_code, 302)
        self.assertEqual(m.MonthlyPurchaseClaim.objects.count(), 0)
        self.assertEqual(self.submit(revision=2).status_code, 302)
        record = m.MonthlyPurchaseStatement.objects.get()
        self.assertEqual(service.totals(record.snapshot)[2], Decimal('96.00'))

    def test_moved_delivery_cannot_be_claimed_again_next_month(self):
        self.assertEqual(self.submit().status_code, 302)
        today = _today()
        m.SupplierDeliveryData.objects.create(receipt_line=self.part, delivered_at=f'{today:%Y-%m-%d} 08:30:00')
        path = reverse('purchase_monthly_detail', args=[self.supplier.pk, today.strftime('%Y-%m')])
        response = self.client.post(path, {'action': 'submit', 'revision': 0, 'buyer': self.buyer.pk,
            'supervisor': self.supervisor.pk, 'finance': self.finance.pk, 'supplier_amount': '50',
            'attachment': SimpleUploadedFile('supplier.pdf', b'%PDF-1.4\n')})
        self.assertContains(response, '已归入另一张月结单', status_code=400)
        self.assertEqual(m.MonthlyPurchaseStatement.objects.count(), 1)
