from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from .audit_signals import trim_audit_history
from .models import Category, InboundOrder, Item, OutboundApproval, TableOperationAudit


class GenericTableTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.admin = users.objects.create_user(
            username='table-admin', password='test', role='admin')
        self.engineer = users.objects.create_user(
            username='table-engineer', password='test', role='engineer',
            department='生产部')
        category = Category.objects.create(name='表格测试分类')
        self.first = Item.objects.create(
            category=category, code='TABLE-001', name='筛选用物料',
            purchase_price='18.50')
        self.second = Item.objects.create(
            category=category, code='TABLE-002', name='另一物料',
            purchase_price='28.50')

    def test_table_api_filters_and_paginates(self):
        self.client.force_login(self.admin)
        for index in range(3, 12):
            Item.objects.create(
                category=self.first.category, code=f'TABLE-{index:03}',
                name=f'分页物料 {index}')
        response = self.client.get(reverse('table_data', args=['items']), {
            'q': 'TABLE-', 'page_size': '10',
        })
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['count'], 11)
        self.assertEqual(payload['pages'], 2)
        self.assertEqual(len(payload['rows']), 10)
        self.assertIn('purchase_price', [c['key'] for c in payload['columns']])
        priced = self.client.get(reverse('table_data', args=['items']), {
            'q': 'TABLE-001',
        }).json()
        price_index = [c['key'] for c in priced['columns']].index('purchase_price')
        self.assertEqual(priced['rows'][0]['cells'][price_index], '18.50')

    def test_engineer_table_api_does_not_return_purchase_price(self):
        self.client.force_login(self.engineer)
        response = self.client.get(reverse('table_data', args=['items']))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn('purchase_price', [c['key'] for c in payload['columns']])
        self.assertNotIn('18.50', response.content.decode())

    def test_print_and_excel_export_use_the_selected_record_scope(self):
        self.client.force_login(self.admin)
        print_response = self.client.get(reverse('table_data', args=['items']), {
            'format': 'print', 'ids': str(self.first.pk), 'q': 'TABLE-',
        })
        self.assertEqual(print_response.status_code, 200)
        self.assertContains(print_response, '筛选用物料')
        self.assertNotContains(print_response, '另一物料')

        excel_response = self.client.get(reverse('table_data', args=['items']), {
            'format': 'xlsx', 'ids': str(self.first.pk), 'q': 'TABLE-',
        })
        self.assertEqual(excel_response.status_code, 200)
        workbook = load_workbook(BytesIO(excel_response.content), read_only=True)
        rows = list(workbook.active.values)
        self.assertIn('筛选用物料', rows[1])
        self.assertNotIn('另一物料', [value for row in rows for value in row])
        summary = next(row for row in rows if row[0] == '全部所选范围合计 / 条数')
        self.assertEqual(summary[1], 1)

        out_of_scope = self.client.get(reverse('table_data', args=['items']), {
            'format': 'print', 'ids': str(self.second.pk), 'q': 'TABLE-001',
        })
        self.assertEqual(out_of_scope.status_code, 400)

    def test_duplicate_quick_create_preserves_submitted_name_and_offers_existing(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('table_form', args=['categories']), {'name': '表格测试分类'})
        self.assertEqual(response.status_code, 409)
        payload = response.json()
        self.assertEqual(payload['duplicate']['id'], self.first.category_id)
        self.assertIn('表格测试分类', payload['html'])
        self.assertEqual(Category.objects.filter(name='表格测试分类').count(), 1)

    def test_admin_logs_capture_one_summary_for_a_successful_change(self):
        self.client.force_login(self.admin)
        url = reverse('table_form', args=['categories'])
        form = {'name': '新建日志分类', 'sort_order': '0', 'note': '首次提交'}
        self.assertEqual(self.client.post(url, form).status_code, 200)
        created = TableOperationAudit.objects.get()
        self.assertEqual(created.actor, self.admin.username)
        self.assertEqual(created.details['summary'], '新增原料分类 · 新建日志分类')
        self.assertEqual(created.submitted, {})
        self.assertEqual(created.changes, {})
        self.assertEqual(self.client.post(url, form).status_code, 409)
        self.assertEqual(TableOperationAudit.objects.count(), 1)
        self.assertEqual(self.client.post(url + f'?id={created.object_id}', {
            **form, 'note': '修改后的说明',
        }).status_code, 200)
        changed = TableOperationAudit.objects.latest('pk')
        self.assertEqual(changed.details['summary'], '修改原料分类 · 新建日志分类')
        self.assertEqual(TableOperationAudit.objects.count(), 2)

    def test_stock_operations_log_business_events_without_detail_rows(self):
        self.client.force_login(self.admin)
        day = date.today().isoformat()
        lines = {
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0',
            'lines-0-item': self.first.pk, 'lines-0-quantity': '10', 'lines-0-unit_price': '18.50',
        }
        response = self.client.post(reverse('inbound_create'), {'inbound_date': day, **lines})
        self.assertEqual(response.status_code, 302)
        inbound = InboundOrder.objects.get()
        self.assertEqual(TableOperationAudit.objects.get().details['summary'], f'新增原料入库单 · {inbound.order_no}')
        self.assertEqual(self.first.current_stock, Decimal('10'))

        signer = get_user_model().objects.create_user(username='stock-signer', role='admin')
        response = self.client.post(reverse('issue_create'), {
            **lines, 'lines-0-quantity': '3', 'outbound_date': day, 'usage_note': '验证领料签核',
            'approver': signer.pk, 'approval_key': str(uuid4()),
        })
        self.assertEqual(response.status_code, 302)
        approval = OutboundApproval.objects.get()
        self.assertEqual(TableOperationAudit.objects.latest('pk').details['summary'], f'提交领料签核 · SQ-{approval.pk}')
        self.assertEqual(self.first.current_stock, Decimal('10'))
        self.client.force_login(signer)
        response = self.client.post(reverse('outbound_approval_detail', args=[approval.pk]), {'action': 'approved'})
        self.assertEqual(response.status_code, 302)
        approval.refresh_from_db()
        self.assertEqual(approval.status, OutboundApproval.Status.APPROVED)
        self.assertEqual(self.first.current_stock, Decimal('7'))
        response = self.client.post(reverse('issue_delete', args=[approval.result_id]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.first.current_stock, Decimal('10'))
        logs = self.client.get(reverse('table_data', args=['audit'])).json()['rows']
        self.assertEqual(len(logs), 4)
        self.assertEqual(logs[0]['values']['summary'], f'作废领料单 · {approval.result_no}')
        self.assertIn('通过出库签核', logs[1]['values']['summary'])

    def test_audit_page_search_export_and_print_use_the_same_compact_columns(self):
        inbound_path = reverse('inbound_create')
        event = TableOperationAudit.objects.create(
            actor='operator', table='inventory.InboundOrder', action='新增',
            object_label='RK-001', path=inbound_path,
            changes={'note': '完整表单内容'}, submitted={'note': ['完整表单内容']},
        )
        TableOperationAudit.objects.create(actor='operator', table='inventory.StockLedger', action='新增', path=inbound_path)
        TableOperationAudit.objects.create(actor='operator', table='http.request', action='提交请求', path=inbound_path)
        latest = TableOperationAudit.objects.create(actor='other', table='items', action='edit', object_label='原料 A')
        self.client.force_login(self.admin)
        url = reverse('table_data', args=['audit'])
        page = reverse('table_page', args=['audit'])
        result = self.client.get(page)
        self.assertContains(result, '操作事项')
        self.assertNotContains(result, '本页小计')
        self.assertNotContains(result, '完整表单内容')
        self.assertEqual([row['id'] for row in self.client.get(url).json()['rows']], [latest.pk, event.pk])
        for q in ('新增原料入库单', 'rk-001', 'operator'):
            result = self.client.get(url, {'q': q}).json()
            self.assertEqual([column['label'] for column in result['columns']], ['时间', '操作人', '操作事项'])
            self.assertEqual(result['rows'][0]['cells'][1:], ['operator', '新增原料入库单 · RK-001'])
            self.assertEqual(result['count'], 1)
        self.assertEqual(self.client.get(url, {'q': '完整表单内容'}).json()['count'], 0)
        workbook = load_workbook(BytesIO(self.client.get(url, {'q': 'RK-001', 'format': 'xlsx'}).content))
        self.assertEqual(list(workbook.active.values)[0], ('时间', '操作人', '操作事项'))
        self.assertEqual(workbook.active.max_row, 2)
        self.assertEqual(workbook.active['C2'].value, '新增原料入库单 · RK-001')
        printed = self.client.get(url, {'q': 'RK-001', 'format': 'print'})
        self.assertContains(printed, '新增原料入库单 · RK-001')
        self.assertNotContains(printed, '完整表单内容')
        viewer = get_user_model().objects.create_user(username='table-viewer', role='viewer')
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(page).status_code, 403)
        self.assertEqual(self.client.get(url, {'format': 'xlsx'}).status_code, 403)

    def test_admin_can_delete_log_rows_with_confirmation_preview(self):
        self.client.force_login(self.admin)
        entry = TableOperationAudit.objects.create(
            actor='test', table='test', action='测试日志')
        endpoint = reverse('table_action', args=['audit'])
        payload = {'action': 'delete', 'scope': 'selected', 'ids': [entry.pk]}
        preview = self.client.post(
            endpoint, data=json.dumps(payload), content_type='application/json')
        self.assertEqual(preview.status_code, 200)
        payload['token'] = preview.json()['token']
        response = self.client.post(
            endpoint, data=json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TableOperationAudit.objects.exists())

    def test_admin_can_delete_all_filtered_log_rows(self):
        self.client.force_login(self.admin)
        rows = [TableOperationAudit(actor=actor, table='items', action='create', object_label='测试原料')
                for actor in ('operator', 'operator', 'other')]
        TableOperationAudit.objects.bulk_create(rows)
        endpoint = reverse('table_action', args=['audit']) + '?q=operator'
        payload = {'action': 'delete', 'scope': 'all'}
        preview = self.client.post(endpoint, payload, content_type='application/json')
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()['count'], 2)
        payload['token'] = preview.json()['token']
        self.assertEqual(self.client.post(endpoint, payload, content_type='application/json').status_code, 200)
        self.assertEqual(list(TableOperationAudit.objects.values_list('actor', flat=True)), ['other'])

    def test_audit_retention_keeps_only_the_newest_twenty_thousand(self):
        TableOperationAudit.objects.bulk_create([
            TableOperationAudit(actor='批量测试', table='test', action='新增')
            for _ in range(20_005)
        ], batch_size=1_000)
        trim_audit_history()
        self.assertEqual(TableOperationAudit.objects.count(), 20_000)
        self.assertEqual(TableOperationAudit.objects.order_by('pk').first().actor, '批量测试')
