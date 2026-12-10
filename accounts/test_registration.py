from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.test import Client, TestCase
from django.urls import reverse

from inventory.models import TableOperationAudit

from .models import InternalDecision, InternalMessage, Position, RegistrationStatus, Role, User


class RegistrationTests(TestCase):
    password = 'Qk@7WaR2!z'

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user('review-admin', role=Role.ADMIN)
        cls.second_admin = User.objects.create_superuser('second-admin', 'admin@example.com', 'AdminTest!87')
        cls.inactive_admin = User.objects.create_user('inactive-admin', role=Role.ADMIN, is_active=False)
        cls.production = User.objects.create_user('regular-production', role=Role.ENGINEER, department='生产部')

    def submit(self, **changes):
        return self.client.post(reverse('register'), {
            'username': 'staff-no-724', 'login_name': '邹小川', 'first_name': '邹小川', 'department': '生产部',
            'password1': self.password, 'password2': self.password, **changes,
        })

    def pending(self):
        response = self.submit(role=Role.ADMIN, position=Position.GM, is_active='on', is_superuser='on')
        self.assertRedirects(response, reverse('accounts_login'), fetch_redirect_response=False)
        return User.objects.get(username='staff-no-724')

    def login(self, identifier, password=None):
        return self.client.post(reverse('accounts_login'), {
            'username': identifier, 'password': self.password if password is None else password,
        })

    def test_registration_sends_admin_only_todo_and_approval_enables_both_logins(self):
        self.assertContains(self.client.get(reverse('accounts_login')), '注册新账号')
        signup = self.client.get(reverse('register'))
        self.assertContains(signup, '申请部门')
        self.assertContains(signup, '出货部')
        target = self.pending()
        self.assertContains(self.client.get(reverse('accounts_login')), '审批通过后才能登录')
        self.assertEqual((target.role, target.position, target.registration_status, target.department),
                         (Role.VIEWER, Position.STAFF, RegistrationStatus.PENDING, '生产部'))
        self.assertFalse(target.is_active or target.is_staff or target.is_superuser)
        self.assertTrue(target.check_password(self.password))
        notice = InternalMessage.objects.get(source_kind='registration', source_id=target.pk)
        self.assertCountEqual(notice.deliveries.values_list('recipient_id', 'department'),
                              [(self.admin.pk, ''), (self.second_admin.pk, '')])
        self.assertNotIn(self.password, notice.body)
        self.assertFalse(any(self.password in str(record.submitted) for record in TableOperationAudit.objects.all()))
        for value in (target.username, target.login_name):
            self.assertEqual(self.login(value).status_code, 200)
            self.assertNotIn(SESSION_KEY, self.client.session)

        review = reverse('registration_review', args=[target.pk])
        self.client.force_login(self.production)
        self.assertEqual(self.client.get(review).status_code, 403)
        self.assertEqual(self.client.post(review, {'action': 'approve'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('internal_detail', args=[notice.pk])).status_code, 404)

        self.client.force_login(self.admin)
        inbox = self.client.get(reverse('internal_inbox'), {'tab': 'sign'})
        self.assertContains(inbox, '审核注册')
        self.assertContains(inbox, f'href="{review}"')
        self.assertContains(self.client.get(reverse('user_list'), {'status': 'pending'}), target.login_name)
        self.assertContains(self.client.get(reverse('internal_detail', args=[notice.pk])), f'href="{review}"')
        self.assertContains(self.client.get(review), '同意并启用')
        edit = reverse('user_edit', args=[target.pk])
        self.assertRedirects(self.client.post(edit, {'is_active': 'on'}), review, fetch_redirect_response=False)
        self.assertEqual(self.client.post(review, {'action': 'approve'}).status_code, 200)
        target.refresh_from_db()
        self.assertFalse(target.is_active)
        payload = {'action': 'approve', 'department': '工程部', 'role': Role.ENGINEER, 'position': Position.STAFF,
                   'opinion': '已核实身份'}
        self.assertRedirects(self.client.post(review, payload), review, fetch_redirect_response=False)
        self.assertEqual(self.client.post(review, {'action': 'reject'}).status_code, 302)
        target.refresh_from_db()
        notice.refresh_from_db()
        self.assertEqual((target.registration_status, target.is_active, target.department, target.role),
                         (RegistrationStatus.APPROVED, True, '工程部', Role.ENGINEER))
        self.assertEqual((notice.decision, notice.opinion), (InternalDecision.APPROVED, '已核实身份'))
        self.assertEqual(notice.deliveries.filter(handled=True, handled_by=self.admin).count(), 2)

        self.client.logout()
        self.assertEqual(self.login(target.login_name, 'wrong-password').status_code, 200)
        for value in (target.username, target.login_name):
            self.assertRedirects(self.login(value), reverse('workspace_home'), fetch_redirect_response=False)
            self.assertEqual(int(self.client.session[SESSION_KEY]), target.pk)
            self.assertContains(self.client.get(reverse('workspace_home')), '退出系统')
            self.assertEqual(self.client.get(reverse('accounts_logout')).status_code, 405)
            self.assertRedirects(self.client.post(reverse('accounts_logout'), {'next': '/workspace/'}),
                                 reverse('accounts_login'), fetch_redirect_response=False)
            self.assertNotIn(SESSION_KEY, self.client.session)
            self.assertEqual(self.client.get(reverse('workspace_home')).status_code, 302)

    def test_rejected_account_cannot_login_and_is_not_in_pending_queue(self):
        target = self.pending()
        self.client.force_login(self.admin)
        review = reverse('registration_review', args=[target.pk])
        self.assertRedirects(self.client.post(review, {'action': 'reject'}), review, fetch_redirect_response=False)
        target.refresh_from_db()
        self.assertEqual(target.registration_status, RegistrationStatus.REJECTED)
        self.assertFalse(target.has_usable_password())
        self.assertContains(self.client.get(reverse('user_list'), {'status': 'pending'}), '暂无待审核申请')
        self.client.logout()
        self.assertEqual(self.login(target.login_name).status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_invalid_department_and_identifier_conflicts_are_rejected(self):
        User.objects.filter(pk=self.admin.pk).update(login_name='review-alias')
        for data, field in (({'department': '任意部门'}, 'department'),
                            ({'username': 'REVIEW-ALIAS'}, 'username'),
                            ({'login_name': 'REVIEW-ADMIN'}, 'login_name'),
                            ({'login_name': 'STAFF-NO-724'}, 'login_name')):
            with self.subTest(field=field):
                response = self.submit(**data)
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context['form'].errors)
        self.assertFalse(InternalMessage.objects.exists())

    def test_admin_can_create_edit_and_delete_accounts_with_login_name(self):
        self.client.force_login(self.admin)
        create = reverse('user_create')
        payload = {'username': 'admin-created', 'login_name': '创建别名', 'password': self.password,
                   'first_name': '姓名', 'email': 'new@example.com', 'role': Role.PURCHASER, 'department': '采购部'}
        collision = self.client.post(create, {**payload, 'login_name': self.production.username})
        self.assertContains(collision, '已被其他账号或用户名占用')
        self.assertRedirects(self.client.post(create, payload), reverse('user_list'))
        target = User.objects.get(username=payload['username'])
        self.assertEqual((target.login_name, target.department, target.role), ('创建别名', '采购部', Role.PURCHASER))
        edit = reverse('user_edit', args=[target.pk])
        self.assertContains(self.client.get(edit), target.login_name)
        self.assertRedirects(self.client.post(edit, {**payload, 'login_name': '新别名', 'first_name': '新姓名',
                                                    'department': '仓库部', 'is_active': 'on'}), reverse('user_list'))
        target.refresh_from_db()
        self.assertEqual((target.login_name, target.first_name, target.department), ('新别名', '新姓名', '仓库部'))
        self.assertRedirects(self.client.post(reverse('user_delete', args=[target.pk])), reverse('user_list'))
        self.assertFalse(User.objects.filter(pk=target.pk).exists())

    def test_logout_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.production)
        route = reverse('accounts_logout')
        self.assertEqual(client.post(route).status_code, 403)
        client.get(reverse('workspace_home'))
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(client.post(route, {'csrfmiddlewaretoken': token}).status_code, 302)
        self.assertNotIn(SESSION_KEY, client.session)
