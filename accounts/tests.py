from django.test import TestCase
from django.urls import reverse
from datetime import date
from decimal import Decimal

from finance.models import EntryKind, FinanceEntry
from inventory.models import Category, Item, ItemPriceHistory, latest_purchase_reference
from inventory.models import InboundOrder, SupplierPayment
from projects.models import Project, ProjectReceipt
from inventory.models import InboundLine

from .identity import national_id_hash
from .models import Role, SystemResetAudit, User


class SystemResetTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='reset-admin', password='CorrectHorse99!', role=Role.ADMIN,
            first_name='清理', last_name='管理员', phone='13800000000',
            national_id_hash=national_id_hash('11010519491231002X'),
        )
        self.other = User.objects.create_user(
            username='keep-user', password='KeepMe123!', role=Role.ENGINEER)
        self.category = Category.objects.create(name='重置测试分类')
        self.item = Item.objects.create(
            category=self.category, code='RESET-ITEM', name='受保护分类的物料')
        self.inbound = InboundOrder.objects.create(
            order_no='IN-RESET-TEST', operator=self.admin)
        self.inbound_line = self.inbound.lines.create(
            item=self.item, quantity=1, unit_price='10.00')
        self.project = Project.objects.create(code='RESET-1', name='试跑项目')
        self.finance_entry = FinanceEntry.objects.create(
            date=date.today(), kind=EntryKind.INCOME, summary='需保留的财务记录',
            amount='88.00', operator=self.admin, operator_name='测试经办人')
        self.client.force_login(self.admin)

    def reset_payload(self, **overrides):
        payload = {'password': 'CorrectHorse99!'}
        payload.update(overrides)
        return payload

    def test_wrong_password_does_not_delete_data(self):
        response = self.client.post(
            reverse('system_reset'), self.reset_payload(password='wrong'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        self.assertTrue(Category.objects.filter(pk=self.category.pk).exists())
        self.assertEqual(SystemResetAudit.objects.count(), 0)

    def test_business_deletion_order_places_dependents_before_referenced_rows(self):
        from .views import _business_models_in_delete_order

        ordered = _business_models_in_delete_order({'inventory', 'projects'})
        positions = {model._meta.label: index for index, model in enumerate(ordered)}
        self.assertLess(positions['inventory.InboundLine'], positions['inventory.InboundOrder'])
        self.assertLess(positions['inventory.Item'], positions['inventory.Category'])
        self.assertLess(positions['projects.ProjectInvoice'], positions['projects.Project'])

    def test_success_clears_business_data_and_preserves_every_user(self):
        self.project.invoices.create(
            invoice_date=date.today(), amount='10.00', invoice_no='RESET-INV')
        ProjectReceipt.objects.create(
            project=self.project, receipt_date=date.today(), amount='5.00')
        response = self.client.post(
            reverse('system_reset'), self.reset_payload(), follow=True)
        self.assertRedirects(response, reverse('system_reset'))
        self.assertEqual(Project.objects.count(), 0)
        self.assertEqual(Category.objects.count(), 0)
        self.assertEqual(Item.objects.count(), 0)
        self.assertEqual(InboundOrder.objects.count(), 0)
        self.assertTrue(FinanceEntry.objects.filter(pk=self.finance_entry.pk).exists())
        self.assertSetEqual(
            set(User.objects.values_list('username', flat=True)),
            {'reset-admin', 'keep-user'},
        )
        self.assertEqual(SystemResetAudit.objects.count(), 1)
        self.assertEqual(SystemResetAudit.objects.get().national_id_last4, '')

    def test_finance_reset_only_clears_finance_records(self):
        response = self.client.post(
            reverse('finance_reset'), self.reset_payload(), follow=True)
        self.assertRedirects(response, reverse('system_reset'))
        self.assertFalse(FinanceEntry.objects.exists())
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        self.assertTrue(Item.objects.filter(pk=self.item.pk).exists())
        self.assertEqual(
            SystemResetAudit.objects.get().operation, 'finance_reset')

    def test_non_admin_cannot_open_reset_page(self):
        self.client.force_login(self.other)
        response = self.client.get(reverse('system_reset'))
        self.assertRedirects(response, '/dashboard/')
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())

    def test_admin_reset_page_has_separate_finance_action(self):
        response = self.client.get(reverse('system_reset'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '确认清空业务数据')
        self.assertContains(response, '一键清空财务数据')

    def test_column_zero_changes_only_allowed_field_and_keeps_rows(self):
        from decimal import Decimal

        self.project.contract_amount = Decimal('1250.00')
        self.project.save(update_fields=['contract_amount'])
        payload = self.reset_payload(
            model_field='projects.Project.contract_amount',
        )
        response = self.client.post(reverse('zero_business_column'), payload)
        self.assertRedirects(response, reverse('system_reset'))
        self.project.refresh_from_db()
        self.assertEqual(self.project.contract_amount, Decimal('0.00'))
        self.assertTrue(Project.objects.filter(pk=self.project.pk).exists())
        audit = SystemResetAudit.objects.get(operation='column_zero')
        self.assertEqual(audit.target_model, 'projects.Project')
        self.assertEqual(audit.target_field, 'contract_amount')
        self.assertEqual(audit.affected_rows, 1)

    def test_column_zero_rejects_inventory_quantity_columns(self):
        payload = self.reset_payload(
            model_field='inventory.InboundLine.quantity',
        )
        response = self.client.post(reverse('zero_business_column'), payload)
        self.assertRedirects(response, reverse('system_reset'))
        self.assertEqual(SystemResetAudit.objects.count(), 0)

    def test_zeroing_payment_amount_recalculates_order_total(self):
        from decimal import Decimal

        order = InboundOrder.objects.create(
            order_no='IN-RESET-1', operator=self.admin,
            paid_amount=Decimal('50.00'),
        )
        payment = SupplierPayment.objects.create(
            order=order, amount=Decimal('50.00'))
        payload = self.reset_payload(
            model_field='inventory.SupplierPayment.amount',
        )
        self.client.post(reverse('zero_business_column'), payload)
        payment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(payment.amount, Decimal('0.00'))
        self.assertEqual(order.paid_amount, Decimal('0.00'))

    def test_zeroing_item_reference_price_adds_current_zero_price_event(self):
        self.assertEqual(latest_purchase_reference(self.item.pk), Decimal('10.00'))
        payload = self.reset_payload(model_field='inventory.Item.purchase_price')

        response = self.client.post(reverse('zero_business_column'), payload)

        self.assertRedirects(response, reverse('system_reset'))
        self.item.refresh_from_db()
        self.assertEqual(self.item.purchase_price, Decimal('0.00'))
        self.assertEqual(latest_purchase_reference(self.item.pk), Decimal('0.00'))
        self.assertEqual(
            ItemPriceHistory.objects.filter(item=self.item, active=True).count(), 2)


class UserManagementTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='user-admin', password='AdminPass193!', role=Role.ADMIN)
        self.target = User.objects.create_user(
            username='old-name', password='OldPass193!', role=Role.ENGINEER)
        self.client.force_login(self.admin)

    def edit_payload(self, **overrides):
        payload = {
            'username': self.target.username,
            'role': Role.ENGINEER,
            'position': 'staff',
            'is_active': 'on',
        }
        payload.update(overrides)
        return payload

    def test_admin_can_change_username_and_password(self):
        response = self.client.post(
            reverse('user_edit', args=[self.target.pk]),
            self.edit_payload(username='new-name', password='NewPass193!'),
        )
        self.assertRedirects(response, reverse('user_list'))
        self.target.refresh_from_db()
        self.assertEqual(self.target.username, 'new-name')
        self.assertTrue(self.target.check_password('NewPass193!'))
        self.assertNotEqual(self.target.password, 'NewPass193!')

    def test_admin_cannot_assign_another_users_username(self):
        response = self.client.post(
            reverse('user_edit', args=[self.target.pk]),
            self.edit_payload(username=self.admin.username),
        )
        self.assertRedirects(response, reverse('user_edit', args=[self.target.pk]))
        self.target.refresh_from_db()
        self.assertEqual(self.target.username, 'old-name')

    def test_admin_can_create_and_delete_users(self):
        response = self.client.post(reverse('user_create'), {
            'username': 'new-user', 'password': 'NewPass193!',
            'role': Role.PURCHASER, 'position': 'staff',
        })
        self.assertRedirects(response, reverse('user_list'))
        created = User.objects.get(username='new-user')
        self.assertEqual(created.role, Role.PURCHASER)
        response = self.client.post(reverse('user_delete', args=[created.pk]))
        self.assertRedirects(response, reverse('user_list'))
        self.assertFalse(User.objects.filter(pk=created.pk).exists())

    def test_delete_deactivates_users_referenced_by_business_records(self):
        entry = FinanceEntry.objects.create(
            date=date.today(), kind=EntryKind.INCOME, summary='关联历史',
            amount=Decimal('25.00'), operator=self.target,
        )
        response = self.client.post(
            reverse('user_delete', args=[self.target.pk]), follow=True)
        self.assertRedirects(response, reverse('user_list'))
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)
        self.assertTrue(FinanceEntry.objects.filter(pk=entry.pk).exists())
