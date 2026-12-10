from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from finance.models import EntryKind, FinanceAccount, FinanceEntry
from projects.models import Project, ProjectReceipt

from .models import (
    Category, Customer, InboundLine, InboundOrder, Item, OutboundKind,
    OutboundLine, OutboundOrder, Receipt, SupplierPayment,
)


class CompanyCashflowReportTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(
            username='cashflow-admin', password='test', role='admin')
        self.client.force_login(self.admin)
        category = Category.objects.create(name='统计测试分类')
        self.item = Item.objects.create(
            category=category, code='CF-001', name='统计测试物料')
        self.customer = Customer.objects.create(name='统计测试客户')

        purchase = InboundOrder.objects.create(
            order_no='CF-IN-001', inbound_date=date(2026, 2, 4),
            operator=self.admin)
        InboundLine.objects.create(
            order=purchase, item=self.item, quantity=2,
            unit_price=Decimal('50.00'))
        SupplierPayment.objects.create(
            order=purchase, pay_date=date(2026, 2, 5),
            amount=Decimal('40.00'))

        delivery = OutboundOrder.objects.create(
            order_no='CF-OUT-001', outbound_type=OutboundKind.SALE,
            customer=self.customer, outbound_date=date(2026, 2, 4),
            operator=self.admin)
        OutboundLine.objects.create(
            order=delivery, item=self.item, quantity=1,
            unit_price=Decimal('100.00'))
        Receipt.objects.create(
            order=delivery, receipt_date=date(2026, 2, 6),
            amount=Decimal('60.00'))

        project = Project.objects.create(
            code='CF-PROJ', name='统计测试非标产品',
            contract_amount=Decimal('200.00'))
        ProjectReceipt.objects.create(
            project=project, receipt_date=date(2026, 2, 7),
            amount=Decimal('30.00'))

        account = FinanceAccount.objects.create(name='统计测试财务账户')
        FinanceEntry.objects.create(
            date=date(2026, 2, 4), kind=EntryKind.EXPENSE,
            summary='不应计入业务收支报表', amount=Decimal('999.00'),
            account=account, operator=self.admin)

    def test_month_view_groups_daily_business_inflows_and_outflows(self):
        response = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'month', 'date': '2026-02-15',
        })

        self.assertEqual(response.status_code, 200)
        rows = {row[0]: row for row in response.context['rows']}
        self.assertEqual(len(rows), 28)
        self.assertEqual(rows['2026-02-04'][1:3], [1, Decimal('100.00')])
        self.assertEqual(rows['2026-02-04'][5:7], [1, Decimal('100.00')])
        self.assertEqual(rows['2026-02-05'][3:5], [1, Decimal('40.00')])
        self.assertEqual(rows['2026-02-06'][7:9], [1, Decimal('60.00')])
        self.assertEqual(rows['2026-02-07'][9:11], [1, Decimal('30.00')])
        self.assertNotIn(Decimal('999.00'), [
            cell for row in response.context['rows'] for cell in row])
        self.assertContains(response, '不读取“财务登记”')
        self.assertContains(response, '逐笔业务明细')
        detail_types = {row[1] for row in response.context['details']}
        self.assertEqual(detail_types, {
            '采购入库', '供应商付款', '销售送货', '客户收款', '非标产品回款'})
        self.assertTrue(any('统计测试物料' in row[4]
                            for row in response.context['details']))

    def test_year_and_day_scopes_and_filtered_export(self):
        annual = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'year', 'date': '2026-02-15',
        })
        self.assertEqual(len(annual.context['rows']), 12)
        february = {row[0]: row for row in annual.context['rows']}['2026-02']
        self.assertEqual(february[1:3], [1, Decimal('100.00')])

        daily = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'day', 'date': '2026-02-05',
        })
        self.assertEqual(len(daily.context['rows']), 1)
        self.assertEqual(daily.context['rows'][0][0], '2026-02-05')
        self.assertEqual(daily.context['rows'][0][4], Decimal('40.00'))

        exported = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'month', 'date': '2026-02-05', 'export': 'xlsx',
        })
        self.assertEqual(exported.status_code, 200)
        self.assertIn('spreadsheetml', exported['Content-Type'])
        workbook = load_workbook(BytesIO(exported.content), read_only=True)
        self.assertEqual(workbook.sheetnames, ['公司经营收支', '明细流水'])
        self.assertEqual(workbook['明细流水'].max_row, 6)

        printable = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'month', 'date': '2026-02-05',
        })
        self.assertContains(printable, '统计测试物料')
        self.assertContains(printable, '逐笔业务明细')

    def test_finance_role_can_access_and_navigation_has_independent_entry(self):
        finance_user = get_user_model().objects.create_user(
            username='cashflow-finance', password='test', role='finance',
            department='财务部')
        self.client.force_login(finance_user)

        response = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'day', 'date': '2026-02-04',
        })
        workspace = self.client.get(reverse(
            'department_workspace', args=['finance']))

        self.assertEqual(response.status_code, 200)
        self.assertContains(workspace, '公司经营收支')

    def test_purchase_and_sales_amounts_remain_role_scoped(self):
        purchaser = get_user_model().objects.create_user(
            username='cashflow-purchaser', password='test', role='purchaser')
        self.client.force_login(purchaser)
        purchase_view = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'day', 'date': '2026-02-04',
        })
        self.assertEqual(purchase_view.status_code, 200)
        self.assertIn('采购入库额', purchase_view.context['headers'])
        self.assertNotIn('订单送货金额', purchase_view.context['headers'])

        salesperson = get_user_model().objects.create_user(
            username='cashflow-sales', password='test', role='sales')
        self.client.force_login(salesperson)
        sales_view = self.client.get(reverse('company_cashflow_report'), {
            'scope': 'day', 'date': '2026-02-04',
        })
        self.assertEqual(sales_view.status_code, 200)
        self.assertNotIn('采购入库额', sales_view.context['headers'])
        self.assertIn('订单送货金额', sales_view.context['headers'])

        engineer = get_user_model().objects.create_user(
            username='cashflow-engineer', password='test', role='engineer')
        self.client.force_login(engineer)
        denied = self.client.get(reverse('company_cashflow_report'))
        self.assertEqual(denied.status_code, 302)
