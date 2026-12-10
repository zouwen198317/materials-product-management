from django.test import TestCase
from django.urls import reverse

from .internal_messages import publish
from .models import InternalAlertPopup, InternalDecision as Decision, InternalMessageKind as Kind, User


class InternalAlertTests(TestCase):
    def test_visibility_popup_once_and_independent_status(self):
        sender = User.objects.create_user('alerts-sender', role='sales', department='业务部')
        user = User.objects.create_user('alerts-production', role='engineer', department='生产部')
        peer = User.objects.create_user('alerts-colleague', role='engineer', department='生产部')
        outsider = User.objects.create_user('alerts-purchaser', role='purchaser', department='采购部')
        sign = publish(key='alert-sign', title='待签核测试', sender=sender, signer=user, kind=Kind.REQUEST, decision=Decision.PENDING)
        notice = publish(key='alert-notice', title='生产部通知', sender=sender, departments=['production'])
        important = publish(key='alert-important', title='生产部重要通知', sender=sender, departments=['production'], important=True)
        hidden = publish(key='alert-register', title='注册待审', sender=sender, users=[user.pk], kind=Kind.WORKFLOW, source=('registration', 1))
        feed = reverse('internal_alert_feed')
        self.client.force_login(user)
        data = self.client.get(feed).json()
        self.assertEqual([n['id'] for n in data['notices']], [important.pk, notice.pk, sign.pk])
        self.assertEqual(data['popup'], sign.pk)
        self.assertEqual(data['pending_counts'], {'personal': 1, 'departments': {'production': 2}})
        self.assertEqual(data['message_counts'], {
            'personal': {'total': 1, 'unread': 1, 'unhandled': 0, 'sign': 1, 'pending': 1},
            'departments': {'production': {'total': 2, 'unhandled': 2, 'sign': 0, 'pending': 2}},
        })
        self.assertEqual(self.client.post(reverse('internal_alert_claim', args=[hidden.pk])).json(), {'message': None})
        url = reverse('internal_alert_claim', args=[sign.pk])
        self.assertEqual(self.client.post(url).json()['message']['id'], sign.pk)
        self.assertEqual(self.client.post(url).json(), {'message': None})
        sign.refresh_from_db()
        self.assertEqual(sign.decision, Decision.PENDING)
        self.assertIsNone(sign.deliveries.get(recipient=user).read_at)
        self.assertEqual(self.client.get(feed).json()['popup'], important.pk)
        department_popup = reverse('internal_alert_claim', args=[important.pk])
        for actor in (user, peer):
            self.client.force_login(actor)
            self.assertEqual(self.client.post(department_popup).json()['message']['id'], important.pk)
            self.assertFalse(important.deliveries.get().handled)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(feed).json(), {
            'notices': [], 'popup': None, 'pending_counts': {'personal': 0, 'departments': {}},
            'message_counts': {'personal': {'total': 0, 'unread': 0, 'unhandled': 0, 'sign': 0, 'pending': 0},
                               'departments': {}},
        })
        self.assertEqual(self.client.post(department_popup).json(), {'message': None})
        self.assertEqual(InternalAlertPopup.objects.count(), 3)
