from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from finance.models import EntryKind, FinanceEntry
from inventory import models as m

from .models import InternalAttachment, InternalMessage, Role, User


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class MessageCenterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = User.objects.create_user('center-buyer', role=Role.PURCHASER, department='采购部')
        cls.sales = User.objects.create_user('center-sales', role=Role.SALES, department='业务部')
        cls.engineer = User.objects.create_user('center-engineer', role=Role.ENGINEER, department='工程部')
        cls.accountant = User.objects.create_user('center-accountant', role=Role.FINANCE, department='财务部')
        cls.admin = User.objects.create_user('center-administrator', role=Role.ADMIN)
        supplier = m.Supplier.objects.create(code='CENTER-SUPPLIER', name='中心测试供应商')
        cls.purchase = m.PurchaseOrder.objects.create(order_no='CENTER-CG', supplier=supplier, operator=cls.buyer)
        cls.voucher = FinanceEntry.objects.create(date=date(2026, 12, 3), voucher_no='CENTER-CW',
            kind=EntryKind.EXPENSE, summary='内部审核凭证', amount=30, operator=cls.accountant)

    def setUp(self):
        self.files = TemporaryDirectory(prefix='factory-message-test-')
        self.addCleanup(self.files.cleanup)
        self.settings_override = override_settings(MESSAGE_ATTACHMENT_ROOT=self.files.name)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

    def test_from_department_upload_and_access_attachment(self):
        self.client.force_login(self.buyer)
        board = reverse('department_messages', args=['procurement'])
        compose = reverse('internal_compose') + '?department=procurement'
        self.assertContains(self.client.get(board), compose)
        self.assertContains(self.client.get(board), '业务单据与审核')
        page = self.client.get(compose)
        self.assertEqual(page.context['form'].initial['departments'], ['procurement'])
        self.assertContains(page, 'multipart/form-data')
        key = str(uuid4())
        for _ in range(2):
            response = self.client.post(compose, {'key': key, 'title': '采购核对附件', 'departments': ['procurement'],
                'users': [self.sales.pk], 'attachments': [SimpleUploadedFile('图样.png', b'picture'),
                                                          SimpleUploadedFile('核对表.xlsx', b'spreadsheet')]})
            self.assertEqual(response.status_code, 302)
        item = InternalMessage.objects.get(title='采购核对附件')
        attachment, _ = item.attachments.all()
        self.assertEqual(len([p for p in Path(self.files.name).rglob('*') if p.is_file()]), 2)
        dept_url = reverse('department_message_attachment', args=['procurement', attachment.pk])
        direct_url = reverse('internal_attachment', args=[attachment.pk])
        self.assertContains(self.client.get(response.url), dept_url)
        download = self.client.get(dept_url)
        self.assertEqual(b''.join(download.streaming_content), b'picture')
        self.assertIn('attachment;', download['Content-Disposition'])
        self.assertIn('no-store', download['Cache-Control'])
        self.assertEqual(download['X-Content-Type-Options'], 'nosniff')
        self.client.force_login(self.sales)
        self.assertContains(self.client.get(reverse('internal_detail', args=[item.pk])), direct_url)
        self.assertEqual(self.client.get(dept_url).status_code, 404)
        direct_download = self.client.get(direct_url)
        self.assertEqual(b''.join(direct_download.streaming_content), b'picture')
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.get(dept_url).status_code, 404)
        self.assertEqual(self.client.get(direct_url).status_code, 404)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(direct_url).status_code, 404)

    def test_invalid_upload_keeps_form_and_failed_commit_removes_files(self):
        self.client.force_login(self.sales)
        url = reverse('internal_compose')
        data = {'key': str(uuid4()), 'title': '附件校验', 'body': '保留正文', 'users': [self.engineer.pk]}
        page = self.client.post(url, {**data, 'attachments': [SimpleUploadedFile('bad.html', b'<h1>bad</h1>')]})
        self.assertIn('attachments', page.context['form'].errors)
        self.assertContains(page, '保留正文')
        with patch('accounts.views_internal_messages.audit', side_effect=OSError('simulated disk failure')):
            page = self.client.post(url, {**data, 'attachments': [SimpleUploadedFile('检查.pdf', b'pdf')]})
        self.assertContains(page, '消息未发送')
        self.assertFalse(InternalMessage.objects.filter(title='附件校验').exists())
        self.assertFalse(InternalAttachment.objects.exists())
        self.assertFalse(any(p.is_file() for p in Path(self.files.name).rglob('*')))

    def test_document_picker_permissions_and_native_workflow(self):
        url = reverse('internal_documents')
        self.client.force_login(self.engineer)
        self.assertContains(self.client.get(reverse('internal_inbox')), url)
        self.assertNotContains(self.client.get(url), reverse('purchase_create'))
        self.assertEqual(self.client.get(url, {'kind': 'purchase'}).status_code, 404)
        self.assertEqual(self.client.get(url, {'kind': 'finance'}).status_code, 404)
        self.client.force_login(self.buyer)
        self.assertContains(self.client.get(url), reverse('purchase_create'))
        page = self.client.get(url, {'kind': 'purchase', 'q': 'CENTER-CG', 'department': 'procurement'})
        original = reverse('purchase_detail', args=[self.purchase.pk])
        self.assertContains(page, '进入原单审核 / 办理')
        self.assertContains(page, original)
        native = reverse('internal_linked_sign', args=['purchase', self.purchase.pk])
        self.assertRedirects(self.client.get(native), original)
        self.assertEqual(self.client.get(original).status_code, 200)
        self.assertIn('new=1', self.client.get(url).content.decode())

    def test_finance_review_limits_recipients_and_preserves_native_state(self):
        self.client.force_login(self.accountant)
        url = reverse('internal_linked_sign', args=['finance', self.voucher.pk])
        payload = {'key': str(uuid4()), 'title': '核对财务凭证', 'signer': self.engineer.pk}
        page = self.client.post(url, payload)
        self.assertIn('signer', page.context['form'].errors)
        self.assertFalse(InternalMessage.objects.filter(title=payload['title']).exists())
        bad_cc = self.client.post(url, {**payload, 'signer': self.admin.pk, 'departments': ['engineering']})
        self.assertIn('departments', bad_cc.context['form'].errors)
        response = self.client.post(url, {**payload, 'signer': self.admin.pk,
            'attachments': [SimpleUploadedFile('核对凭证.pdf', b'pdf')]})
        self.assertEqual(response.status_code, 302)
        item = InternalMessage.objects.get(title=payload['title'])
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(response.url), '核对凭证.pdf')
        self.assertContains(self.client.get(response.url), '批准签核')
        self.client.post(reverse('internal_decide', args=[item.pk]), {'action': 'approved', 'opinion': '已复核'})
        item.refresh_from_db()
        self.voucher.refresh_from_db()
        self.assertEqual(item.decision, 'approved')
        self.assertEqual(self.voucher.amount, 30)
        self.assertEqual(self.voucher.summary, '内部审核凭证')
