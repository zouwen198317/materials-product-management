from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from .audit_display import summary
from .audit_navigation import destination
from .models import Category, Item, ItemKind, TableOperationAudit


class AuditNavigationTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(username='log-admin', role='admin')
        self.viewer = get_user_model().objects.create_user(username='log-viewer', role='viewer')
        self.category = Category.objects.create(name='日志链接分类')
        self.item = Item.objects.create(code='LOG-001', name='同名原料', category=self.category)
        self.other = Item.objects.create(code='LOG-002', name='同名原料', category=self.category)
        self.client.force_login(self.admin)

    def event(self, **values):
        defaults = dict(actor=self.admin.username, table='items', action='edit', count=1,
                        object_id=str(self.item.pk), object_label=self.item.code,
                        path=reverse('table_form', args=['items']))
        return TableOperationAudit.objects.create(**(defaults | values))

    def test_historical_summaries_are_short_and_do_not_expose_field_dumps(self):
        for action, expected in [('create', '新增'), ('edit', '修改'), ('delete', '删除')]:
            row = self.event(action=action, details={'summary': '秘密字段和大段旧表单内容' * 100},
                             changes={'secret': 'hidden'}, submitted={'note': ['hidden']})
            self.assertEqual(summary(row), expected + '原料 · LOG-001')
        row = self.event(object_label='长名称' * 100, action='edit')
        self.assertLessEqual(len(summary(row)), 55)
        row = self.event(object_label='{"field": "secret"}')
        self.assertEqual(summary(row), '修改原料')

    def test_current_record_link_targets_its_exact_row_and_preserves_exports(self):
        row = self.event()
        response = self.client.get(reverse('audit_open', args=[row.pk]))
        url = response['Location']
        self.assertEqual(parse_qs(urlsplit(url).query), {'record': [str(self.item.pk)]})
        self.assertEqual(self.client.get(url).status_code, 200)
        query = {'record': self.item.pk}
        data = self.client.get(reverse('table_data', args=['items']), query).json()
        self.assertEqual([record['id'] for record in data['rows']], [self.item.pk])
        workbook = load_workbook(BytesIO(self.client.get(reverse('table_data', args=['items']),
                                  query | {'format': 'xlsx'}).content))
        self.assertIn(self.item.code, [cell.value for cell in workbook.active['A']])
        self.assertNotIn(self.other.code, [cell.value for cell in workbook.active['A']])

    def test_deleted_record_opens_its_list_without_replaying_delete(self):
        pk = self.item.pk
        row = self.event(action='delete', path=reverse('item_delete', args=[pk]))
        self.item.delete()
        url, removed = destination(row)
        self.assertTrue(removed)
        self.assertEqual(urlsplit(url).path, reverse('table_page', args=['items']))
        response = self.client.get(reverse('audit_open', args=[row.pk]), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '原记录已删除')
        self.assertTrue(Item.objects.filter(pk=self.other.pk).exists())

    def test_model_product_record_opens_current_product_detail(self):
        product_category = Category.objects.create(name='产品分类', kind=ItemKind.FINISHED)
        product = Item.objects.create(code='PROD-001', name='产品', kind=ItemKind.FINISHED,
                                      category=product_category)
        row = self.event(table='inventory.Item', object_type='inventory.Item', object_id=str(product.pk))
        self.assertEqual(destination(row), (reverse('product_detail', args=[product.pk]), False))

    def test_batch_actions_open_list_and_do_not_guess_a_single_record(self):
        row = self.event(count=2, object_id=f'{self.item.pk},{self.other.pk}', action='delete')
        self.assertEqual(destination(row), (reverse('table_page', args=['items']), False))
        self.assertEqual(summary(row), '删除原料（2 条）')

    def test_shortcuts_require_administrator_and_never_trust_stored_urls(self):
        row = self.event(path='https://outside.invalid/delete/')
        self.assertTrue(destination(row)[0].startswith('/tables/items/'))
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse('audit_open', args=[row.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('table_data', args=['audit'])).status_code, 403)

    def test_list_rows_include_link_and_exports_remain_three_columns(self):
        row = self.event(details={'summary': '大段旧字段'}, changes={'field': 'secret'})
        data = self.client.get(reverse('table_data', args=['audit'])).json()
        self.assertEqual(data['rows'][0]['links'], [
            {'label': '打开事项', 'url': reverse('audit_open', args=[row.pk])}])
        printed = self.client.get(reverse('table_data', args=['audit']), {'format': 'print'})
        self.assertContains(printed, '修改原料 · LOG-001')
        self.assertNotContains(printed, '大段旧字段')
        workbook = load_workbook(BytesIO(self.client.get(reverse('table_data', args=['audit']),
                                  {'format': 'xlsx'}).content))
        self.assertEqual(list(workbook.active.values)[0], ('时间', '操作人', '操作事项'))

    def test_user_maintenance_outside_request_does_not_generate_logs(self):
        self.item.note = '系统维护测试'
        self.item.save()
        self.assertFalse(TableOperationAudit.objects.exists())

    def test_purchase_inbound_and_issue_shortcuts_open_document_details(self):
        from .models import InboundOrder, OutboundOrder, PurchaseOrder, Supplier
        supplier = Supplier.objects.create(code='LOG-SUP', name='链接测试供应商')
        documents = [
            ('purchases', PurchaseOrder.objects.create(order_no='LOG-PO', supplier=supplier,
                                                       operator=self.admin), 'purchase_detail'),
            ('inbound', InboundOrder.objects.create(order_no='LOG-IN', supplier=supplier,
                                                     operator=self.admin), 'inbound_detail'),
            ('issues', OutboundOrder.objects.create(order_no='LOG-OUT', operator=self.admin), 'issue_detail'),
        ]
        for key, document, route in documents:
            with self.subTest(key=key):
                row = self.event(table=key, object_id=str(document.pk), object_label=document.order_no)
                self.assertEqual(destination(row), (reverse(route, args=[document.pk]), False))
                self.assertEqual(self.client.get(reverse('audit_open', args=[row.pk]), follow=True).status_code, 200)

    def test_approval_shortcut_uses_approval_id_and_does_not_execute_an_action(self):
        from uuid import uuid4
        from .models import OutboundApproval
        approval = OutboundApproval.objects.create(key=uuid4(), kind='issues', requester=self.viewer,
                                                   approver=self.admin, payload={})
        row = self.event(table='出库签核', action='提交', object_id=str(approval.pk))
        self.assertEqual(destination(row), (reverse('outbound_approval_detail', args=[approval.pk]), False))
        self.assertEqual(self.client.post(reverse('audit_open', args=[row.pk])).status_code, 405)
        approval.refresh_from_db()
        self.assertEqual(approval.status, OutboundApproval.Status.PENDING)

    def test_old_reset_log_returns_to_the_corresponding_system_form(self):
        row = self.event(table='accounts.SystemResetAudit', path=reverse('system_reset'))
        self.assertEqual(destination(row), (reverse('system_reset'), False))

    def test_invalid_record_filter_is_rejected(self):
        for value in ('invalid', '-1', '9' * 100):
            with self.subTest(value=value):
                self.assertEqual(self.client.get(reverse('table_data', args=['items']),
                                                 {'record': value}).status_code, 400)
