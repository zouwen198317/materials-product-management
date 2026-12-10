from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from decimal import Decimal
from datetime import date

from inventory.models import OutboundOrder
from .models import Project, ProjectDevice, ProjectReceipt


class ProjectDeviceDeleteTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            username='admin-device', password='test', role='admin')
        self.viewer = user_model.objects.create_user(
            username='viewer-device', password='test', role='viewer')
        self.project = Project.objects.create(code='PD-1', name='设备删除测试')
        self.device = ProjectDevice.objects.create(
            project=self.project, code='D-1', name='测试设备')
        self.url = reverse('project_device_delete', args=[self.device.pk])

    def test_admin_can_delete_unreferenced_device(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url)
        self.assertRedirects(response, reverse('project_detail', args=[self.project.pk]))
        self.assertFalse(ProjectDevice.objects.filter(pk=self.device.pk).exists())

    def test_admin_cannot_delete_device_referenced_by_issue(self):
        OutboundOrder.objects.create(
            order_no='PD-ISSUE-1', project=self.project, device=self.device,
            operator=self.admin)
        self.client.force_login(self.admin)
        response = self.client.post(self.url)
        self.assertRedirects(response, reverse('project_detail', args=[self.project.pk]))
        self.assertTrue(ProjectDevice.objects.filter(pk=self.device.pk).exists())

    def test_non_admin_cannot_delete_device(self):
        self.client.force_login(self.viewer)
        response = self.client.post(self.url)
        self.assertRedirects(response, reverse('project_list'))
        self.assertTrue(ProjectDevice.objects.filter(pk=self.device.pk).exists())

    def test_project_manager_can_edit_device_from_project(self):
        manager = get_user_model().objects.create_user(
            username='pm-device-edit', password='test', role='pm')
        self.client.force_login(manager)
        response = self.client.post(
            reverse('project_device_edit', args=[self.device.pk]), {
                'code': 'D-1', 'name': '更新后的设备', 'model': 'M2',
                'location': '二号线',
            })
        self.assertRedirects(response, reverse('project_detail', args=[self.project.pk]))
        self.device.refresh_from_db()
        self.assertEqual(self.device.name, '更新后的设备')


class ProjectReceiptTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(
            username='project-money-admin', password='test', role='admin')
        self.project = Project.objects.create(
            code='PAY-1', name='项目收款记录测试', contract_amount=Decimal('500.00'))
        self.client.force_login(self.admin)

    def test_project_receipts_are_individual_records_and_recalculate_total(self):
        response = self.client.post(
            reverse('project_receipt_create', args=[self.project.pk]), {
                'receipt_date': '2026-11-20', 'amount': '120.00',
                'method': '转账', 'note': '第一期',
            })
        self.assertRedirects(response, reverse('project_detail', args=[self.project.pk]))
        receipt = ProjectReceipt.objects.get(project=self.project)
        self.project.refresh_from_db()
        self.assertEqual(self.project.paid_amount, Decimal('120.00'))
        self.assertEqual(receipt.operator, self.admin)

        detail = self.client.get(reverse('project_detail', args=[self.project.pk]))
        self.assertContains(detail, '项目收款记录')
        self.assertContains(detail, '第一期')

        response = self.client.post(reverse('project_receipt_delete', args=[receipt.pk]))
        self.assertRedirects(response, reverse('project_detail', args=[self.project.pk]))
        self.project.refresh_from_db()
        self.assertEqual(self.project.paid_amount, Decimal('0.00'))
        self.assertFalse(ProjectReceipt.objects.filter(pk=receipt.pk).exists())

    def test_project_receipt_edit_recalculates_cached_total(self):
        receipt = ProjectReceipt.objects.create(
            project=self.project, receipt_date=date(2026, 11, 20),
            amount=Decimal('120.00'), operator=self.admin)
        self.project.paid_amount = receipt.amount
        self.project.save(update_fields=['paid_amount'])

        response = self.client.post(
            reverse('project_receipt_edit', args=[receipt.pk]), {
                'receipt_date': '2026-11-21', 'amount': '180.00',
                'method': '转账', 'note': '修正金额',
            })
        self.assertRedirects(response, reverse('project_detail', args=[self.project.pk]))
        receipt.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(receipt.amount, Decimal('180.00'))
        self.assertEqual(self.project.paid_amount, Decimal('180.00'))

    def test_over_contract_receipts_and_invoices_are_reported_without_negative_balances(self):
        self.project.paid_amount = Decimal('600.00')
        self.project.invoiced_amount = Decimal('550.00')
        self.project.save(update_fields=['paid_amount', 'invoiced_amount'])

        self.assertEqual(self.project.unpaid_amount, Decimal('0.00'))
        self.assertEqual(self.project.overpaid_amount, Decimal('100.00'))
        self.assertEqual(self.project.uninvoiced_amount, Decimal('0.00'))
        self.assertEqual(self.project.overinvoiced_amount, Decimal('50.00'))
        self.assertEqual(self.project.payment_progress, 100.0)

    def test_project_with_invoice_is_archived_instead_of_cascade_deleted(self):
        self.project.invoices.create(
            invoice_date=date(2026, 11, 20), amount=Decimal('10.00'))
        response = self.client.post(reverse('project_delete', args=[self.project.pk]))
        self.assertRedirects(response, reverse('project_list'))
        self.project.refresh_from_db()
        self.assertEqual(self.project.status, 'archived')
        self.assertEqual(self.project.invoices.count(), 1)
