from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import InternalMessage
from projects.models import Project
from . import models as m
from .views import _today


class OutboundApprovalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user
        cls.author = user(username='issue-author', role='engineer', department='生产部')
        cls.signer = user(username='issue-signer', role='engineer', department='工程部')
        cls.admin = user(username='issue-admin', role='admin')
        cls.sales = user(username='delivery-author', role='sales')
        cls.buyer = user(username='purchase-only', role='purchaser')
        cls.customer = m.Customer.objects.create(code='APP-C', name='签核客户')
        category = m.Category.objects.create(name='签核测试原料')
        cls.item = m.Item.objects.create(code='APP-I', name='签核物料', category=category, purchase_price=Decimal('31.20'))
        m.StockLedger._post(cls.item, Decimal('5'), m.LedgerType.ADJUST, operator=cls.admin)

    def payload(self, signer, prefix='lines', **fields):
        return {'approver': signer.pk, 'approval_key': str(uuid4()), 'outbound_date': _today().isoformat(), 'usage_note': '签核测试用料',
                f'{prefix}-TOTAL_FORMS': 1, f'{prefix}-INITIAL_FORMS': 0,
                f'{prefix}-0-item': self.item.pk, f'{prefix}-0-quantity': '2', **fields}

    def submit(self, url, payload):
        result = self.client.post(url, payload)
        self.assertEqual(result.status_code, 302, [(key, result.context[key].errors) for key in ('form', 'formset', 'approval_form')
                                                if result.context and result.context.get(key)])
        return result.url

    def test_issue_signed_once_and_unauthorized_cannot_post(self):
        self.client.force_login(self.author)
        url = reverse('issue_create')
        self.assertContains(self.client.get(url), '待签核人')
        data = self.payload(self.signer)
        approval = self.submit(url, data)
        self.assertEqual(self.submit(url, data), approval)
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertEqual(self.item.ledger.count(), 1)
        self.assertEqual(self.client.post(approval, {'action': 'approved'}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(approval, {'action': 'approved'}).status_code, 403)
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(approval).status_code, 404)
        self.client.force_login(self.signer)
        inbox = self.client.get(reverse('internal_inbox'), {'tab': 'sign'})
        self.assertContains(inbox, approval)
        self.assertContains(inbox, '办理签核')
        self.assertNotContains(self.client.get(approval), '<th>单价</th>')
        for _ in range(2):
            self.assertEqual(self.client.post(approval, {'action': 'approved', 'opinion': '核对无误'}).status_code, 302)
        self.assertEqual(m.OutboundOrder.objects.count(), 1)
        self.assertEqual(self.item.ledger.first().balance_after, 3)
        request = m.OutboundApproval.objects.get()
        self.assertEqual(request.opinion, '核对无误')
        notice = InternalMessage.objects.get(event_key=f'outbound-submit:{request.pk}')
        self.assertEqual(notice.decision, 'approved')
        self.assertTrue(notice.deliveries.get(department='production').handled)
        self.assertTrue(notice.responses.get().deliveries.filter(recipient=self.author).exists())

    def test_delivery_insufficient_stock_rolls_back_and_can_return(self):
        self.client.force_login(self.sales)
        url = self.submit(reverse('delivery_create'), self.payload(self.admin, customer=self.customer.pk,
            discount='0', **{'lines-0-unit_price': '159.30'}))
        m.StockLedger._post(self.item, Decimal('-4'), m.LedgerType.ADJUST, operator=self.admin)
        self.client.force_login(self.admin)
        self.assertContains(self.client.post(url, {'action': 'approved'}), '库存不足')
        self.assertEqual(m.OutboundApproval.objects.get().status, 'pending')
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertEqual(self.client.post(url, {'action': 'returned', 'opinion': '库存不够'}).status_code, 302)
        self.assertEqual(m.OutboundApproval.objects.get().status, 'returned')
        self.assertEqual(self.item.ledger.first().balance_after, 1)

    def test_delivery_posts_with_original_price_and_notifies_finance(self):
        self.client.force_login(self.sales)
        url = self.submit(reverse('delivery_create'), self.payload(self.admin, customer=self.customer.pk,
            discount='2', **{'lines-0-unit_price': '159.30'}))
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {'action': 'approved'}).status_code, 302)
        order = m.OutboundOrder.objects.get()
        self.assertTrue(order.delivery_no.startswith('SH'))
        self.assertEqual(order.total_amount, Decimal('316.60'))
        self.assertEqual(self.item.ledger.first().balance_after, 3)
        self.assertTrue(InternalMessage.objects.filter(source_kind='delivery', source_id=order.pk,
                                                        deliveries__department='finance').exists())

    def test_returned_delivery_retries_with_snapshot_and_only_one_successor(self):
        self.client.force_login(self.sales)
        data = self.payload(self.admin, customer=self.customer.pk, discount='2',
                            delivery_address='原送货地址', **{'lines-0-unit_price': '159.30', 'lines-0-remark': '原备注'})
        url = self.submit(reverse('delivery_create'), data)
        approvals = m.OutboundApproval.objects.filter(requester=self.sales)
        original = approvals.get()
        retry = reverse('outbound_approval_retry', args=[original.pk])
        self.assertEqual(self.client.get(retry).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {'action': 'returned', 'opinion': '重新核对'}).status_code, 302)
        self.assertEqual(self.client.get(retry).status_code, 403)
        self.client.force_login(self.sales)
        notice = InternalMessage.objects.get(event_key=f'outbound-result:{original.pk}')
        self.assertContains(self.client.get(reverse('internal_detail', args=[notice.pk])), retry)
        page = self.client.get(retry)
        self.assertEqual(page.context['form'].initial['delivery_address'], '原送货地址')
        self.assertEqual(page.context['formset'].forms[0].initial['unit_price'], '159.30')
        self.assertEqual(page.context['formset'].forms[0].initial['remark'], '原备注')
        self.assertContains(self.client.post(retry, data | {'approver': ''}), '这个字段是必填项')
        successor = self.submit(retry, data | {'approval_key': str(uuid4())})
        self.assertEqual(self.submit(retry, data | {'approval_key': str(uuid4())}), successor)
        self.assertEqual(approvals.count(), 2)
        deliveries = m.OutboundOrder.objects.filter(customer=self.customer)
        self.assertFalse(deliveries.exists())
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(successor, {'action': 'approved'}).status_code, 302)
        self.assertEqual(deliveries.get().total_amount, Decimal('316.60'))
        self.assertEqual(self.item.ledger.first().balance_after, 3)

    def test_project_issue_can_be_withdrawn_before_posting(self):
        project = Project.objects.create(name='非标领料测试', code='APP-P')
        self.client.force_login(self.author)
        url = self.submit(reverse('project_issue', args=[project.pk]), self.payload(self.signer, 'issue_lines'))
        self.assertContains(self.client.get(url), project.name)
        self.assertEqual(self.client.post(url, {'action': 'cancelled', 'opinion': '计划取消'}).status_code, 302)
        self.assertEqual(m.OutboundApproval.objects.get().status, 'cancelled')
        self.assertFalse(project.outbound_orders.exists())
        self.assertEqual(self.item.ledger.first().balance_after, 5)

    def test_sample_approval_keeps_its_purpose_after_order_becomes_formal(self):
        customer_order = m.CustomerOrder.objects.create(order_no='CO-APP-SAMPLE', customer=self.customer,
            operator=self.sales, status=m.CustomerOrderStatus.SAMPLE_READY)
        m.CustomerOrderLine.objects.create(order=customer_order, product=self.item, quantity=2, unit_price=0)
        self.client.force_login(self.sales)
        url = self.submit(reverse('delivery_create'), self.payload(self.admin, customer=self.customer.pk,
            sales_order_no=customer_order.order_no, discount='0', **{'lines-0-unit_price': '0'}))
        customer_order.status = m.CustomerOrderStatus.FORMAL
        customer_order.save(update_fields=['status'])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {'action': 'approved'}).status_code, 302)
        self.assertTrue(m.OutboundOrder.objects.get().is_sample)
        customer_order.refresh_from_db()
        self.assertEqual(customer_order.status, m.CustomerOrderStatus.FORMAL)
