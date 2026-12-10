from uuid import uuid4

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .internal_messages import department_message_counts, personal_message_counts, publish
from .models import InternalDecision, InternalDelivery, InternalMessage, InternalMessageKind, User


class InternalMessagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sender = User.objects.create_user(username='message-sales', role='sales', department='业务部')
        cls.signer = User.objects.create_user(username='message-production', role='engineer', department='生产部')
        cls.cc = User.objects.create_user(username='message-engineering', role='engineer', department='工程部')
        cls.admin = User.objects.create_user(username='message-admin', role='admin')

    def url(self, name, *args):
        return reverse(name, args=args)

    def send(self, sign=False, **fields):
        self.client.force_login(self.sender)
        defaults = {'key': str(uuid4()), 'title': '验收请求', 'body': '<script>检查</script>',
                    'users': [self.cc.pk], 'departments': ['production']}
        if sign:
            defaults['signer'] = self.signer.pk
        return self.client.post(self.url('internal_sign_compose' if sign else 'internal_compose'), defaults | fields)

    def test_personal_and_department_states_are_independent(self):
        self.assertEqual(self.send().status_code, 302)
        message = InternalMessage.objects.get()
        department = self.url('department_message_detail', 'production', message.pk)
        personal = self.url('internal_detail', message.pk)
        self.client.force_login(self.signer)
        self.assertContains(self.client.get(self.url('department_messages', 'production')), '验收请求')
        self.assertContains(self.client.get(department), '&lt;script&gt;检查&lt;/script&gt;')
        self.assertEqual(self.client.get(personal).status_code, 404)
        self.assertEqual(self.client.post(department, {'action': 'handle'}).status_code, 302)
        self.assertContains(self.client.get(self.url('department_messages', 'production'), {'tab': 'handled'}), '验收请求')
        self.assertEqual(self.client.post(department, {'action': 'reopen'}).status_code, 302)
        self.client.force_login(self.cc)
        self.assertEqual(self.client.get(department).status_code, 403)
        self.assertEqual(self.client.post(department, {'action': 'handle'}).status_code, 403)
        self.assertIsNone(message.deliveries.get(recipient=self.cc).read_at)
        self.assertContains(self.client.get(personal), '验收请求')
        self.assertTrue(message.deliveries.get(recipient=self.cc).read_at)
        self.assertFalse(message.deliveries.get(department='production').handled)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(personal).status_code, 404)
        self.assertContains(self.client.get(department), '验收请求')

    def test_signing_with_opinion_and_result_is_idempotent(self):
        key = str(uuid4())
        self.assertEqual(self.send(sign=True, key=key).status_code, 302)
        self.assertEqual(self.send(sign=True, key=key).status_code, 302)
        message = InternalMessage.objects.get()
        detail = self.url('internal_detail', message.pk)
        endpoint = self.url('internal_decide', message.pk)
        self.client.force_login(self.cc)
        self.assertNotContains(self.client.get(detail), '批准签核')
        self.assertEqual(self.client.post(endpoint, {'action': 'approved', 'opinion': '越权签核'}).status_code, 403)
        self.client.force_login(self.signer)
        self.assertEqual(self.client.get(self.url('internal_inbox'), {'tab': 'sign'}).context['page'].paginator.count, 1)
        self.assertContains(self.client.get(detail), 'internal-red')
        self.assertEqual(self.client.post(endpoint, {'action': 'approved'}).status_code, 400)
        self.assertEqual(self.client.post(endpoint, {'action': 'approved', 'opinion': '符合要求'}).status_code, 302)
        self.assertEqual(self.client.post(endpoint, {'action': 'returned', 'opinion': '重复提交'}).status_code, 302)
        message.refresh_from_db()
        self.assertEqual((message.decision, message.opinion), ('approved', '符合要求'))
        result = message.responses.get()
        self.assertEqual(set(result.deliveries.values_list('recipient_id', 'department')),
                         {(self.sender.pk, ''), (self.cc.pk, ''), (None, 'production')})
        for actor in (self.sender, self.cc):
            self.client.force_login(actor)
            self.assertContains(self.client.get(self.url('internal_detail', result.pk)), '符合要求')
        self.assertEqual(InternalDelivery.objects.count(), 6)

    def test_sender_can_withdraw_but_cannot_sign_own_request(self):
        self.assertContains(self.send(sign=True, signer=self.sender.pk), '选择一个有效的选项')
        self.assertFalse(InternalMessage.objects.exists())
        self.assertEqual(self.send(sign=True).status_code, 302)
        record = InternalMessage.objects.get()
        self.assertEqual(self.client.post(self.url('internal_decide', record.pk), {'action': 'cancel'}).status_code, 302)
        self.assertEqual(InternalMessage.objects.get(pk=record.pk).decision, 'cancelled')
        self.assertTrue(record.responses.get().deliveries.filter(recipient=self.signer).exists())

    def test_message_type_is_first_in_both_lists_and_detail(self):
        self.client.force_login(self.signer)
        messages = [publish(key=f'test-kind:{kind}', title=f'消息 {kind}', kind=kind,
                            sender=self.sender, users=(self.signer.pk,), departments=('production',))
                    for kind in InternalMessageKind]
        for route in (self.url('internal_inbox'), self.url('department_messages', 'production')):
            response = self.client.get(route)
            self.assertContains(response, '<th scope="col">类型</th><th>主题</th>', html=True)
            for record in messages:
                self.assertContains(response, f'<td data-label="类型"><div><span class="internal-count '
                                              f'internal-kind-{record.kind}">{record.get_kind_display()}</span>'
                                              '</div></td>', html=True)
        for record in messages:
            detail = self.client.get(self.url('internal_detail', record.pk))
            self.assertContains(detail, f'<h2><span class="internal-count internal-kind-{record.kind}">'
                                        f'{record.get_kind_display()}</span> {record.title}</h2>', html=True)

    def test_platform_counts_stay_until_handled_or_signed(self):
        notice = publish(key='pending-count:notice', title='待办理通知', sender=self.sender,
                         users=(self.signer.pk,), departments=('production',))

        direct = notice.deliveries.get(recipient=self.signer)
        direct.read_at = timezone.now()
        direct.save(update_fields=['read_at'])
        self.assertEqual(personal_message_counts(self.signer)['pending'], 1)

        self.client.force_login(self.signer)
        self.assertEqual(self.client.get(self.url('department_message_detail', 'production', notice.pk)).status_code, 200)
        self.assertEqual(department_message_counts(self.signer)['production']['pending'], 1)
        workspace = self.client.get(self.url('workspace_home'))
        self.assertContains(workspace, 'data-message-count="total" title="信息总数">（1）</span>')
        self.assertContains(workspace, 'data-message-department="production"')
        self.assertContains(workspace, '未处理<span data-message-count="unhandled">（1）</span>')
        self.assertContains(workspace, '未签核<span data-message-count="sign">（0）</span>')

        self.assertEqual(self.client.post(self.url('department_message_detail', 'production', notice.pk),
                                          {'action': 'handle'}).status_code, 302)
        self.assertEqual(department_message_counts(self.signer)['production']['pending'], 0)
        self.assertEqual(self.client.post(self.url('internal_read', notice.pk), {'action': 'handle'}).status_code, 302)
        self.assertEqual(personal_message_counts(self.signer)['pending'], 0)

        request = publish(key='pending-count:sign', title='待签核请求', sender=self.sender,
                          kind=InternalMessageKind.REQUEST, signer=self.signer, decision=InternalDecision.PENDING,
                          users=(self.cc.pk,), departments=('production',))
        department_list = self.url('department_messages', 'production')
        self.client.get(self.url('internal_detail', request.pk))
        self.client.get(self.url('department_message_detail', 'production', request.pk))
        self.assertEqual(personal_message_counts(self.signer)['pending'], 1)
        self.assertEqual(personal_message_counts(self.cc)['pending'], 0)
        self.assertEqual(department_message_counts(self.signer)['production']['pending'], 1)
        self.assertContains(self.client.get(department_list), request.title)
        for path, filter_tab in ((department_list, 'unhandled'), (self.url('internal_inbox'), 'pending')):
            self.assertNotContains(self.client.get(path, {'tab': filter_tab}), request.title)
            self.assertContains(self.client.get(path, {'tab': 'sign'}), request.title)
        self.assertEqual(self.client.get(self.url('internal_alert_feed')).json()['message_counts'], {
            'personal': {'total': 2, 'unread': 0, 'unhandled': 0, 'sign': 1, 'pending': 1},
            'departments': {'production': {'total': 2, 'unhandled': 0, 'sign': 1, 'pending': 1}},
        })
        self.assertEqual(self.client.get(self.url('internal_alert_feed')).json()['pending_counts'], {
            'personal': 1, 'departments': {'production': 1},
        })

        request.decision = InternalDecision.APPROVED
        request.save(update_fields=['decision'])
        self.assertEqual(personal_message_counts(self.signer)['pending'], 0)
        self.assertEqual(department_message_counts(self.signer)['production']['pending'], 0)
        self.assertNotContains(self.client.get(department_list), request.title)
        self.assertContains(self.client.get(department_list, {'tab': 'handled'}), request.title)
        self.assertEqual(department_message_counts(self.signer)['production'], {
            'total': 2, 'unhandled': 0, 'sign': 0, 'pending': 0,
        })
        self.assertEqual(personal_message_counts(self.signer)['total'], 2)
