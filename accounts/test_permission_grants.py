from django.test import Client, TestCase, override_settings
from django.urls import reverse

from inventory.models import TableOperationAudit

from .models import InternalMessage, PermissionGrant as Grant, Position, RegistrationStatus, Role, User


class PermissionGrantTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser('site-admin', password='Regression!48')
        cls.worker = User.objects.create_user('warehouse-user', role=Role.VIEWER, department='仓库部')

    def edit(self, *grants, client=None, target=None, follow=False, **changes):
        target = target or self.worker
        return (client or self.client).post(reverse('user_edit', args=[target.pk]), {
            'username': target.username, 'is_active': 'on', 'update_grants': '1', 'grants': grants, **changes,
        }, follow=follow)

    def register(self):
        response = Client().post(reverse('register'), {
            'username': 'apply-account', 'login_name': '测试用户名', 'first_name': '测试申请', 'department': '生产部',
            'password1': 'Qk@7WaR2!z', 'password2': 'Qk@7WaR2!z', 'grants': [Grant.ADMIN], 'grant_admin': 'on',
        })
        self.assertRedirects(response, reverse('accounts_login'), fetch_redirect_response=False)
        user = User.objects.get(username='apply-account')
        self.assertEqual(user.registration_status, RegistrationStatus.PENDING)
        self.assertFalse(user.permission_grants)
        return user

    def test_multiple_grants_unlock_module_pages_without_department_messages(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('user_edit', args=[self.worker.pk])), '顶级管理员（全站权限）')
        grants = [Grant.PURCHASE, Grant.SALES, Grant.PRODUCTION, Grant.ENGINEERING, Grant.FINANCE]
        self.assertRedirects(self.edit(*grants), reverse('user_list'), fetch_redirect_response=False)
        self.worker.refresh_from_db()
        self.assertCountEqual(self.worker.permission_grants, grants)
        self.assertEqual((self.worker.role, self.worker.department), (Role.VIEWER, '仓库部'))
        audit = TableOperationAudit.objects.get(table='用户权限', action='更新额外权限')
        self.assertEqual((audit.actor, audit.details['before']), (self.admin.username, []))
        self.assertCountEqual(audit.details['after'], self.worker.permission_grant_labels)

        self.client.force_login(self.worker)
        for page in ('purchase_create', 'customer_order_create', 'product_create', 'production_schedule_create',
                     'project_create', 'finance_list'):
            with self.subTest(page=page):
                self.assertEqual(self.client.get(reverse(page)).status_code, 200)
        for dept in ('procurement', 'business', 'production', 'engineering', 'finance'):
            self.assertEqual(self.client.get(reverse('department_workspace', args=[dept])).status_code, 200)
            self.assertEqual(self.client.get(reverse('department_messages', args=[dept])).status_code, 403)
        self.assertEqual(self.client.get(reverse('department_messages', args=['warehouse'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin:index')).status_code, 302)

        self.client.force_login(self.admin)
        self.assertRedirects(self.edit(), reverse('user_list'), fetch_redirect_response=False)
        self.worker.refresh_from_db()
        self.assertFalse(self.worker.permission_grants)
        audit = TableOperationAudit.objects.filter(table='用户权限', action='更新额外权限').first()
        self.assertCountEqual(audit.details['before'], [Grant(code).label for code in grants])
        self.assertEqual(audit.details['after'], [])

    def test_invalid_or_non_admin_submissions_cannot_elevate(self):
        self.client.force_login(self.admin)
        self.edit(Grant.PURCHASE)
        self.edit(Grant.ADMIN, 'invalid-grant')
        self.worker.refresh_from_db()
        self.assertEqual(self.worker.permission_grants, [Grant.PURCHASE])
        # A legacy edit without permission fields must not clear existing grants.
        self.client.post(reverse('user_edit', args=[self.worker.pk]), {'username': self.worker.username, 'is_active': 'on'})
        self.client.force_login(self.worker)
        self.assertGreaterEqual(self.edit(Grant.ADMIN).status_code, 300)
        response = self.client.post(reverse('profile'), {'first_name': '测试', 'grants': Grant.ADMIN, 'grant_admin': 'on'})
        self.assertRedirects(response, reverse('profile'), fetch_redirect_response=False)
        self.worker.refresh_from_db()
        self.assertEqual(self.worker.permission_grants, [Grant.PURCHASE])
        self.assertEqual(self.worker.first_name, '测试')
        self.assertFalse(self.worker.can_view_sales_amount())
        with override_settings(DEPLOY_SITE_ID='legacy'):
            self.assertFalse(self.worker.can_view_purchase_price())

    def test_top_grant_can_administer_then_loses_access_on_next_request(self):
        self.client.force_login(self.admin)
        self.edit(Grant.ADMIN, Grant.PRODUCTION)
        self.worker.refresh_from_db()
        self.assertFalse(self.worker.is_staff or self.worker.is_superuser)
        delegated = Client()
        delegated.force_login(self.worker)
        for page in ('admin:index', 'user_list', 'finance_list'):
            self.assertEqual(delegated.get(reverse(page)).status_code, 200)
        self.assertTrue(self.worker.can_view_purchase_price() and self.worker.can_view_sales_amount())
        self.assertEqual(delegated.get(reverse('department_messages', args=['finance'])).status_code, 200)
        application = self.register()
        notice = InternalMessage.objects.get(source_kind='registration', source_id=application.pk)
        self.assertTrue(notice.deliveries.filter(recipient=self.worker).exists())
        self.assertContains(delegated.get(reverse('internal_detail', args=[notice.pk])), '注册审核')
        review = reverse('registration_review', args=[application.pk])
        self.assertRedirects(delegated.post(review, {
            'action': 'approve', 'role': Role.VIEWER, 'department': '生产部', 'position': Position.STAFF,
            'grants': [Grant.PRODUCTION],
        }), review, fetch_redirect_response=False)
        application.refresh_from_db()
        self.assertTrue(application.is_active and application.has_grant(Grant.PRODUCTION))

        self.edit(Grant.PRODUCTION)
        self.worker.refresh_from_db()
        self.assertEqual((self.worker.department, self.worker.role, self.worker.permission_grants),
                         ('仓库部', Role.VIEWER, [Grant.PRODUCTION]))
        for page in ('admin:index', 'user_list'):
            self.assertEqual(delegated.get(reverse(page)).status_code, 302)
        self.assertEqual(delegated.get(review).status_code, 403)
        self.assertEqual(delegated.get(reverse('internal_detail', args=[notice.pk])).status_code, 404)
        self.assertEqual(delegated.get(reverse('department_messages', args=['finance'])).status_code, 403)
        self.assertEqual(delegated.get(reverse('production_schedule_create')).status_code, 200)

    def test_last_effective_admin_cannot_revoke_or_deactivate_self(self):
        self.client.force_login(self.admin)
        self.edit(Grant.ADMIN)
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.client.force_login(self.worker)
        for grants, changes in [((), {}), ((Grant.ADMIN,), {'is_active': ''})]:
            self.assertContains(self.edit(*grants, follow=True, **changes), '不能停用或撤销最后一个有效管理员')
            self.worker.refresh_from_db()
            self.assertTrue(self.worker.is_active and self.worker.has_grant(Grant.ADMIN))

    def test_purchase_grant_does_not_remove_existing_sales_access(self):
        sales = User(role=Role.SALES, department='业务部', grant_purchase=True)
        self.assertTrue(sales.can_view_purchase_price() and sales.can_view_sales_amount())
        buyer = User(role=Role.PURCHASER, department='采购部', position=Position.DIRECTOR, grant_finance=True)
        self.assertTrue(buyer.is_factory_purchase_only)
        self.assertFalse(buyer.can_view_sales_amount())
        buyer.grant_sales = True
        self.assertTrue(buyer.can_view_sales_amount())
