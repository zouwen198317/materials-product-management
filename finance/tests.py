from datetime import date
from decimal import Decimal
from unittest.mock import Mock
from io import BytesIO

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import Role, User
from .forms import FinanceAttachmentForm, MAX_ATTACHMENT_SIZE
from .models import EntryKind, FinanceAttachment, FinanceEntry


class FinanceAccessTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('finance-admin', password='pass12345', role=Role.ADMIN)
        self.viewer = User.objects.create_user('finance-viewer', password='pass12345', role=Role.VIEWER)

    def test_anonymous_redirects_to_login(self):
        response = self.client.get(reverse('finance_list'))
        self.assertRedirects(response, '/accounts/login/?next=/finance/')

    def test_non_admin_is_denied(self):
        self.client.force_login(self.viewer)
        for url in (reverse('finance_list'), reverse('finance_export'), reverse('finance_create')):
            self.assertRedirects(self.client.get(url), reverse('dashboard'))

    def test_admin_can_create_and_export_with_running_balance(self):
        self.client.force_login(self.admin)
        FinanceEntry.objects.create(date=date(2026, 11, 1), kind=EntryKind.OPENING,
                                   summary='期初余额', amount=Decimal('100'), operator=self.admin)
        FinanceEntry.objects.create(date=date(2026, 11, 2), kind=EntryKind.EXPENSE,
                                   summary='办公用品', amount=Decimal('20'), operator=self.admin)
        response = self.client.get(reverse('finance_list'))
        self.assertContains(response, '80.00')
        response = self.client.get(reverse('finance_export'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('spreadsheetml', response['Content-Type'])

    def test_filtered_export_keeps_ledger_running_balance_and_separates_opening(self):
        self.client.force_login(self.admin)
        FinanceEntry.objects.create(
            date=date(2026, 1, 1), kind=EntryKind.OPENING, summary='期初',
            amount=Decimal('100.00'), operator=self.admin, project='公司')
        FinanceEntry.objects.create(
            date=date(2026, 1, 2), kind=EntryKind.EXPENSE, summary='办公用品',
            amount=Decimal('20.00'), operator=self.admin, project='办公')
        FinanceEntry.objects.create(
            date=date(2026, 1, 3), kind=EntryKind.INCOME, summary='项目回款',
            amount=Decimal('50.00'), operator=self.admin, project='项目A')

        response = self.client.get(reverse('finance_export'), {'project': '项目A'})
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        worksheet = workbook.active
        row = list(worksheet.iter_rows(min_row=2, values_only=True))[0]
        self.assertEqual(row[4], 0)
        self.assertEqual(row[5], 50)
        self.assertEqual(row[6], 0)
        self.assertEqual(row[7], 130)

    def test_admin_can_create_record(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('finance_list'), {
            'date': '2026-11-18', 'voucher_no': '3', 'kind': EntryKind.INCOME,
            'summary': '收取备用金', 'amount': '20000.00', 'purpose': '',
            'project': '园区改造 A-01',
            'operator_name': '小王',
        })
        self.assertRedirects(response, reverse('finance_list'))
        entry = FinanceEntry.objects.get()
        self.assertEqual(entry.operator, self.admin)
        self.assertEqual(entry.operator_name, '小王')
        self.assertEqual(entry.amount, Decimal('20000.00'))
        self.assertEqual(entry.project, '园区改造 A-01')

        response = self.client.get(reverse('finance_list'), {'project': 'A-01'})
        self.assertContains(response, 'data-key="finance"')
        payload = self.client.get(reverse('table_data', args=['finance']),
                                  {'project': 'A-01'}).json()
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload['rows'][0]['values']['project'], '园区改造 A-01')
        self.assertEqual(payload['rows'][0]['values']['amount'], '20000.00')
        self.assertEqual(payload['totals']['income']['value'], '20000.00')

    def test_admin_can_edit_and_delete_records(self):
        entry = FinanceEntry.objects.create(
            date=date(2026, 11, 1), kind=EntryKind.EXPENSE, summary='原摘要',
            amount=Decimal('25.00'), operator=self.admin, operator_name='经办人甲',
        )
        self.client.force_login(self.admin)
        edit_url = reverse('finance_edit', args=[entry.pk])
        self.assertEqual(self.client.get(edit_url).status_code, 200)
        response = self.client.post(edit_url, {
            'date': '2026-11-02', 'voucher_no': 'V-2', 'kind': EntryKind.INCOME,
            'summary': '修改后的摘要', 'amount': '40.00', 'purpose': '退款',
            'project': '', 'operator_name': '经办人乙',
        })
        self.assertRedirects(response, reverse('finance_list'))
        entry.refresh_from_db()
        self.assertEqual(entry.summary, '修改后的摘要')
        self.assertEqual(entry.operator_name, '经办人乙')
        self.assertEqual(entry.amount, Decimal('40.00'))

        response = self.client.post(reverse('finance_delete', args=[entry.pk]))
        self.assertRedirects(response, reverse('finance_list'))
        self.assertFalse(FinanceEntry.objects.filter(pk=entry.pk).exists())

    def test_non_admin_cannot_edit_or_delete_records(self):
        entry = FinanceEntry.objects.create(
            date=date.today(), kind=EntryKind.EXPENSE, summary='权限测试',
            amount=Decimal('10.00'), operator=self.admin, operator_name='经办人',
        )
        self.client.force_login(self.viewer)
        self.assertRedirects(
            self.client.get(reverse('finance_edit', args=[entry.pk])), reverse('dashboard'))
        self.assertRedirects(
            self.client.post(reverse('finance_delete', args=[entry.pk])), reverse('dashboard'))
        self.assertTrue(FinanceEntry.objects.filter(pk=entry.pk).exists())

    def test_create_form_is_available_from_the_list_and_preserves_validation_input(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('finance_list'))
        self.assertContains(response, 'data-key="finance"')
        self.assertContains(response, 'id="jbr-new"')
        self.assertContains(response, '＋新增')

        response = self.client.get(reverse('table_form', args=['finance']))
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="date"', response.json()['html'])
        self.assertIn('name="operator_name"', response.json()['html'])

        response = self.client.post(reverse('table_form', args=['finance']), {
            'date': '2026-11-18', 'voucher_no': '', 'kind': EntryKind.EXPENSE,
            'summary': '校验失败保留内容', 'amount': '0', 'purpose': '',
            'project': '', 'operator_name': '管理员',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('校验失败保留内容', response.json()['html'])
        self.assertIn('amount', response.json()['errors'])
        self.assertEqual(FinanceEntry.objects.count(), 0)

    def test_attachment_upload_is_admin_only_and_downloads_privately(self):
        entry = FinanceEntry.objects.create(
            date=date.today(), kind=EntryKind.EXPENSE, summary='附件测试',
            amount=Decimal('12.00'), operator=self.admin, operator_name='经办人甲',
        )
        self.client.force_login(self.admin)
        upload_response = self.client.post(
            reverse('finance_attachment_upload', args=[entry.pk]),
            {'attachment': SimpleUploadedFile('receipt.txt', b'receipt data')},
        )
        self.assertRedirects(upload_response, reverse('finance_list'))
        attachment = FinanceAttachment.objects.get(entry=entry)
        download = self.client.get(reverse('finance_attachment_download', args=[attachment.pk]))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b''.join(download.streaming_content), b'receipt data')

        self.client.force_login(self.viewer)
        self.assertRedirects(
            self.client.get(reverse('finance_attachment_download', args=[attachment.pk])),
            reverse('dashboard'),
        )

    def test_attachment_size_is_limited_to_100mb(self):
        form = FinanceAttachmentForm()
        form.cleaned_data = {'attachment': Mock(size=MAX_ATTACHMENT_SIZE + 1)}
        with self.assertRaises(ValidationError):
            form.clean_attachment()
