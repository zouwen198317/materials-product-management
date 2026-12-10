from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from inventory.models import TableOperationAudit

from .models import ImprovementSuggestion, Role, SuggestionAttachment, User


class ImprovementSuggestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.viewer = User.objects.create_user(username='suggestion-viewer', role=Role.VIEWER)
        cls.other = User.objects.create_user(username='suggestion-other', role=Role.ENGINEER)
        cls.admin = User.objects.create_user(username='suggestion-admin', role=Role.ADMIN, is_staff=True)

    def setUp(self):
        self.url = reverse('suggestions')
        self.delete_url = reverse('suggestion_delete')

    def create_suggestion(self, author, content):
        return ImprovementSuggestion.objects.create(author=author, author_name=author.username, content=content)

    def test_authentication_required_for_read_write_and_handling(self):
        entry = self.create_suggestion(self.other, '测试留言')
        for response in (self.client.get(self.url), self.client.post(self.url, {'content': '不允许匿名'}),
                         self.client.post(reverse('suggestion_resolve', args=[entry.pk]), {'action': 'handle'})):
            self.assertEqual(response.status_code, 302)
            self.assertIn('next=', response.url)
        self.assertEqual(ImprovementSuggestion.objects.count(), 1)

    def test_departmentless_viewer_can_find_submit_and_view_only_own(self):
        self.create_suggestion(self.other, '其他人的问题，不得泄露')
        self.client.force_login(self.viewer)
        workspace = self.client.get(reverse('workspace_home'))
        self.assertContains(workspace, f'href="{self.url}"', count=1)
        self.assertLess(workspace.content.index(b'</nav>'), workspace.content.index(f'href="{self.url}"'.encode()))
        self.assertLess(workspace.content.index(f'href="{self.url}"'.encode()), workspace.content.index(b'class="logout-form'))
        response = self.client.post(self.url, {
            'content': '设备有问题\n<script>alert(1)</script>', 'author': self.other.pk,
            'author_name': self.admin.username, 'handled_at': '2026-11-30', 'resolution': '伪造状态',
        }, follow=True)
        self.assertContains(response, '留言已提交。')
        self.assertContains(response, '<span class="badge adjust">未处理</span>', html=True)
        self.assertContains(response, '设备有问题\n&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotContains(response, '其他人的问题，不得泄露')
        self.assertNotContains(response, '标记已处理')
        entry = ImprovementSuggestion.objects.get(author=self.viewer)
        self.assertEqual(entry.author_name, self.viewer.username)
        self.assertIsNone(entry.handled_at)
        self.assertEqual(entry.resolution, '')
        create_log = TableOperationAudit.objects.get(table='accounts.ImprovementSuggestion', action='新增',
                                                     object_id=str(entry.pk))
        self.assertEqual(create_log.actor, self.viewer.username)

    def test_admin_sidebar_places_suggestions_between_department_links_and_admin(self):
        self.client.force_login(self.admin)
        suggestion_link = f'href="{self.url}"'.encode()
        admin_link = f'href="{reverse("admin:index")}"'.encode()
        for url in (reverse('workspace_home'), reverse('all_modules'),
                    reverse('department_workspace', args=['production']), self.url):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                content = response.content.split(b'<aside class="sidebar">', 1)[1].split(b'</aside>', 1)[0]
                self.assertLess(content.index(b'</nav>'), content.index(suggestion_link))
                self.assertEqual(content.count(suggestion_link), 1)
                self.assertLess(content.index(suggestion_link), content.index(admin_link))

    def test_validation_retains_text_and_rejects_blank_or_too_long(self):
        self.client.force_login(self.viewer)
        self.assertContains(self.client.post(self.url, {'content': '  '}), '请填写问题留言。')
        long_text = '问题' * 25000 + '尾'
        response = self.client.post(self.url, {'content': long_text})
        self.assertContains(response, '问题留言最多 50000 字。')
        self.assertContains(response, long_text)
        self.assertFalse(ImprovementSuggestion.objects.exists())

    def test_accepts_exactly_fifty_thousand_characters_and_normalizes_browser_newlines(self):
        self.client.force_login(self.viewer)
        body = '汉𠀀\n' * 16666 + '结尾'
        self.assertEqual(len(body), 50000)
        response = self.client.post(self.url, {'content': body.replace('\n', '\r\n')}, follow=True)
        self.assertContains(response, '留言已提交。')
        self.assertContains(response, '<details class="entry-body">')
        self.assertContains(response, body)
        self.assertEqual(ImprovementSuggestion.objects.get().content, body)

    def test_multiple_attachments_download_for_author_and_admin_only(self):
        self.client.force_login(self.viewer)
        with TemporaryDirectory() as folder, self.settings(SUGGESTION_ATTACHMENT_ROOT=folder):
            response = self.client.post(self.url, {'content': '带图片和文件', 'attachments': [
                SimpleUploadedFile('现场.jpg', b'photo bytes', 'image/jpeg'),
                SimpleUploadedFile('说明.PDF', b'%PDF-test', 'application/pdf'),
            ]}, follow=True)
            self.assertContains(response, 'enctype="multipart/form-data"')
            attachments = list(SuggestionAttachment.objects.all())
            self.assertEqual([row.original_name for row in attachments], ['现场.jpg', '说明.PDF'])
            attachment = attachments[1]
            download = reverse('suggestion_attachment_download', args=[attachment.pk])
            self.assertContains(response, f'href="{download}"')
            self.assertIn(folder, attachment.file.path)
            self.assertNotIn('说明.PDF', attachment.file.name)
            with self.assertRaises(ValueError):
                attachment.file.url
            response = self.client.get(download)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response['Content-Disposition'].startswith('attachment;'))
            self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(b''.join(response.streaming_content), b'%PDF-test')
            self.assertEqual(self.client.get('/media/' + attachment.file.name).status_code, 404)
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(download).status_code, 404)
            self.client.force_login(self.admin)
            response = self.client.get(download)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b''.join(response.streaming_content), b'%PDF-test')
            self.client.logout()
            self.assertEqual(self.client.get(download).status_code, 302)

    def test_rejects_invalid_attachment_without_saving_any_part(self):
        self.client.force_login(self.viewer)
        with TemporaryDirectory() as folder, self.settings(SUGGESTION_ATTACHMENT_ROOT=folder), \
                patch('accounts.views_suggestions.ATTACHMENT_MB', 1):
            for uploads, error in (
                ([SimpleUploadedFile(f'{i}.txt', b'a') for i in range(6)], '最多上传 5 个附件'),
                ([SimpleUploadedFile('good.png', b'a'), SimpleUploadedFile('other.html', b'x')], '文件格式不支持'),
                ([SimpleUploadedFile('large.pdf', b'x' * (1024 * 1024 + 1))], '超过 1 MB'),
                ([SimpleUploadedFile('empty.pdf', b'')], '不能上传空文件'),
            ):
                with self.subTest(error=error):
                    response = self.client.post(self.url, {'content': '保留原留言文字', 'attachments': uploads})
                    self.assertContains(response, error)
                    self.assertContains(response, '保留原留言文字')
            self.assertFalse(ImprovementSuggestion.objects.exists())
            self.assertFalse(SuggestionAttachment.objects.exists())
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_rolled_back_upload_cleans_its_saved_file(self):
        self.client.force_login(self.viewer)
        with TemporaryDirectory() as folder, self.settings(SUGGESTION_ATTACHMENT_ROOT=folder), \
                patch.object(SuggestionAttachment, 'save', side_effect=DatabaseError('simulated failure')), \
                self.assertLogs('accounts.views_suggestions', level='ERROR'):
            response = self.client.post(self.url, {'content': '请保留这段内容', 'attachments': [
                SimpleUploadedFile('failure.txt', b'file bytes'),
            ]})
            self.assertContains(response, '留言未保存')
            self.assertContains(response, '请保留这段内容')
            self.assertFalse(ImprovementSuggestion.objects.exists())
            self.assertFalse(any(path.is_file() for path in Path(folder).rglob('*')))

    def test_deleting_entry_removes_attachment_after_commit_but_not_on_rollback(self):
        self.client.force_login(self.viewer)
        with TemporaryDirectory() as folder, self.settings(SUGGESTION_ATTACHMENT_ROOT=folder):
            self.client.post(self.url, {'content': '准备删除', 'attachments': [SimpleUploadedFile('说明.txt', b'abc')]})
            entry = ImprovementSuggestion.objects.get()
            pk = entry.pk
            attachment = entry.attachments.get()
            file = Path(attachment.file.path)
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    ImprovementSuggestion.objects.filter(pk=pk).delete()
                    transaction.set_rollback(True)
            self.assertTrue(file.is_file())
            self.assertTrue(SuggestionAttachment.objects.filter(pk=attachment.pk).exists())
            self.client.force_login(self.admin)
            preview = self.client.post(self.delete_url, {'single': pk})
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(self.delete_url, {'confirmation_token': preview.context['confirmation_token']})
            self.assertFalse(file.exists())
            self.assertFalse(SuggestionAttachment.objects.filter(pk=attachment.pk).exists())

    def test_only_admin_can_handle_and_only_via_post_with_csrf(self):
        entry = self.create_suggestion(self.viewer, '待处理的问题')
        url = reverse('suggestion_resolve', args=[entry.pk])
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(url, {'action': 'handle'}).status_code, 403)
        admin_client = Client(enforce_csrf_checks=True)
        admin_client.force_login(self.admin)
        self.assertEqual(admin_client.get(url).status_code, 405)
        self.assertEqual(admin_client.post(url, {'action': 'handle'}).status_code, 403)
        entry.refresh_from_db()
        self.assertIsNone(entry.handled_at)

    def test_admin_can_handle_filter_and_reopen_with_audit(self):
        entry = self.create_suggestion(self.viewer, '待处理的设备问题')
        self.create_suggestion(self.other, '保持未处理')
        url = reverse('suggestion_resolve', args=[entry.pk])
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('admin:index')), '改善建议', count=1)
        self.assertContains(self.client.get(self.url), '待处理的设备问题')
        too_long = '说明' * 501
        response = self.client.post(url, {'action': 'handle', 'resolution': too_long})
        self.assertContains(response, '处理说明最多 1000 字。')
        self.assertContains(response, too_long)
        self.assertContains(response, '<details open>')
        response = self.client.post(url, {'action': 'handle', 'resolution': '已恢复运行'}, follow=True)
        self.assertContains(response, '已标记为已处理。')
        self.assertContains(response, '已恢复运行')
        entry.refresh_from_db()
        self.assertIsNotNone(entry.handled_at)
        self.assertEqual(entry.handler_name, self.admin.username)
        log = TableOperationAudit.objects.get(table='accounts.ImprovementSuggestion', action='修改',
                                             object_id=str(entry.pk))
        self.assertEqual(log.actor, self.admin.username)
        self.assertIn('标记改善建议已处理', log.details['summary'])
        self.assertEqual(log.submitted, {})
        handled = self.client.get(self.url, {'status': 'handled'})
        self.assertContains(handled, '待处理的设备问题')
        self.assertNotContains(handled, '保持未处理')
        pending = self.client.get(self.url, {'status': 'pending'})
        self.assertContains(pending, '保持未处理')
        self.assertNotContains(pending, '待处理的设备问题')
        self.client.force_login(self.viewer)
        self.assertContains(self.client.get(self.url), '已恢复运行')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {'action': 'reopen'}).status_code, 302)
        entry.refresh_from_db()
        self.assertIsNone(entry.handled_at)
        self.assertEqual(entry.handler_name, '')
        self.assertEqual(entry.resolution, '')

    def test_admin_can_mark_handled_directly_without_resolution(self):
        entry = self.create_suggestion(self.viewer, '可直接处理的留言')
        url = reverse('suggestion_resolve', args=[entry.pk])
        self.client.force_login(self.admin)
        pending = self.client.get(self.url, {'status': 'pending'})
        self.assertContains(pending, f'<form class="quick-handle" method="post" action="{url}?status=pending&amp;page=1">')
        self.assertContains(pending, '<summary>填写处理说明</summary>')
        response = self.client.post(url + '?status=pending&page=1', {'action': 'handle'}, follow=True)
        self.assertContains(response, '已标记为已处理。')
        self.assertNotContains(response, entry.content)
        entry.refresh_from_db()
        self.assertIsNotNone(entry.handled_at)
        self.assertEqual(entry.handler_name, self.admin.username)
        self.assertEqual(entry.resolution, '')
        handled = self.client.get(self.url, {'status': 'handled'})
        self.assertContains(handled, '<span class="badge ok">已处理</span>', html=True)
        self.assertNotContains(handled, 'class="quick-handle"')
        self.assertContains(handled, '重新打开')
        self.assertTrue(TableOperationAudit.objects.filter(
            table='accounts.ImprovementSuggestion', action='修改', actor=self.admin.username,
            object_id=str(entry.pk), submitted={},
        ).exists())

    def test_latest_first_and_paginates_for_matching_status(self):
        ImprovementSuggestion.objects.bulk_create([
            ImprovementSuggestion(author=self.viewer, author_name=self.viewer.username, content=f'记录 {i}')
            for i in range(21)
        ])
        self.client.force_login(self.viewer)
        first = self.client.get(self.url, {'status': 'pending'})
        self.assertEqual(len(first.context['page'].object_list), 20)
        self.assertEqual(first.context['page'].object_list[0].content, '记录 20')
        self.assertContains(first, '?status=pending&amp;page=2')
        second = self.client.get(self.url, {'status': 'pending', 'page': 2})
        self.assertEqual([entry.content for entry in second.context['page']], ['记录 0'])

    def test_admin_sees_delete_controls_and_single_delete_is_confirmed_and_audited(self):
        entry = self.create_suggestion(self.viewer, '要删除的留言')
        other = self.create_suggestion(self.other, '保留的留言')
        self.client.force_login(self.admin)
        listing = self.client.get(self.url)
        self.assertContains(listing, '全选本页')
        self.assertContains(listing, '删除全部筛选结果（2 条）')
        self.assertContains(listing, f'aria-label="删除留言 {entry.pk}"')
        preview = self.client.post(self.delete_url, {'single': entry.pk, 'ids': [other.pk]})
        self.assertContains(preview, '范围：单条留言')
        self.assertContains(preview, '<strong>1 条</strong>')
        self.assertContains(preview, entry.content)
        self.assertEqual(ImprovementSuggestion.objects.count(), 2)
        done = self.client.post(self.delete_url, {'confirmation_token': preview.context['confirmation_token']}, follow=True)
        self.assertContains(done, '已删除 1 条留言。')
        self.assertEqual(list(ImprovementSuggestion.objects.values_list('pk', flat=True)), [other.pk])
        event = TableOperationAudit.objects.get(table='accounts.ImprovementSuggestion', action='删除', object_id=str(entry.pk))
        self.assertEqual(event.actor, self.admin.username)
        self.assertIn('删除改善建议', event.details['summary'])
        self.assertEqual(event.submitted, {})

    def test_delete_requires_admin_post_and_csrf_for_preview_and_confirmation(self):
        entry = self.create_suggestion(self.viewer, '我的留言')
        self.assertEqual(self.client.post(self.delete_url, {'single': entry.pk}).status_code, 302)
        self.client.force_login(self.admin)
        token = self.client.post(self.delete_url, {'single': entry.pk}).context['confirmation_token']
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.get(self.delete_url).status_code, 405)
        self.assertEqual(client.post(self.delete_url, {'single': entry.pk}).status_code, 403)
        self.assertEqual(client.post(self.delete_url, {'confirmation_token': token}).status_code, 403)
        self.client.force_login(self.viewer)
        self.assertNotContains(self.client.get(self.url), 'suggestion-delete')
        self.assertEqual(self.client.post(self.delete_url, {'single': entry.pk}).status_code, 403)
        self.assertEqual(self.client.post(self.delete_url, {'confirmation_token': token}).status_code, 403)
        self.assertTrue(ImprovementSuggestion.objects.filter(pk=entry.pk).exists())

    def test_admin_can_delete_current_page_only(self):
        for i in range(21):
            self.create_suggestion(self.viewer, f'记录 {i}')
        self.client.force_login(self.admin)
        page = self.client.get(self.url).context['page']
        page_ids = [entry.pk for entry in page]
        last_pk = ImprovementSuggestion.objects.order_by('pk').first().pk
        invalid = self.client.post(self.delete_url, {'scope': 'selected', 'ids': [last_pk]}, follow=True)
        self.assertContains(invalid, '本页留言已变化')
        preview = self.client.post(self.delete_url, {'scope': 'selected', 'ids': page_ids})
        self.assertContains(preview, '本页勾选的留言')
        self.assertContains(preview, '<strong>20 条</strong>')
        self.client.post(self.delete_url, {'confirmation_token': preview.context['confirmation_token']})
        self.assertEqual(list(ImprovementSuggestion.objects.values_list('pk', flat=True)), [last_pk])

    def test_filtered_delete_includes_other_pages_but_never_other_statuses(self):
        pending = self.create_suggestion(self.viewer, '仍未处理')
        self.create_suggestion(self.other, '仍未处理的第二条')
        ImprovementSuggestion.objects.bulk_create([
            ImprovementSuggestion(author=self.viewer, author_name=self.viewer.username, content=f'留存记录 {i}',
                                  handled_at=timezone.now()) for i in range(21)
        ])
        self.client.force_login(self.admin)
        preview = self.client.post(self.delete_url + '?status=handled&page=2', {'scope': 'filtered'})
        self.assertContains(preview, '当前筛选「已处理」的全部留言（含其他页）')
        self.assertContains(preview, '<strong>21 条</strong>')
        result = self.client.post(self.delete_url + '?status=all&page=2', {
            'confirmation_token': preview.context['confirmation_token'],
        })
        self.assertRedirects(result, self.url + '?status=handled&page=2')
        self.assertFalse(ImprovementSuggestion.objects.filter(handled_at__isnull=False).exists())
        self.assertEqual(ImprovementSuggestion.objects.count(), 2)
        self.assertTrue(ImprovementSuggestion.objects.filter(pk=pending.pk).exists())

    def test_filtered_confirmation_rejects_changed_targets_even_if_count_is_same(self):
        first = self.create_suggestion(self.viewer, '之前未处理')
        second = self.create_suggestion(self.other, '之前已处理')
        ImprovementSuggestion.objects.filter(pk=second.pk).update(handled_at=timezone.now())
        self.client.force_login(self.admin)
        delete_url = self.delete_url + '?status=pending'
        preview = self.client.post(delete_url, {'scope': 'filtered'})
        token = preview.context['confirmation_token']
        ImprovementSuggestion.objects.filter(pk=first.pk).update(handled_at=timezone.now())
        ImprovementSuggestion.objects.filter(pk=second.pk).update(handled_at=None)
        result = self.client.post(delete_url, {'confirmation_token': token}, follow=True)
        self.assertContains(result, '没有删除任何记录')
        self.assertEqual(ImprovementSuggestion.objects.count(), 2)

    def test_confirmation_rejects_invalid_token_and_different_admin(self):
        entry = self.create_suggestion(self.viewer, '不能误删')
        self.client.force_login(self.admin)
        preview = self.client.post(self.delete_url, {'single': entry.pk})
        token = preview.context['confirmation_token']
        invalid = self.client.post(self.delete_url, {'confirmation_token': token + 'invalid'}, follow=True)
        self.assertContains(invalid, '删除确认已失效')
        another_admin = User.objects.create_user(username='another-admin', role=Role.ADMIN)
        self.client.force_login(another_admin)
        self.assertEqual(self.client.post(self.delete_url, {'confirmation_token': token}).status_code, 403)
        self.assertTrue(ImprovementSuggestion.objects.filter(pk=entry.pk).exists())
