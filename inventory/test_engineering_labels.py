import re
from io import BytesIO
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import Role, User
from .engineering_label_word import DOC_MAGIC, WRITER, LabelWordUnavailable
from .engineering_labels import PIXELS, ROWS
from .models import Category, Customer, EngineeringLabel, EngineeringLabelPrint, Item, ItemKind, Supplier, TableOperationAudit


EXTRA_PRINT_ROUTES = ('engineering_label_browser_print', 'engineering_label_print_docx', 'engineering_label_print_doc')


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class EngineeringLabelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.engineer = User.objects.create_user('labels-engineer', role=Role.ENGINEER, department='工程部')
        cls.admin = User.objects.create_user('labels-admin', role=Role.ADMIN)
        cls.buyer = User.objects.create_user('labels-buyer', role=Role.PURCHASER, department='采购部')
        cls.customer = Customer.objects.create(name='标签测试客户', code='LABEL-CUSTOMER')

    def payload(self, **extra):
        return dict(customer=self.customer.name, supplier='示例供应商', product_name='导热硅胶片',
                    part_number='DEMO-LABEL-001', specification='300×400×2 mm', conductivity='1.5 W/(m·K)',
                    quantity='5', unit='PCS', production_date='2026-12-03', action='save') | extra

    def test_department_navigation_and_authorization(self):
        listing = reverse('engineering_label_list')
        editor = reverse('engineering_label_create')
        self.client.force_login(self.engineer)
        self.assertContains(self.client.get(reverse('department_workspace', args=['engineering'])), listing)
        self.assertContains(self.client.get(listing), '新建标签')
        self.assertContains(self.client.get(editor), '选择客户')
        self.client.force_login(self.buyer)
        self.assertNotContains(self.client.get(reverse('department_workspace', args=['procurement'])), listing)
        for route in (listing, editor, *(reverse(name, args=[1]) for name in (
                'engineering_label_print_image', 'engineering_label_print_pdf', *EXTRA_PRINT_ROUTES))):
            self.assertEqual(self.client.get(route).status_code, 403)
        for route in (editor, reverse('engineering_label_print', args=[1]), reverse('engineering_label_print_confirm', args=[1])):
            self.assertEqual(self.client.post(route, self.payload()).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(editor), '新建标签')

    def test_choices_use_active_archives_with_separate_scopes_and_allow_manual_override(self):
        product_cat = Category.objects.create(name='标签产品分类', kind=ItemKind.FINISHED)
        raw_cat = Category.objects.create(name='标签原料分类', kind=ItemKind.PURCHASED)
        for code, category, spec, value, active in (
            ('LABEL-S-01', product_cat, '400×100 mm', '2.5 W/(m·K)', True),
            ('LABEL-S-02', product_cat, '', '3 W/(m·K)', True),
            ('LABEL-R-01', raw_cat, '200×100 mm', '5 W/(m·K)', True),
            ('LABEL-X-01', product_cat, '停用规格', '9 W/(m·K)', False),
        ):
            Item.objects.create(code=code, category=category, kind=category.kind, name='同名导热片',
                                model_no='LG-1', size_spec=spec, thermal_conductivity=value, is_active=active,
                                unit='PCS', purchase_price=999)
        supplier = Supplier.objects.create(name='标签供应商', short_name='标供', code='LABEL-SUP', bank_info='私有字段')
        url = reverse('engineering_label_choices')
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(url, {'field': 'record'}).status_code, 403)
        self.client.force_login(self.engineer)

        def get(field, **params):
            return self.client.get(url, {'field': field, **params}).json()['options']

        self.assertEqual(get('customer', q=self.customer.code)[0]['value'], self.customer.name)
        self.assertEqual(get('supplier', q='标供'), [{'value': supplier.name, 'description': 'LABEL-SUP · 标供'}])
        self.assertEqual(get('product_name', q='同名'), [{'value': '同名导热片'}])
        self.assertEqual(get('conductivity', kind=ItemKind.PURCHASED), [{'value': '5 W/(m·K)'}])
        self.assertEqual({x['value'] for x in get('specification')}, {'400×100 mm', 'LG-1'})
        matched = get('record', q='同名')
        self.assertEqual([x['fill']['part_number'] for x in matched], ['LABEL-S-01', 'LABEL-S-02'])
        self.assertNotIn('purchase_price', matched[0]['fill'])
        manual = matched[0]['fill'] | {'customer': '临时客户', 'conductivity': '4 W/(m·K)'}
        self.assertEqual(self.client.post(reverse('engineering_label_create'), self.payload(**manual)).status_code, 302)
        self.assertEqual(EngineeringLabel.objects.get().conductivity, '4 W/(m·K)')
        self.assertEqual(Item.objects.get(code='LABEL-S-01').thermal_conductivity, '2.5 W/(m·K)')
        self.assertFalse(Customer.objects.filter(name='临时客户').exists())
        self.assertEqual(self.client.get(url, {'field': 'purchase_price'}).status_code, 400)

    def test_preview_save_print_and_immutable_picture(self):
        self.assertTrue(Path(settings.LABEL_FONT_PATH).is_file())
        self.client.force_login(self.engineer)
        editor = reverse('engineering_label_create')
        preview = self.client.post(editor, self.payload(action='preview'))
        self.assertContains(preview, 'data:image/png;base64,')
        self.assertFalse(EngineeringLabel.objects.exists())
        self.assertEqual(self.client.post(editor, self.payload()).status_code, 302)
        label = EngineeringLabel.objects.get()
        path = reverse('engineering_label_print', args=[label.pk])
        self.assertEqual(self.client.get(path).status_code, 405)
        detail = self.client.post(path)
        job = EngineeringLabelPrint.objects.get()
        self.assertRedirects(detail, reverse('engineering_label_print_detail', args=[job.pk]))
        self.assertEqual(set(job.snapshot), {key for key, _ in ROWS})
        self.assertEqual(job.snapshot['quantity'], '5 PCS')
        self.assertEqual(job.snapshot['production_date'], '2026.12.03')
        self.assertIsNone(job.confirmed_at)
        image_url = reverse('engineering_label_print_image', args=[job.pk])
        png = self.client.get(image_url).content
        with Image.open(BytesIO(png)) as img:
            self.assertEqual(img.size, (PIXELS, PIXELS))
            self.assertEqual(img.getpixel((0, 0)), (255, 255, 255))
            for index in range(8):
                self.assertLess(img.crop((30, 29 + index * 81, 211, 29 + (index + 1) * 81)).getextrema()[0][0], 250)
        pdf_url = reverse('engineering_label_print_pdf', args=[job.pk])
        pdf = self.client.get(pdf_url)
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertEqual(len(re.findall(rb'/Type\s*/Page\b', pdf.content)), 1)
        box = re.search(rb'/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]', pdf.content)
        self.assertIsNotNone(box)
        for dimension in box.groups():
            self.assertAlmostEqual(float(dimension) * 25.4 / 72, 60, places=5)
        edit = reverse('engineering_label_edit', args=[label.pk])
        self.assertEqual(self.client.post(edit, self.payload(part_number='CHANGED-01')).status_code, 302)
        self.assertEqual(self.client.get(image_url).content, png)
        self.assertEqual(self.client.get(pdf_url).status_code, 200)
        confirm = reverse('engineering_label_print_confirm', args=[job.pk])
        self.assertEqual(self.client.get(confirm).status_code, 405)
        self.assertEqual(self.client.post(confirm).status_code, 302)
        job.refresh_from_db()
        confirmed = job.confirmed_at
        self.assertIsNotNone(confirmed)
        self.assertEqual(job.confirmed_by, self.engineer)
        self.client.post(confirm)
        job.refresh_from_db()
        self.assertEqual(job.confirmed_at, confirmed)
        self.assertEqual(EngineeringLabelPrint.objects.count(), 1)
        history = self.client.get(reverse('engineering_label_list'), {'tab': 'history', 'q': 'DEMO-LABEL-001'})
        self.assertContains(history, 'DEMO-LABEL-001')
        self.assertContains(history, '已确认打印')
        record = TableOperationAudit.objects.get(table='工程标签', action='生成打印件')
        self.assertNotIn('image', record.changes)

    def test_single_label_history_details_and_reprint_create_separate_record(self):
        self.client.force_login(self.engineer)
        new = reverse('engineering_label_create')
        values = self.payload(supplier='历史单张供应商', specification='51×52×2 mm')
        self.assertEqual(self.client.post(new, values).status_code, 302)
        label = EngineeringLabel.objects.get(updated_by=self.engineer)
        self.assertEqual(self.client.post(reverse('engineering_label_print', args=[label.pk])).status_code, 302)
        original = label.prints.get()
        confirm = reverse('engineering_label_print_confirm', args=[original.pk])
        self.assertEqual(self.client.post(confirm).status_code, 302)
        edit = reverse('engineering_label_edit', args=[label.pk])
        self.assertEqual(self.client.post(edit, values | {'specification': '55×58×3 mm'}).status_code, 302)

        history = self.client.get(reverse('engineering_label_list'), {'tab': 'history', 'q': '51×52×2'})
        self.assertContains(history, '查看详情')
        self.assertContains(history, '51×52×2 mm')
        self.assertNotContains(history, '55×58×3 mm')
        detail = self.client.get(reverse('engineering_label_print_detail', args=[original.pk]))
        self.assertContains(detail, '60 × 60 mm · 1 张')
        self.assertContains(detail, '历史单张供应商')
        self.assertContains(detail, '5 PCS')
        self.assertContains(detail, '按原内容补打')
        self.assertNotContains(detail, '打开 PDF 打印')
        reprint = reverse('engineering_label_reprint', args=[original.pk])
        self.assertEqual(self.client.get(reprint).status_code, 405)
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.post(reprint).status_code, 403)
        self.client.force_login(self.engineer)
        result = self.client.post(reprint)
        copy = label.prints.exclude(pk=original.pk).get()
        self.assertRedirects(result, reverse('engineering_label_print_detail', args=[copy.pk]))
        self.assertEqual(bytes(copy.image), bytes(original.image))
        self.assertEqual(copy.snapshot, original.snapshot)
        original.refresh_from_db()
        self.assertIsNotNone(original.confirmed_at)
        self.assertIsNone(copy.confirmed_at)
        pdf = self.client.get(reverse('engineering_label_print_pdf', args=[copy.pk]))
        self.assertEqual(len(re.findall(rb'/Type\s*/Page\b', pdf.content)), 1)

    def test_overflow_rejected_with_inputs_preserved(self):
        self.client.force_login(self.engineer)
        response = self.client.post(reverse('engineering_label_create'), self.payload(specification='长' * 100))
        self.assertContains(response, '内容过长')
        self.assertContains(response, self.customer.name)
        self.assertFalse(EngineeringLabel.objects.exists())

    def test_browser_print_and_docx_share_the_record_without_confirming(self):
        label, job = self.saved_print('LABEL-WORD-A')
        original = bytes(job.image)
        detail_url = reverse('engineering_label_print_detail', args=[job.pk])
        direct_url, docx_url, doc_url = (reverse(name, args=[job.pk]) for name in EXTRA_PRINT_ROUTES)
        detail = self.client.get(detail_url)
        for url in (direct_url, docx_url, doc_url):
            self.assertContains(detail, f'href="{url}"')
        direct = self.client.get(direct_url)
        self.assertContains(direct, 'size: 60mm 60mm; margin: 0;')
        self.assertContains(direct, reverse('engineering_label_print_image', args=[job.pk]))
        self.assertNotContains(direct, '<aside')
        self.assertEqual(self.client.post(direct_url).status_code, 405)

        self.client.post(reverse('engineering_label_edit', args=[label.pk]), self.payload(part_number='LABEL-WORD-B'))
        result = self.client.get(docx_url)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result['Content-Type'], 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        self.assertEqual(result['Content-Disposition'], f'attachment; filename="label-{job.pk}-60x60.docx"')
        self.assertIn('no-store', result['Cache-Control'])
        with ZipFile(BytesIO(result.content)) as archive:
            self.assertEqual([name for name in archive.namelist() if name.startswith('word/media/')], ['word/media/image1.png'])
            self.assertEqual(archive.read('word/media/image1.png'), original)
        document = Document(BytesIO(result.content))
        self.assertEqual(len(document.paragraphs), 1)
        self.assertEqual(len(document.sections), 1)
        section = document.sections[0]
        self.assertAlmostEqual(section.page_width.mm, 60, places=1)
        self.assertAlmostEqual(section.page_height.mm, 60, places=1)
        anchor, = document.element.xpath('.//wp:anchor')
        extent, = anchor.xpath('./wp:extent')
        self.assertEqual((extent.get('cx'), extent.get('cy')), ('2160000', '2160000'))

        with patch('inventory.views_engineering_labels.word.print_doc', side_effect=LabelWordUnavailable('no Writer')) as convert:
            self.assertEqual(self.client.head(doc_url).status_code, 200)
            convert.assert_not_called()
            with self.assertLogs('inventory.views_engineering_labels', 'WARNING'):
                self.assertContains(self.client.get(doc_url), '暂时无法导出', status_code=503)
            convert.assert_called_once_with(original)
        job.refresh_from_db()
        self.assertIsNone(job.confirmed_at)
        self.assertEqual(EngineeringLabelPrint.objects.count(), 1)
        self.client.post(reverse('engineering_label_print_confirm', args=[job.pk]))
        self.assertRedirects(self.client.get(direct_url), detail_url)

    @skipUnless(Path('/usr/lib/libreoffice/program/libswlo.so').is_file() and Path(WRITER).is_file(),
                'LibreOffice Writer is required to generate a binary .doc')
    def test_legacy_word_download_is_a_real_binary_document(self):
        _, job = self.saved_print('LABEL-WORD-LEGACY')
        response = self.client.get(reverse('engineering_label_print_doc', args=[job.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/msword')
        self.assertEqual(response['Content-Disposition'], f'attachment; filename="label-{job.pk}-60x60.doc"')
        self.assertTrue(response.content.startswith(DOC_MAGIC))
        job.refresh_from_db()
        self.assertIsNone(job.confirmed_at)

    def saved_print(self, part_number):
        self.client.force_login(self.engineer)
        result = self.client.post(reverse('engineering_label_create'), self.payload(part_number=part_number))
        self.assertEqual(result.status_code, 302)
        label = EngineeringLabel.objects.get(part_number=part_number, updated_by=self.engineer)
        self.assertEqual(self.client.post(reverse('engineering_label_print', args=[label.pk])).status_code, 302)
        return label, label.prints.get()

    def test_admin_can_delete_label_without_losing_pictures_or_reprint(self):
        label, original = self.saved_print('REMOVE-LABEL-A')
        self.assertEqual(self.client.post(reverse('engineering_label_print', args=[label.pk])).status_code, 302)
        route = reverse('engineering_label_delete', args=[label.pk])
        self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.client.post(route).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('engineering_label_edit', args=[label.pk])), '删除标签')
        self.assertContains(self.client.get(route), '保留它的 2 条打印记录')
        self.assertTrue(EngineeringLabel.objects.filter(pk=label.pk).exists())
        removed = self.client.post(route, follow=True)
        self.assertEqual(removed.redirect_chain, [(reverse('engineering_label_list'), 302)])
        self.assertContains(removed, '标签已删除，已有打印记录保留。')
        for attempt in (self.client.get, self.client.post):
            stale = attempt(route, follow=True)
            self.assertEqual(stale.redirect_chain, removed.redirect_chain)
            self.assertContains(stale, '该标签已删除或不存在。')
        self.assertFalse(EngineeringLabel.objects.filter(pk=label.pk).exists())
        original.refresh_from_db()
        self.assertIsNone(original.label_id)
        picture = self.client.get(reverse('engineering_label_print_image', args=[original.pk]))
        self.assertEqual(picture.content, bytes(original.image))
        result = self.client.post(reverse('engineering_label_reprint', args=[original.pk]), follow=True)
        self.assertContains(result, 'REMOVE-LABEL-A')
        self.assertEqual(TableOperationAudit.objects.filter(actor=self.admin.username, action='删除标签',
                                                           object_id=str(label.pk)).count(), 1)

    def test_admin_can_delete_one_print_without_deleting_label_or_other_records(self):
        label, original = self.saved_print('REMOVE-PRINT-A')
        self.assertEqual(self.client.post(reverse('engineering_label_print', args=[label.pk])).status_code, 302)
        route = reverse('engineering_label_print_delete', args=[original.pk])
        self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.client.post(route).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(route), '仅删除这条打印记录及其图片')
        self.assertTrue(label.prints.filter(pk=original.pk).exists())
        removed = self.client.post(route, follow=True)
        self.assertEqual(removed.redirect_chain, [(reverse('engineering_label_list') + '?tab=history', 302)])
        self.assertContains(removed, '打印记录已删除。')
        for attempt in (self.client.get, self.client.post):
            stale = attempt(route, follow=True)
            self.assertEqual(stale.redirect_chain, removed.redirect_chain)
            self.assertContains(stale, '该打印记录已删除或不存在。')
        self.assertTrue(EngineeringLabel.objects.filter(pk=label.pk).exists())
        self.assertEqual(label.prints.count(), 1)
        for target in ('engineering_label_print_detail', 'engineering_label_print_image', 'engineering_label_print_pdf',
                       *EXTRA_PRINT_ROUTES):
            self.assertEqual(self.client.get(reverse(target, args=[original.pk])).status_code, 404)
        self.assertEqual(TableOperationAudit.objects.filter(actor=self.admin.username, action='删除打印记录',
                                                           object_id=str(original.pk)).count(), 1)

    def test_admin_can_correct_record_with_original_image_and_confirmation_unchanged(self):
        label, job = self.saved_print('CORRECT-PRINT-A')
        route = reverse('engineering_label_print_correct', args=[job.pk])
        self.assertEqual(self.client.post(reverse('engineering_label_print_confirm', args=[job.pk])).status_code, 302)
        job.refresh_from_db()
        old_image, old_snapshot, confirmed = bytes(job.image), job.snapshot, job.confirmed_at
        self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.client.post(route, self.payload()).status_code, 403)
        self.client.force_login(self.admin)
        edit = self.client.get(route)
        self.assertContains(edit, '原打印图片')
        self.assertEqual(edit.context['form'].initial['part_number'], 'CORRECT-PRINT-A')
        self.assertEqual(edit.context['form'].initial['unit'], 'PCS')
        fix = self.payload(part_number='CORRECTED-PRINT-A', conductivity='', quantity='2', unit='片')
        invalid = self.client.post(route, fix)
        self.assertContains(invalid, 'CORRECTED-PRINT-A')
        self.assertIn('correction_reason', invalid.context['form'].errors)
        result = self.client.post(route, fix | {'correction_reason': '更正料号和数量'}, follow=True)
        self.assertContains(result, 'CORRECT-PRINT-A → CORRECTED-PRINT-A')
        job.refresh_from_db()
        label.refresh_from_db()
        self.assertEqual(job.correction['quantity'], '2 片')
        self.assertEqual(job.correction['conductivity'], '')
        self.assertEqual(job.corrected_by, self.admin)
        self.assertEqual(job.snapshot, old_snapshot)
        self.assertEqual(bytes(job.image), old_image)
        self.assertEqual(job.confirmed_at, confirmed)
        self.assertEqual(label.part_number, 'CORRECT-PRINT-A')
        history = self.client.get(reverse('engineering_label_list'), {'tab': 'history', 'q': 'CORRECTED-PRINT-A'})
        self.assertContains(history, '已更正')
        self.assertContains(history, 'CORRECTED-PRINT-A')
        self.assertTrue(TableOperationAudit.objects.filter(actor=self.admin.username, action='更正打印记录',
                                                          object_id=str(job.pk)).exists())
