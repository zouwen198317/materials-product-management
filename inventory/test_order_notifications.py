from django.test import TestCase
from django.urls import reverse
from accounts.departments import DEPARTMENT_LABELS
from accounts.internal_messages import publish
from accounts.models import InternalMessage, InternalMessageKind, Role, User
from .models import Category, Customer, CustomerOrder, CustomerOrderStatus as Status, Item, ItemKind


class CustomerOrderNoticeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sales = User.objects.create_user(username='order-notice-sales', role=Role.SALES, department='业务部')
        cls.production = User.objects.create_user(username='order-notice-production', role=Role.ENGINEER, department='生产部')
        cls.admin = User.objects.create_user(username='order-notice-admin', role=Role.ADMIN)
        cls.customer = Customer.objects.create(code='NOTICE-CUST', name='通知测试客户')
        cls.product = Item.objects.create(code='NOTICE-PRODUCT', name='通知测试产品', kind=ItemKind.FINISHED,
                                         category=Category.objects.create(name='通知测试分类'))

    def setUp(self):
        self.client.force_login(self.sales)

    def order_form(self, status, **fields):
        return {'customer': self.customer.pk, 'status': status, 'order_date': '2026-12-02',
                'note': '仅单据内部备注', 'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0',
                'lines-0-product': self.product.pk, 'lines-0-quantity': '2', 'lines-0-unit_price': '987.65'} | fields

    def create_order(self, status, route='customer_order_create'):
        response = self.client.post(reverse(route), self.order_form(status))
        order = CustomerOrder.objects.get()
        self.assertRedirects(response, reverse('customer_order_detail', args=[order.pk]), fetch_redirect_response=False)
        return order

    def change_stage(self, order, status):
        self.assertEqual(self.client.post(reverse('customer_order_detail', args=[order.pk]), {'status': status}).status_code, 302)

    def assert_broadcast(self, order, status):
        message = InternalMessage.objects.get(event_key=f'order-created:{order.pk}')
        self.assertEqual((message.kind, message.source_kind, message.source_id, message.sender_id),
                         (InternalMessageKind.NOTICE, 'order', order.pk, self.sales.pk))
        self.assertIn(order.order_no, message.title)
        self.assertIn(status.label, message.body)
        self.assertNotIn('987.65', message.body)
        self.assertNotIn('仅单据内部备注', message.body)
        self.assertCountEqual(message.deliveries.values_list('department', 'recipient_id'),
                              [(code, None) for code in DEPARTMENT_LABELS])
        return message

    def test_sample_order_broadcast_and_formal_followup_are_idempotent(self):
        order = self.create_order(Status.TO_SAMPLE)
        notice = self.assert_broadcast(order, Status.TO_SAMPLE)
        self.change_stage(order, Status.SAMPLING)
        self.assertEqual(InternalMessage.objects.count(), 1)
        self.change_stage(order, Status.FORMAL)
        self.change_stage(order, Status.FORMAL)
        formal = InternalMessage.objects.exclude(pk=notice.pk).get()
        self.assertCountEqual(formal.deliveries.values_list('department', flat=True), DEPARTMENT_LABELS)

    def test_direct_formal_order_broadcasts_once_even_after_resaving_lines(self):
        order = self.create_order(Status.FORMAL)
        self.assert_broadcast(order, Status.FORMAL)
        response = self.client.post(reverse('customer_order_detail', args=[order.pk]), self.order_form(
            Status.FORMAL, action='save_lines', **{'lines-INITIAL_FORMS': '1', 'lines-0-id': order.lines.get().pk}))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(InternalMessage.objects.count(), 1)

    def test_quoted_order_broadcasts_only_on_conversion(self):
        quote = self.create_order(Status.QUOTATION, 'quotation_create')
        self.assertFalse(InternalMessage.objects.exists())
        self.change_stage(quote, Status.CANCELLED)
        self.assertFalse(InternalMessage.objects.exists())
        self.change_stage(quote, Status.QUOTATION)
        self.change_stage(quote, Status.FORMAL)
        self.assert_broadcast(quote, Status.FORMAL)
        self.change_stage(quote, Status.QUOTATION)
        self.change_stage(quote, Status.FORMAL)
        self.assertEqual(InternalMessage.objects.count(), 1)

    def test_invalid_order_does_not_publish(self):
        response = self.client.post(reverse('customer_order_create'), self.order_form(
            Status.TO_SAMPLE, **{'lines-0-quantity': 'bad'}))
        self.assertEqual(response.status_code, 200)
        self.assertIn('quantity', response.context['formset'].forms[0].errors)
        self.assertFalse(CustomerOrder.objects.exists())
        self.assertFalse(InternalMessage.objects.exists())

    def test_production_can_only_read_and_handle_its_copy_and_personal_messages(self):
        order = self.create_order(Status.TO_SAMPLE)
        notice = self.assert_broadcast(order, Status.TO_SAMPLE)
        personal = publish(key='order-notice-personal', title='单独发送给生产人员', users=[self.production.pk])
        self.client.force_login(self.production)
        board = reverse('department_messages', args=['production'])
        response = self.client.get(board)
        self.assertContains(response, order.order_no)
        self.assertEqual([item['code'] for item in response.context['internal_boards']], ['production'])
        self.assertEqual(self.client.get(reverse('internal_detail', args=[notice.pk])).status_code, 404)
        self.assertContains(self.client.get(reverse('internal_detail', args=[personal.pk])), personal.title)
        for code in DEPARTMENT_LABELS.keys() - {'production'}:
            with self.subTest(department=code):
                detail = reverse('department_message_detail', args=[code, notice.pk])
                self.assertEqual(self.client.get(reverse('department_messages', args=[code])).status_code, 403)
                self.assertEqual(self.client.get(detail).status_code, 403)
                self.assertEqual(self.client.post(detail, {'action': 'handle'}).status_code, 403)
        detail = reverse('department_message_detail', args=['production', notice.pk])
        self.assertContains(self.client.get(detail), Status.TO_SAMPLE.label)
        self.assertEqual(self.client.post(detail, {'action': 'handle'}).status_code, 302)
        self.assertEqual(list(notice.deliveries.filter(handled=True).values_list('department', flat=True)), ['production'])
        self.client.force_login(self.admin)
        for code in DEPARTMENT_LABELS:
            self.assertContains(self.client.get(reverse('department_messages', args=[code]), {'tab': 'all'}), order.order_no)
