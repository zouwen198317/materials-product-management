from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.internal_messages import publish
from accounts.models import InternalDecision as Decision, InternalMessageKind as Kind, Role, User

from . import models as m


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class GlobalSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.engineer = User.objects.create_user('search-engineer', role=Role.ENGINEER, department='工程部')
        cls.sales = User.objects.create_user('search-sales', role=Role.SALES, department='业务部')
        cls.buyer = User.objects.create_user('search-buyer', role=Role.PURCHASER, department='采购部')
        cls.admin = User.objects.create_user('search-admin', role=Role.ADMIN)
        cls.product = m.Item.objects.create(code='SEARCH-PRODUCT', name='点胶测试成品', model_no='SEARCH-MODEL',
            category=m.Category.objects.create(kind=m.ItemKind.FINISHED, name='搜索测试成品'), kind=m.ItemKind.FINISHED)
        supplier = m.Supplier.objects.create(code='SEARCH-SUPPLIER', name='精确搜索供货商')
        cls.purchase = m.PurchaseOrder.objects.create(order_no='SEARCH-CG', supplier=supplier, operator=cls.buyer)
        cls.sample = m.FinishedSampleRequest.objects.create(key=uuid4(), applicant=cls.sales, department='business',
            product=cls.product, product_label=str(cls.product), quantity=1, purpose='搜索待领样品', unit=cls.product.unit)
        cls.shortage = m.IssuePurchaseRequest.objects.create(key=uuid4(), requester=cls.engineer,
            payload={'header': {'usage_note': '规格物料待采购'}, 'groups': []})

    def results(self, term):
        response = self.client.get(reverse('global_search_suggestions'), {'q': term})
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        return response.json()

    def test_entries_aliases_actions_and_successful_destination(self):
        self.client.force_login(self.admin)
        result = self.results('采购单')['entries']
        urls = [item['url'] for item in result]
        self.assertEqual(urls.count(reverse('purchase_list')), 1)
        self.assertIn(reverse('purchase_create'), urls)
        result = self.results('成品领料单')['entries']
        sample_form = next(item for item in result if item['type'] == '新建表单')
        self.assertContains(self.client.get(sample_form['url'].split('#', 1)[0]),
                            'id="sample-application" class="no-print" open')
        self.client.force_login(self.engineer)
        self.assertNotIn(reverse('purchase_create'), [item['url'] for item in self.results('采购单')['entries']])
        self.assertNotIn(reverse('user_list'), [item['url'] for item in self.results('用户管理')['entries']])

    def test_branch_visibility_and_exact_number(self):
        self.client.force_login(self.engineer)
        self.assertEqual(self.results(self.purchase.order_no)['records'], [])
        self.assertEqual(self.results(self.sample.number)['records'], [])
        self.assertEqual(self.results('规格物料')['records'][0]['title'], self.shortage.number)
        self.client.force_login(self.buyer)
        row = self.results('精确搜索供货商')['records'][0]
        self.assertEqual(row, {'type': '采购单', 'title': self.purchase.order_no, 'detail': '精确搜索供货商',
                               'url': reverse('purchase_detail', args=[self.purchase.pk])})
        self.assertEqual(self.client.get(row['url']).status_code, 200)
        self.client.force_login(self.sales)
        self.assertEqual(self.results(self.sample.number.lower())['records'][0]['url'],
                         reverse('finished_sample_detail', args=[self.sample.pk]))
        self.assertEqual(self.results(self.shortage.number)['records'], [])

    def test_search_bar_and_html_results(self):
        page = reverse('global_search')
        self.assertEqual(self.client.get(page, {'q': '采购单'}).status_code, 302)
        self.assertNotContains(self.client.get(reverse('accounts_login')), 'id="jbr-search-keyword"')
        self.client.force_login(self.engineer)
        self.assertContains(self.client.get(reverse('workspace_home')), 'id="jbr-search-keyword"')
        response = self.client.get(page, {'q': self.product.model_no})
        self.assertContains(response, f'href="{reverse("product_detail", args=[self.product.pk])}"')
        self.assertContains(response, self.product.name)
        self.assertContains(self.client.get(page, {'q': '<script>alert(1)</script>'}), '&lt;script&gt;')

    def test_message_scope_and_links(self):
        department = publish(key='search-dept', title='工程验收通知', body='试验夹具核对', sender=self.sales,
                             departments=('engineering', 'procurement'))
        private = publish(key='search-private', title='个人结算通知', body='内部对账资料', sender=self.sales,
                          users=(self.buyer.pk,))
        registration = publish(key='search-reg', title='新员工注册审核', body='注册审核地址', sender=self.sales,
                               users=(self.engineer.pk, self.admin.pk), departments=('engineering',),
                               source=('registration', self.sales.pk))
        department_url = reverse('department_message_detail', args=['engineering', department.pk])
        private_url = reverse('internal_detail', args=[private.pk])
        registration_url = reverse('internal_detail', args=[registration.pk])

        self.client.force_login(self.engineer)
        self.assertEqual([row['url'] for row in self.results('试验夹具')['notices']], [department_url])
        self.assertEqual(self.client.get(department_url).status_code, 200)
        self.assertEqual(self.results('内部对账')['notices'], [])
        self.assertEqual(self.results('新员工注册')['notices'], [])
        self.assertEqual(self.client.get(registration_url).status_code, 404)
        self.assertEqual(self.client.get(reverse('department_message_detail',
                                                 args=['engineering', registration.pk])).status_code, 404)
        response = self.client.get(reverse('global_search'), {'q': '个人结算通知'})
        self.assertNotContains(response, private_url)
        self.assertEqual(self.client.get(private_url).status_code, 404)

        self.client.force_login(self.buyer)
        self.assertEqual([row['url'] for row in self.results('内部对账')['notices']], [private_url])
        self.assertEqual(self.client.get(private_url).status_code, 200)
        self.assertEqual(self.client.get(department_url).status_code, 403)
        self.client.force_login(self.sales)
        self.assertEqual([row['url'] for row in self.results('内部对账')['notices']], [private_url])
        self.client.force_login(self.admin)
        self.assertEqual(self.results('个人结算')['notices'], [])
        self.assertEqual([row['url'] for row in self.results('试验夹具')['notices']], [department_url])
        self.assertEqual([row['url'] for row in self.results('新员工注册')['notices']], [registration_url])

    def test_search_signing_status_and_open_for_existing_action(self):
        sign = publish(key='search-sign', title='夹具领用确认', body='验证用签核正文', sender=self.sales,
                       signer=self.engineer, departments=('engineering',), kind=Kind.REQUEST,
                       decision=Decision.PENDING)
        url = reverse('internal_detail', args=[sign.pk])
        self.client.force_login(self.engineer)
        entries = self.results('待签核')['entries']
        self.assertIn(reverse('internal_inbox') + '?tab=sign', [entry['url'] for entry in entries])
        response = self.results('待签核 夹具')
        self.assertEqual([row['url'] for row in response['notices']], [url])
        self.assertTrue(response['notices'][0]['pending'])
        self.assertIn('待签核', response['notices'][0]['detail'])
        self.assertNotIn('验证用签核正文', str(response))
        html = self.client.get(reverse('global_search'), {'q': '夹具领用'})
        self.assertContains(html, '通知与签核')
        self.assertContains(html, f'href="{url}"')
        self.assertContains(html, 'jbr-search-meta internal-red')
        self.assertNotContains(html, '验证用签核正文')
        self.assertContains(self.client.get(url), '批准签核')
        self.assertEqual(self.client.post(reverse('internal_decide', args=[sign.pk]),
                                          {'action': 'approved', 'opinion': '不在搜索结果展示的意见'}).status_code, 302)
        self.assertEqual(self.results('待签核 夹具')['notices'], [])
        self.client.force_login(self.sales)
        found = self.results('签核结果')['notices']
        self.assertEqual(found[0]['type'], '签核结果')
        self.assertIn('已批准', found[0]['title'])
        self.assertFalse(found[0]['pending'])
        self.assertNotIn('不在搜索结果展示的意见', str(found))
