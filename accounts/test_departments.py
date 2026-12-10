from django.test import TestCase
from django.urls import reverse

from .departments import (
    DEPARTMENT_LABELS,
    department_navigation,
    departments_for_user,
    normalize_department,
)
from .forms import ProfileForm
from .models import Role, User
from inventory.models import Customer, CustomerOrder, CustomerOrderStatus


class DepartmentWorkspaceTests(TestCase):
    def test_production_dashboard_renders_without_project_labels(self):
        admin = User.objects.create_user(
            username='board-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse('production_home'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '生产看板')
        self.assertContains(response, '近七日产量')
        self.assertNotContains(response, '归属项目')
        self.assertNotContains(response, '登记生产入库')
        board = response.content.decode().split('<main class="production-board">', 1)[1].split('</main>', 1)[0]
        self.assertNotIn('新建产品', board)

    def test_legacy_department_normalization_does_not_rewrite_rd_visibility(self):
        user = User.objects.create_user(
            username='legacy-rd', password='EngineerPass193!',
            role=Role.ENGINEER, department='研发部')

        self.assertEqual(normalize_department(user.department), 'engineering')
        self.assertEqual(departments_for_user(user), ['engineering'])
        self.assertTrue(user.in_rd_department)

    def test_blank_department_uses_existing_role_as_navigation_fallback(self):
        purchaser = User.objects.create_user(
            username='old-purchaser', password='PurchaserPass193!',
            role=Role.PURCHASER)
        engineer = User.objects.create_user(
            username='old-engineer', password='EngineerPass193!',
            role=Role.ENGINEER)

        self.assertEqual(departments_for_user(purchaser), ['procurement'])
        self.assertEqual(departments_for_user(engineer), ['engineering'])

    def test_warehouse_and_shipping_keep_distinct_department_boards(self):
        for label, code in (('仓库', 'warehouse'), ('仓储部', 'warehouse'),
                            ('出货', 'shipping'), ('发货部', 'shipping')):
            with self.subTest(label=label):
                user = User.objects.create_user(username=f'department-{label}', department=label,
                                                role=Role.ENGINEER)
                self.assertEqual(departments_for_user(user), [code])
                self.client.force_login(user)
                board = reverse('department_messages', args=[code])
                self.assertRedirects(self.client.get(reverse('department_messages_home')), board,
                                     fetch_redirect_response=False)
                response = self.client.get(board)
                self.assertContains(response, f'{DEPARTMENT_LABELS[code]}信息面板')
                self.assertEqual([item['code'] for item in response.context['internal_boards']], [code])

    def test_department_page_only_opens_for_assigned_or_legacy_role_department(self):
        user = User.objects.create_user(
            username='purchaser', password='PurchaserPass193!',
            role=Role.PURCHASER, department='采购部')
        self.client.force_login(user)

        allowed = self.client.get(reverse(
            'department_workspace', args=['procurement']))
        denied = self.client.get(reverse(
            'department_workspace', args=['business']))

        self.assertEqual(allowed.status_code, 200)
        self.assertContains(allowed, '采购部')
        self.assertContains(allowed, '物料入库')
        self.assertNotContains(allowed, '客户订单')
        self.assertEqual(denied.status_code, 403)

    def test_admin_workspace_shows_all_department_actions(self):
        admin = User.objects.create_user(
            username='workspace-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse('workspace_home'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '工作台')
        self.assertContains(response, '生产看板')
        self.assertContains(response, '采购首页')
        self.assertContains(response, '客户订单')
        self.assertEqual(set(departments_for_user(admin)), {
            'production', 'engineering', 'procurement', 'business',
            'warehouse', 'shipping', 'finance', 'general_office',
        })
        for label in DEPARTMENT_LABELS.values():
            self.assertContains(
                self.client.get(reverse('department_workspace', args=[
                    next(code for code, name in DEPARTMENT_LABELS.items()
                         if name == label)
                ])), label)

    def test_all_modules_page_shows_department_navigation_in_sidebar(self):
        admin = User.objects.create_user(
            username='all-modules-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse('all_modules'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '所有模块')
        self.assertContains(response, '生产部 / 生产作业')
        self.assertContains(response, '采购部 / 采购业务')
        self.assertContains(response, '业务部 / 客户与销售')
        self.assertContains(response, '财务部 / 财务管理')

    def test_admin_workspace_uses_factory_menu_terms(self):
        admin = User.objects.create_user(
            username='catalog-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse('workspace_home'))

        self.assertEqual(response.status_code, 200)
        for label in (
            '原料列表', '库存总览（原料与成品）', '产品列表',
            '采购首页', '销售首页', '用户管理',
        ):
            self.assertContains(response, label)
        self.assertNotContains(response, '商品参数')
        self.assertNotContains(response, '项目看板')

    def test_procurement_home_links_to_pages_not_standalone_operations(self):
        admin = User.objects.create_user(
            username='procurement-home-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse('procurement_home'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '采购入库记录')
        self.assertContains(response, '供应商列表')
        self.assertNotContains(response, '新建供应商')
        self.assertNotContains(response, f'href="{reverse("import_items")}"')
        self.assertNotContains(response, '导出入库记录')

        item_table = self.client.get(reverse('dashboard'))
        self.assertEqual(item_table.status_code, 200)
        self.assertContains(item_table, '导入原料')

    def test_department_is_not_editable_in_personal_profile(self):
        user = User.objects.create_user(
            username='profile-user', password='ProfilePass193!',
            role=Role.ENGINEER, department='工程部')
        form = ProfileForm(
            data={'first_name': 'New', 'last_name': '', 'email': '',
                  'phone': '', 'department': '总经办'},
            instance=user)

        self.assertTrue(form.is_valid())
        form.save()
        user.refresh_from_db()
        self.assertEqual(user.department, '工程部')

    def test_department_navigation_hides_restricted_actions(self):
        viewer = User.objects.create_user(
            username='business-viewer', password='ViewerPass193!',
            role=Role.VIEWER, department='业务部')

        groups = department_navigation(viewer, 'business')
        labels = {link['label'] for group in groups for link in group['links']}

        self.assertIn('客户管理', labels)
        self.assertNotIn('新增送货单', labels)
        self.assertNotIn('客户业务汇总', labels)

    def test_department_navigation_contains_unique_page_links_not_create_actions(self):
        admin = User.objects.create_user(
            username='navigation-dedup-admin', password='AdminPass193!',
            role=Role.ADMIN)
        for department, _ in DEPARTMENT_LABELS.items():
            groups = department_navigation(admin, department)
            links = [link for group in groups for link in group['links']]
            urls = [link['url'] for link in links]
            self.assertEqual(len(urls), len(set(urls)), department)
            self.assertNotIn(reverse('product_create'), urls, department)
            self.assertNotIn(reverse('assembly_create'), urls, department)
            self.assertNotIn(reverse('issue_create'), urls, department)
            self.assertNotIn(reverse('inbound_create'), urls, department)
            self.assertNotIn(reverse('delivery_create'), urls, department)
            self.assertNotIn(reverse('system_reset'), urls, department)

    def test_every_department_can_open_product_list_and_only_business_and_engineering_have_create_shortcut(self):
        admin = User.objects.create_user(username='product-workspace-admin', role=Role.ADMIN)
        self.client.force_login(admin)
        create_path = reverse('product_create')
        create_link = f'href="{create_path}"'
        list_path = reverse('product_list')
        for code in DEPARTMENT_LABELS:
            with self.subTest(department=code):
                workspace = self.client.get(reverse('department_workspace', args=[code]))
                self.assertContains(workspace, f'href="{list_path}"', count=2)
                if code in ('business', 'engineering'):
                    self.assertContains(workspace, create_link, count=1)
                else:
                    self.assertNotContains(workspace, create_link)
                self.assertEqual(self.client.get(list_path).status_code, 200)
        for page in ('workspace_home', 'all_modules'):
            self.assertNotContains(self.client.get(reverse(page)), create_link)
        self.assertEqual(self.client.get(create_path).status_code, 200)

    def test_engineering_workspace_links_tests_and_both_stock_scopes_without_legacy_archives(self):
        engineer = User.objects.create_user(username='engineering-workspace', role=Role.ENGINEER, department='工程部')
        self.client.force_login(engineer)
        workspace = self.client.get(reverse('department_workspace', args=['engineering']))
        self.assertContains(workspace, '产品研发')
        self.assertContains(workspace, '产品分类')
        self.assertNotContains(workspace, '非标产品')
        self.assertNotContains(workspace, reverse('project_list'))
        stock = reverse('stock_report')
        for link in (reverse('product_test_list'), f'{stock}?kind=purchased', f'{stock}?kind=finished'):
            with self.subTest(link=link):
                self.assertContains(workspace, f'href="{link}"', count=2)
                response = self.client.get(link)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f'href="{link}" class="active"')
                self.assertEqual(self.client.session['active_department'], 'engineering')

    def test_business_viewer_can_open_products_but_has_no_create_link(self):
        viewer = User.objects.create_user(username='product-workspace-viewer', role=Role.VIEWER,
                                          department='业务部')
        self.client.force_login(viewer)
        create_path = reverse('product_create')
        list_path = reverse('product_list')
        workspace = self.client.get(reverse('department_workspace', args=['business']))
        self.assertContains(workspace, f'href="{list_path}"', count=2)
        self.assertNotContains(workspace, f'href="{create_path}"')
        response = self.client.get(list_path)
        self.assertContains(response, '＋新建产品')
        self.assertNotContains(response, f'href="{create_path}"')
        self.assertEqual(self.client.get(create_path).status_code, 403)

    def test_all_department_workspace_deduplicates_page_links(self):
        admin = User.objects.create_user(
            username='navigation-workspace-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse('workspace_home'))

        self.assertEqual(response.status_code, 200)
        sections = response.context['department_sections']
        urls = [link['url'] for section in sections
                for group in section['groups'] for link in group['links']]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertNotContains(response, '所有有权访问的业务表格')

    def test_supplier_issue_and_delivery_lists_offer_toolbar_actions(self):
        admin = User.objects.create_user(
            username='navigation-actions-admin', password='AdminPass193!',
            role=Role.ADMIN)
        self.client.force_login(admin)

        expected = (
            ('supplier_list', 'suppliers', '＋新增供应商'),
            ('issue_list', 'issues', '＋新增领料'),
            ('delivery_list', 'deliveries', '＋新建发货单'),
        )
        for route, key, add_label in expected:
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f'data-key="{key}"')
                self.assertContains(response, 'id="jbr-new"')
                self.assertContains(response, add_label)
                self.assertContains(response, 'id="jbr-export"')
                self.assertContains(response, 'id="jbr-print"')

                excel = self.client.get(reverse('table_data', args=[key]),
                                        {'format': 'xlsx'})
                printed = self.client.get(reverse('table_data', args=[key]),
                                          {'format': 'print'})
                self.assertEqual(excel.status_code, 200)
                self.assertIn('spreadsheetml', excel['Content-Type'])
                self.assertEqual(printed.status_code, 200)
                self.assertContains(printed, '打印')

    def test_quotation_list_is_separate_and_create_defaults_to_quotation(self):
        admin = User.objects.create_user(
            username='quotation-navigation-admin', password='AdminPass193!',
            role=Role.ADMIN)
        customer = Customer.objects.create(name='报价测试客户')
        quote = CustomerOrder.objects.create(
            order_no='Q-TEST-001', customer=customer,
            operator=admin, status=CustomerOrderStatus.QUOTATION)
        order = CustomerOrder.objects.create(
            order_no='O-TEST-001', customer=customer,
            operator=admin, status=CustomerOrderStatus.TO_SAMPLE)
        self.client.force_login(admin)

        quotation_list = self.client.get(reverse('quotation_list'))
        order_list = self.client.get(reverse('customer_order_list'))
        create_page = self.client.get(reverse('quotation_create'))

        self.assertEqual(quotation_list.status_code, 200)
        self.assertEqual(quotation_list.context['table_key'], 'quotations')
        self.assertEqual(
            [row['id'] for row in quotation_list.context['initial_rows']],
            [quote.pk])
        self.assertContains(quotation_list, '＋新建报价单')
        self.assertEqual(order_list.status_code, 200)
        self.assertNotContains(order_list, quote.order_no)
        self.assertContains(order_list, order.order_no)
        self.assertEqual(create_page.status_code, 200)
        self.assertEqual(create_page.context['form']['status'].value(),
                         CustomerOrderStatus.QUOTATION)

    def test_finance_role_gets_finance_workspace_without_admin_actions(self):
        finance_user = User.objects.create_user(
            username='finance-staff', password='FinancePass193!',
            role=Role.FINANCE, department='财务部')
        self.client.force_login(finance_user)

        workspace = self.client.get(reverse(
            'department_workspace', args=['finance']))
        finance_page = self.client.get(reverse('finance_list'))

        self.assertEqual(workspace.status_code, 200)
        self.assertContains(workspace, '收支明细')
        self.assertContains(workspace, '账户统计')
        self.assertNotContains(workspace, '系统管理')
        self.assertEqual(finance_page.status_code, 200)
