from io import StringIO
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from .internal_messages import department_message_counts, publish
from .models import InternalDecision as Decision, InternalMessage as Message, InternalMessageKind as Kind, Role, User


class ApprovalDepartmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sender = User.objects.create_user('approval-sender', role=Role.SALES, department='业务部')
        cls.signer = User.objects.create_user('approval-signer', role=Role.ADMIN, department='生产部')
        cls.peer = User.objects.create_user('approval-peer', role=Role.ENGINEER, department='生产部')

    def test_manual_approval_reaches_signer_and_department_and_clears_todo(self):
        self.client.force_login(self.sender)
        result = self.client.post(reverse('internal_sign_compose'), {
            'key': uuid4(), 'title': '签核部门联动', 'signer': self.signer.pk,
        })
        self.assertEqual(result.status_code, 302)
        message = Message.objects.get()
        self.assertCountEqual(message.deliveries.values_list('recipient_id', 'department'), [
            (self.signer.pk, ''), (None, 'production'),
        ])

        self.client.force_login(self.peer)
        department = reverse('department_messages', args=['production'])
        self.assertContains(self.client.get(department, {'tab': 'sign'}), message.title)
        self.assertEqual(department_message_counts(self.peer)['production']['sign'], 1)
        detail = reverse('department_message_detail', args=['production', message.pk])
        self.assertNotContains(self.client.get(detail), '批准签核')
        self.assertEqual(self.client.post(detail, {'action': 'handle'}).status_code, 403)
        sign = reverse('internal_decide', args=[message.pk])
        self.assertEqual(self.client.post(sign, {'action': 'approved', 'opinion': '同意'}).status_code, 403)

        self.client.force_login(self.signer)
        self.assertContains(self.client.get(reverse('internal_inbox'), {'tab': 'sign'}), message.title)
        self.assertEqual(self.client.post(sign, {'action': 'approved', 'opinion': '同意'}).status_code, 302)
        self.assertEqual(department_message_counts(self.peer)['production']['sign'], 0)
        self.assertTrue(message.responses.get().deliveries.filter(department='production').exists())

    def test_native_workflow_preserves_other_destinations_and_deduplicates(self):
        message = publish(key='native-approval-routing', title='采购单待签核', source=('purchase', 1),
                          kind=Kind.WORKFLOW, decision=Decision.PENDING, signer=self.signer,
                          departments=('general_office', 'production'), users=(self.signer.pk,))
        self.assertCountEqual(message.deliveries.values_list('recipient_id', 'department'), [
            (self.signer.pk, ''), (None, 'general_office'), (None, 'production'),
        ])

    def test_private_finance_approval_is_hidden_from_department_peers_without_permission(self):
        message = publish(key='private-approval-routing', title='财务凭证待签核', source=('finance', 1),
                          kind=Kind.REQUEST, decision=Decision.PENDING, signer=self.signer)
        self.assertTrue(message.deliveries.filter(department='production').exists())
        self.assertNotIn('production', department_message_counts(self.peer))
        self.client.force_login(self.peer)
        path = reverse('department_message_detail', args=['production', message.pk])
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_sync_adds_only_missing_pending_routes_and_is_idempotent(self):
        legacy = Message.objects.create(event_key='legacy-pending', title='历史待签核', sender_name='系统',
                                        kind=Kind.WORKFLOW, decision=Decision.PENDING, signer=self.signer)
        completed = Message.objects.create(event_key='legacy-approved', title='历史已批准', sender_name='系统',
                                           kind=Kind.REQUEST, decision=Decision.APPROVED, signer=self.signer)
        unassigned = User.objects.create_user('approval-no-department', role=Role.ADMIN)
        unassigned_task = Message.objects.create(event_key='legacy-no-department', title='未指定部门',
                                                 sender_name='系统', kind=Kind.REQUEST, decision=Decision.PENDING,
                                                 signer=unassigned)
        for expected in (1, 0):
            out = StringIO()
            call_command('sync_approval_departments', stdout=out)
            self.assertIn(f'已补发 {expected} 条', out.getvalue())
        self.assertEqual(legacy.deliveries.get().department, 'production')
        self.assertFalse(completed.deliveries.exists())
        self.assertFalse(unassigned_task.deliveries.exists())
