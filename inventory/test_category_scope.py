from importlib import import_module
from io import BytesIO
from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from .models import Category, Item, ItemKind


class CategoryScopeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.buyer = users.create_user(username='category-procurement', role='purchaser', department='采购部')
        cls.sales = users.create_user(username='category-sales', role='sales', department='业务部')
        cls.material = Category.objects.create(name='仅原料分类')
        cls.product = Category.objects.create(name='仅产品分类', kind=ItemKind.FINISHED)

    def test_same_name_and_permissions_are_independent(self):
        raw_form = reverse('table_form', args=['categories'])
        product_form = reverse('table_form', args=['product-categories'])
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.post(product_form, {'name': '独立测试'}).status_code, 403)
        self.assertEqual(self.client.post(raw_form, {'name': '独立测试'}).status_code, 200)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.post(raw_form, {'name': '独立测试'}).status_code, 403)
        self.assertEqual(self.client.post(product_form, {'name': '错误上级', 'parent': self.material.pk}).status_code, 400)
        self.assertEqual(self.client.post(product_form, {'name': '独立测试', 'parent': self.product.pk}).status_code, 200)
        self.assertCountEqual(Category.objects.filter(name='独立测试').values_list('kind', flat=True), ItemKind.values)
        self.assertEqual(self.client.post(product_form, {'name': '独立测试'}).status_code, 409)
        self.assertEqual(self.client.post(f'{product_form}?id={self.product.pk}', {
            'name': self.product.name, 'parent': Category.objects.get(name='独立测试', kind=ItemKind.FINISHED).pk,
        }).status_code, 400)

    def test_only_matching_categories_appear_or_can_be_submitted(self):
        self.client.force_login(self.buyer)
        self.assertContains(self.client.get(reverse('category_list')), self.material.name)
        self.assertNotContains(self.client.get(reverse('category_list')), self.product.name)
        self.assertNotContains(self.client.get(reverse('dashboard')), self.product.name)
        raw_form = reverse('table_form', args=['items'])
        payload = {'name': '原料档案', 'code': 'CATEGORY-RAW', 'category': self.product.pk, 'unit': '件', 'min_stock': '0'}
        self.assertEqual(self.client.post(raw_form, payload).status_code, 400)
        self.client.force_login(self.sales)
        result = self.client.get(reverse('product_create'))
        self.assertContains(result, self.product.name)
        self.assertNotContains(result, self.material.name)
        product_form = reverse('product_create')
        payload.update(name='产品档案', code='CATEGORY-FG', category=self.material.pk)
        result = self.client.post(product_form, payload)
        self.assertContains(result, '请选择与当前档案类型一致的分类。')
        self.assertFalse(Item.objects.filter(code='CATEGORY-FG').exists())
        result = self.client.post(product_form, payload | {'category': self.product.pk})
        self.assertEqual(result.status_code, 302)
        product = Item.objects.get(code='CATEGORY-FG')
        self.assertEqual(product.category, self.product)
        list_url = reverse('product_list')
        self.assertEqual(self.client.get(list_url, {'category': self.material.pk}).context['rows'], [])
        response = self.client.get(list_url, {'category': self.product.pk, 'format': 'xlsx'})
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        values = list(workbook['产品列表'].values)
        self.assertEqual(values[0][-1], '产品分类')
        self.assertEqual(values[1][-1], self.product.name)

        result = self.client.post(product_form, payload | {'code': 'CATEGORY-INLINE', 'name': '新分类产品档案', 'category': '',
                                                           'new_category': self.material.name})
        self.assertEqual(result.status_code, 302)
        inline_product = Item.objects.get(code='CATEGORY-INLINE')
        self.assertEqual(inline_product.category.kind, ItemKind.FINISHED)
        self.assertNotEqual(inline_product.category_id, self.material.pk)
        Item.objects.create(code='CATEGORY-GROUP', name='原料档案', category=self.material)
        stock = self.client.get(reverse('table_data', args=['stock']), {'group': 'category'}).json()
        self.assertTrue({'原料 · 仅原料分类', '产品 · 仅原料分类'}.issubset(
            {group['label'] for group in stock['groups']}))

    def test_migration_preserves_tree_and_does_not_recategorize_material(self):
        root = Category.objects.create(name='旧共用根')
        child = Category.objects.create(name='旧共用子类', parent=root, sort_order=4, note='历史说明')
        product_only = Category.objects.create(name='旧产品独有类', parent=root)
        raw = Item.objects.create(code='OLD-RAW', name='旧原料', category=child)
        shared = Item.objects.create(code='OLD-SHARED', name='旧产品', category=child, kind=ItemKind.FINISHED)
        only = Item.objects.create(code='OLD-ONLY', name='旧产品二', category=product_only, kind=ItemKind.FINISHED)
        migration = import_module('inventory.migrations.0024_split_category_kinds')
        migration.split_categories(apps, SimpleNamespace(connection=connection))
        raw.refresh_from_db()
        shared.refresh_from_db()
        only.refresh_from_db()
        self.assertEqual(raw.category, child)
        self.assertEqual(shared.category.kind, ItemKind.FINISHED)
        self.assertEqual(shared.category.parent.kind, ItemKind.FINISHED)
        self.assertEqual(shared.category.parent.name, root.name)
        self.assertEqual(shared.category.note, child.note)
        self.assertEqual(only.category_id, product_only.pk)
        self.assertEqual(only.category.parent_id, shared.category.parent_id)
