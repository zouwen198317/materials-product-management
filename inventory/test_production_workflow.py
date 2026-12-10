from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import InternalMessage

from . import models as m
from .internal_notices import customer_order_saved
from .production_workflow import business_date


class ProductionWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user
        cls.sales = user(username='pw-sales', role='sales', department='业务部')
        cls.production = user(username='pw-production', role='engineer', department='生产部')
        cls.engineer = user(username='pw-engineer', role='engineer', department='工程部')
        cls.finance = user(username='pw-finance', role='finance', department='财务部')
        cls.purchaser = user(username='pw-purchaser', role='purchaser', department='采购部')
        cls.admin = user(username='pw-admin', role='admin')
        raw = m.Category.objects.create(name='生产测试原料', kind=m.ItemKind.PURCHASED)
        finished = m.Category.objects.create(name='生产测试成品', kind=m.ItemKind.FINISHED)
        cls.raw = m.Item.objects.create(code='RAW-PW', name='用料甲', category=raw, purchase_price=Decimal('11.23'))
        cls.product = m.Item.objects.create(code='PROD-PW', name='成品甲', model_no='PW-001',
                                           category=finished, kind=m.ItemKind.FINISHED)
        cls.bom = m.BomLine.objects.create(product=cls.product, component=cls.raw, quantity=2)
        cls.customer = m.Customer.objects.create(code='CUS-PW', name='客户甲')
        cls.order = m.CustomerOrder.objects.create(order_no='CO-PW', customer=cls.customer, operator=cls.sales,
                                                   status=m.CustomerOrderStatus.FORMAL)
        m.CustomerOrderLine.objects.create(order=cls.order, product=cls.product, quantity=3, unit_price=99)

    def route(self, name, pk=None):
        return reverse(name, args=[pk] if pk is not None else [])

    def stock(self, item, qty):
        m.StockLedger._post(item, Decimal(qty), m.LedgerType.ADJUST, operator=self.admin)

    def balance(self, item):
        row = item.ledger.first()
        return row.balance_after if row else 0

    def payload(self):
        today = business_date().isoformat()
        return {'due_date': today, 'delivery_date': today, 'sales_owner': '业务甲', 'production_owner': '生产甲',
                'outsourced': 'on', 'contractor': '外协测试厂', 'note': '测试要求'}

    def send(self):
        self.client.force_login(self.sales)
        response = self.client.post(self.route('customer_order_send_production', self.order.pk), self.payload())
        self.assertRedirects(response, self.route('customer_order_detail', self.order.pk))
        return self.order.production_schedules.get()

    def complete(self, schedule):
        self.client.force_login(self.production)
        for action in ('start', 'complete'):
            self.assertEqual(self.client.post(self.route('production_schedule_detail', schedule.pk), {'action': action}).status_code, 302)
        schedule.refresh_from_db()
        self.assertEqual(schedule.status, m.ScheduleStatus.COMPLETED)

    def receive(self, schedule, issue_no='', *, success=True):
        self.client.force_login(self.production)
        response = self.client.post(self.route('production_schedule_receive', schedule.pk), {
            'production_date': business_date().isoformat(), 'issue_no': issue_no,
            'issue_mode': 'existing' if issue_no else 'auto', 'confirm': 'on',
        })
        self.assertEqual(response.status_code, 302 if success else 200)
        if success:
            return m.FinishedBatch.objects.get(schedule=schedule)
        return response

    def delivery(self, qty, *, order=None, customer=None, pk=None, extra_qty=None):
        customer = customer or self.customer
        payload = {'customer': customer.pk, 'sales_order_no': order.order_no if order else '',
                   'outbound_date': business_date().isoformat(), 'discount': '0',
                   'lines-TOTAL_FORMS': '2' if extra_qty is not None else '1',
                   'lines-INITIAL_FORMS': '0' if pk is None else '1',
                   'lines-0-item': self.product.pk, 'lines-0-quantity': qty, 'lines-0-unit_price': '99'}
        if extra_qty is not None:
            payload.update({'lines-1-item': self.product.pk, 'lines-1-quantity': extra_qty, 'lines-1-unit_price': '99'})
        if pk:
            payload['lines-0-id'] = m.OutboundOrder.objects.get(pk=pk).lines.first().pk
        self.client.force_login(self.sales)
        return self.client.post(self.route('delivery_edit' if pk else 'delivery_create', pk), payload)

    def test_schedule_notice_converts_to_one_linked_issue_then_receipt_does_not_deduct_twice(self):
        self.stock(self.raw, 10)
        schedule = self.send()
        self.complete(schedule)
        notice = InternalMessage.objects.get(event_key=f'schedule-created:{schedule.pk}')
        message_url = reverse('department_message_detail', args=['production', notice.pk])
        issue_url = self.route('production_schedule_issue', schedule.pk)
        self.assertContains(self.client.get(message_url), issue_url)
        page = self.client.get(issue_url)
        self.assertContains(page, self.order.order_no)
        self.assertNotContains(page, '11.23')
        self.assertEqual(page.context['materials'][0]['quantity'], 6)
        payload = {'outbound_date': business_date().isoformat(), 'operator_name': '生产甲',
                   'approver': self.engineer.pk, 'approval_key': page.context['form'].initial['approval_key']}
        response = self.client.post(issue_url, payload)
        self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        self.assertEqual(self.client.post(issue_url, payload).url, response.url)
        self.assertEqual(m.OutboundApproval.objects.count(), 1)
        self.client.post(self.route('production_schedule_detail', schedule.pk), {'action': 'cancel'})
        schedule.refresh_from_db()
        self.assertEqual(schedule.status, m.ScheduleStatus.COMPLETED)
        self.assertFalse(m.OutboundOrder.objects.exists())
        self.assertContains(self.receive(schedule, success=False), '请先处理签核')
        self.client.force_login(self.purchaser)
        self.assertEqual(self.client.get(issue_url).status_code, 403)
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.post(response.url, {'action': 'approved'}).status_code, 302)
        self.assertEqual(self.client.post(response.url, {'action': 'approved'}).status_code, 302)
        schedule.refresh_from_db()
        issue = schedule.material_issue
        self.assertEqual((issue.customer, issue.lines.get().quantity), (self.customer, 6))
        self.assertEqual(self.balance(self.raw), 4)
        result = InternalMessage.objects.get(event_key__startswith='outbound-result:')
        self.client.force_login(self.production)
        self.assertContains(self.client.get(self.route('internal_detail', result.pk)), self.route('issue_detail', issue.pk))
        self.assertRedirects(self.client.get(issue_url), self.route('issue_detail', issue.pk))
        receive = self.route('production_schedule_receive', schedule.pk)
        self.assertNotContains(self.client.get(receive), '原料扣账方式')
        self.assertEqual(self.client.post(receive, {'production_date': business_date().isoformat(),
                                                   'confirm': 'on'}).status_code, 302)
        self.assertEqual(self.balance(self.raw), 4)
        self.assertEqual(m.OutboundOrder.objects.count(), 1)
        self.assertEqual(self.balance(self.product), 3)
        batch_notice = InternalMessage.objects.get(event_key__startswith='finished-received:')
        self.client.force_login(self.sales)
        page = self.client.get(self.route('internal_detail', batch_notice.pk))
        href, = [url for url, label in page.context['document_actions'] if '创建送货单' in label]
        form = self.client.get(href)
        self.assertEqual(form.context['form'].initial['customer'], self.customer.pk)
        self.assertEqual(form.context['formset'].forms[0].initial['quantity'], 3)

    def test_order_through_delivery_and_void(self):
        self.stock(self.raw, 10)
        schedule = self.send()
        self.assertEqual(schedule.materials.get().quantity, 6)
        self.bom.quantity = 4
        self.bom.save(update_fields=['quantity'])
        self.complete(schedule)
        self.assertEqual(self.balance(self.product), 0)
        batch = self.receive(schedule)
        self.assertEqual((batch.model_no, batch.customer, batch.sales_owner), ('PW-001', self.customer, '业务甲'))
        self.assertEqual(self.balance(self.raw), 4)
        self.assertEqual(self.balance(self.product), 3)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.TO_DELIVER)
        self.assertEqual(self.client.post(self.route('production_schedule_receive', schedule.pk), {}).status_code, 302)
        self.assertEqual(m.FinishedBatch.objects.count(), 1)

        response = self.delivery('1', order=self.order)
        self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        delivery = m.OutboundOrder.objects.get(outbound_type=m.OutboundKind.SALE)
        batch.refresh_from_db()
        self.assertEqual(batch.remaining, 2)
        self.assertContains(self.delivery('2', order=self.order, pk=delivery.pk), '请先作废后重开')
        self.assertEqual(self.delivery('1', order=self.order, extra_qty='1').status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.DELIVERED)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.route('delivery_delete', delivery.pk)).status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.remaining, 1)
        self.assertEqual(self.balance(self.product), 1)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.TO_DELIVER)
        self.assertFalse(m.OutboundOrder.objects.filter(pk=delivery.pk).exists())

    def test_other_customer_and_legacy_cannot_take_reserved_stock(self):
        other = m.Customer.objects.create(code='CUS-PW2', name='客户乙')
        other_order = m.CustomerOrder.objects.create(order_no='CO-PW2', customer=other, operator=self.sales,
                                                         status=m.CustomerOrderStatus.FORMAL)
        m.CustomerOrderLine.objects.create(order=other_order, product=self.product, quantity=3, unit_price=22)
        self.stock(self.raw, 20)
        schedule = self.send()
        self.complete(schedule)
        self.receive(schedule)
        self.client.force_login(self.sales)
        self.client.post(self.route('customer_order_send_production', other_order.pk), self.payload())
        self.assertContains(self.delivery('1', order=other_order, customer=other), '成品批次不足')
        self.assertContains(self.delivery('1', customer=other), '已保留给客户订单')
        self.stock(self.product, 1)
        legacy = self.client.get(self.route('finished_batch_list'), {'status': 'legacy'})
        self.assertEqual(legacy.context['page'][0].unbatched, 1)
        self.assertEqual(self.delivery('1', customer=other).status_code, 302)
        self.assertEqual(self.balance(self.product), 3)

    def test_existing_issue_no_double_deduction_and_locked(self):
        self.stock(self.raw, 8)
        schedule = self.send()
        self.complete(schedule)
        issue = m.OutboundOrder.objects.create(order_no='CK-PW', operator=self.production, customer=self.customer)
        detail = m.OutboundLine.objects.create(order=issue, item=self.raw, quantity=6, unit_price=Decimal('21.45'))
        m.StockLedger.apply_outbound(issue, [detail], operator=self.production)
        batch = self.receive(schedule, issue.order_no)
        self.assertEqual(self.balance(self.raw), 2)
        self.assertEqual(batch.schedule.materials.get().estimated_price, Decimal('21.45'))
        self.client.force_login(self.admin)
        self.client.post(self.route('issue_delete', issue.pk))
        self.client.post(self.route('assembly_delete', batch.assembly_id))
        self.assertTrue(m.OutboundOrder.objects.filter(pk=issue.pk).exists())
        self.assertTrue(m.AssemblyOrder.objects.filter(pk=batch.assembly_id).exists())
        self.assertEqual(self.balance(self.product), 3)
        self.assertEqual(self.client.post(self.route('finished_batch_detail', batch.pk),
                    {'confirm': 'on', 'reason': '批次录错'}).status_code, 302)
        self.assertEqual(self.balance(self.raw), 2)
        self.assertEqual(self.balance(self.product), 0)
        batch.refresh_from_db()
        self.assertIsNotNone(batch.voided_at)

    def test_permissions_duplicate_guard_and_insufficient_stock(self):
        self.client.force_login(self.production)
        self.assertContains(self.client.get(self.route('production_schedule_list')), '新建排单')
        self.assertEqual(self.client.get(self.route('production_schedule_create'), {'order': self.order.pk}).status_code, 200)
        manual = self.client.post(self.route('production_schedule_create'),
                                  self.payload() | {'order': self.order.pk, 'product': self.product.pk})
        schedule = m.ProductionSchedule.objects.get()
        self.assertRedirects(manual, self.route('production_schedule_detail', schedule.pk))
        self.client.force_login(self.sales)
        self.assertContains(self.client.post(self.route('customer_order_send_production', self.order.pk), self.payload()), '没有可排产')
        self.assertEqual(m.ProductionSchedule.objects.count(), 1)
        self.assertEqual(self.client.post(self.route('production_schedule_detail', schedule.pk), {'action': 'start'}).status_code, 403)
        self.complete(schedule)
        self.assertContains(self.receive(schedule, success=False), '库存不足')
        self.assertFalse(m.AssemblyOrder.objects.exists())
        self.assertFalse(m.FinishedBatch.objects.exists())
        self.assertFalse(InternalMessage.objects.filter(event_key__startswith='finished-received:').exists())
        self.stock(self.raw, 6)
        batch = self.receive(schedule)
        notice = InternalMessage.objects.get(event_key=f'finished-received:{batch.pk}')
        self.assertEqual(set(notice.deliveries.values_list('recipient_id', 'department')),
                         {(self.sales.pk, ''), (None, 'business')})
        self.assertNotIn('11.23', notice.body)
        self.client.post(self.route('production_schedule_receive', schedule.pk), {})
        self.assertEqual(InternalMessage.objects.filter(event_key=f'finished-received:{batch.pk}').count(), 1)
        self.client.force_login(self.sales)
        self.assertContains(self.client.get(reverse('department_messages', args=['business'])), batch.batch_no)
        url = self.route('finished_batch_detail', batch.pk)
        for actor in (self.production, self.engineer, self.purchaser):
            self.client.force_login(actor)
            self.assertNotContains(self.client.get(url), '11.23')
            self.assertNotContains(self.client.get(url), '材料单价')
        for actor in (self.sales, self.finance, self.admin):
            self.client.force_login(actor)
            response = self.client.get(url)
            self.assertContains(response, '材料单价')
            self.assertContains(response, '11.23')
            self.assertNotContains(response, '99.00')

    def test_department_notice_offers_stock_or_reproduction_by_permission(self):
        self.stock(self.product, 4)
        customer_order_saved(self.order, self.sales)
        notice = InternalMessage.objects.get(event_key=f'order-created:{self.order.pk}')
        board = self.route('department_messages', 'production')
        task = reverse('department_message_detail', args=['production', notice.pk])
        schedule_form = self.route('production_schedule_create')
        self.client.force_login(self.production)
        page = self.client.get(board)
        self.assertContains(page, '查看可发库存')
        self.assertContains(page, f'{schedule_form}?order={self.order.pk}')
        page = self.client.get(task)
        self.assertContains(page, '成品足额，可出货')
        self.assertContains(page, '仍安排生产')
        self.assertNotContains(page, '按可交数量转送货')
        self.assertContains(self.client.get(schedule_form, {'order': self.order.pk, 'product': self.product.pk}),
                            '成品足额，可出货')
        self.assertFalse(self.order.production_schedules.exists())
        response = self.client.post(schedule_form, self.payload() | {'order': self.order.pk, 'product': self.product.pk})
        schedule = self.order.production_schedules.get()
        self.assertRedirects(response, self.route('production_schedule_detail', schedule.pk))
        self.assertEqual(schedule.quantity, 3)
        self.assertEqual(self.balance(self.product), 4)
        self.assertContains(self.client.get(task), '查看排单')
        self.assertNotContains(self.client.get(task), '成品足额，可出货')
        self.client.force_login(self.purchaser)
        self.assertEqual(self.client.get(task).status_code, 403)
        own_task = reverse('department_message_detail', args=['procurement', notice.pk])
        self.assertContains(self.client.get(own_task), '查看排单')
        self.assertEqual(self.client.get(schedule_form, {'order': self.order.pk}).status_code, 403)

    def test_mixed_order_can_ship_public_stock_and_schedule_remaining(self):
        self.stock(self.product, 2)
        second = m.Item.objects.create(code='PROD-PW-2', name='成品乙', category=self.product.category,
                                       kind=m.ItemKind.FINISHED)
        m.CustomerOrderLine.objects.create(order=self.order, product=second, quantity=1, unit_price=32)
        customer_order_saved(self.order, self.sales)
        notice = InternalMessage.objects.get(event_key=f'order-created:{self.order.pk}')
        self.client.force_login(self.sales)
        task = reverse('department_message_detail', args=['business', notice.pk])
        page = self.client.get(task)
        self.assertContains(page, '可部分出货')
        self.assertContains(page, '暂无可发库存')
        self.assertContains(page, f'batch_product={self.product.pk}')
        delivery = self.client.get(self.route('delivery_create'), {'customer_order': self.order.pk})
        rows = [form.initial for form in delivery.context['formset'].forms if form.initial.get('item')]
        self.assertEqual([(row['item'], row['quantity']) for row in rows], [(self.product.pk, Decimal('2'))])
        self.assertEqual(self.delivery('2', order=self.order).status_code, 302)
        self.assertContains(self.delivery('1', order=self.order), '库存不足')
        self.assertEqual(self.balance(self.product), 0)
        response = self.client.post(self.route('customer_order_send_production', self.order.pk),
                                    self.payload() | {'product': self.product.pk})
        self.assertEqual(response.status_code, 302)
        schedule = self.order.production_schedules.get()
        self.assertEqual((schedule.product_id, schedule.quantity), (self.product.pk, Decimal('1')))

    def test_other_orders_reserved_batches_are_excluded_from_preview(self):
        self.stock(self.raw, 6)
        schedule = self.send()
        self.complete(schedule)
        self.receive(schedule)
        other = m.CustomerOrder.objects.create(order_no='CO-OTHER-PW', customer=self.customer,
            operator=self.sales, status=m.CustomerOrderStatus.FORMAL)
        m.CustomerOrderLine.objects.create(order=other, product=self.product, quantity=3, unit_price=99)
        self.client.force_login(self.sales)
        self.assertContains(self.client.get(self.route('customer_order_detail', self.order.pk)), '成品足额，可出货')
        page = self.client.get(self.route('customer_order_detail', other.pk))
        self.assertContains(page, '暂无可发库存')
        self.assertNotContains(page, '按可交数量转送货')
        self.assertContains(self.delivery('1', order=other), '已保留给客户订单')

    def test_public_stock_shipment_closes_and_void_reopens_formal_order(self):
        self.stock(self.product, 3)
        self.assertEqual(self.delivery('3', order=self.order).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.DELIVERED)
        delivery = m.OutboundOrder.objects.get(outbound_type=m.OutboundKind.SALE)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.route('delivery_delete', delivery.pk)).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.FORMAL)
        self.assertEqual(self.balance(self.product), 3)

    def test_order_requires_every_formal_shipment_signed_and_reopens_on_revocation(self):
        self.stock(self.product, 3)
        self.assertEqual(self.delivery('1', order=self.order).status_code, 302)
        first = m.OutboundOrder.objects.get()
        detail = self.route('delivery_detail', first.pk)
        sign = self.route('delivery_signature', first.pk)
        self.assertContains(self.client.get(detail), '登记签收')
        self.client.force_login(self.production)
        self.assertEqual(self.client.post(sign, {'signed_by': '收货人'}).status_code, 403)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.post(sign, {'signed_by': '收货甲'}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.FORMAL)
        self.assertEqual(self.delivery('2', order=self.order).status_code, 302)
        second = m.OutboundOrder.objects.exclude(pk=first.pk).get()
        order_detail = self.route('customer_order_detail', self.order.pk)
        self.assertContains(self.client.get(order_detail), '关联发货与签收')
        self.assertContains(self.client.post(order_detail, {'status': 'received'}), '自动更新')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.DELIVERED)
        self.assertContains(self.delivery('2', order=self.order, pk=first.pk), '不能直接修改')
        self.assertEqual(self.client.post(self.route('delivery_signature', second.pk), {'signed_by': '收货乙'}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.RECEIVED)
        self.assertEqual(self.client.post(sign, {'action': 'revoke', 'reason': '录错'}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(self.route('delivery_delete', first.pk))
        self.assertTrue(m.OutboundOrder.objects.filter(pk=first.pk).exists())
        self.client.post(sign, {'action': 'revoke'})
        first.refresh_from_db()
        self.assertIsNotNone(first.signed_at)
        self.client.post(sign, {'action': 'revoke', 'reason': '姓名登记错误'})
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.DELIVERED)
        self.assertEqual(self.balance(self.product), 0)
        self.client.post(sign, {'signed_by': '更正收货人'})
        self.client.post(sign, {'signed_by': '重复提交'})
        self.order.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.RECEIVED)
        self.assertEqual(first.signed_by, '更正收货人')
        self.assertEqual(InternalMessage.objects.filter(event_key__startswith=f'delivery:{first.pk}:signed').count(), 2)

    def test_sample_delivery_does_not_consume_the_formal_commitment(self):
        self.stock(self.product, 4)
        self.order.status = m.CustomerOrderStatus.SAMPLE_READY
        self.order.save(update_fields=['status'])
        self.assertEqual(self.delivery('1', order=self.order).status_code, 302)
        sample = m.OutboundOrder.objects.get()
        self.assertTrue(sample.is_sample)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.SAMPLE_SENT)
        self.assertEqual(self.client.post(self.route('delivery_signature', sample.pk), {'signed_by': '样品收货人'}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.SAMPLE_SENT)
        self.assertEqual(self.client.post(self.route('customer_order_detail', self.order.pk), {'status': 'sample_confirmed'}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.client.post(self.route('customer_order_formalize', self.order.pk), {
            'revision': self.order.updated_at.isoformat(),
        }).status_code, 302)
        self.assertEqual(self.delivery('3', order=self.order).status_code, 302)
        formal = m.OutboundOrder.objects.get(is_sample=False)
        self.assertEqual(formal.lines.get().quantity, 3)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, m.CustomerOrderStatus.DELIVERED)
