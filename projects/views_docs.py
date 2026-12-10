"""项目文档管理 —— 从客户需求到签收的全流程资料归档

每个档案按 7 个阶段归档资料，页面会提示「哪些已有、哪些还缺」：
  ① 客户需求 → ② 研发立项 → ③ 研发过程 → ④ 测试验证
  → ⑤ 检验 → ⑥ 出货发货 → ⑦ 客户签收

权限：
  · 查看/上传：登录用户都能（内部资料，研发、测试、质检都要上传）
  · 删除：只有管理员（和全站删除策略一致）
"""
import os

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import (
    DOC_TYPE_STAGE, DocStage, DocType, Project, ProjectDocument,
)

CUSTOMER_PRICE_DOCS = (DocType.SALES_CONTRACT, DocType.DELIVERY_NOTE, DocType.SIGNED_RECEIPT)


class DocumentUploadForm(forms.ModelForm):
    class Meta:
        model = ProjectDocument
        fields = ('doc_type', 'title', 'file', 'version', 'note')
        labels = {
            'doc_type': '文档类型', 'title': '文档标题',
            'file': '选择文件', 'version': '版本', 'note': '说明',
        }
        widgets = {
            'title': forms.TextInput(attrs={'placeholder': '留空则用文件名'}),
            'note': forms.TextInput(attrs={'placeholder': '选填，如「客户 11 月确认版」'}),
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if user.is_factory_purchase_only:
            self.fields['doc_type'].choices = [
                choice for choice in self.fields['doc_type'].choices if choice[0] not in CUSTOMER_PRICE_DOCS]
        self.fields['title'].required = False
        self.fields['version'].required = False
        self.fields['note'].required = False
        self.fields['file'].required = True
        self.fields['file'].help_text = '单个文件建议不超过 50MB；支持 PDF、Word、Excel、图片、压缩包等'
        self.fields['doc_type'].help_text = '选好类型后会自动归到对应阶段'

    def clean_file(self):
        f = self.cleaned_data.get('file')
        if f and f.size > 50 * 1024 * 1024:
            raise forms.ValidationError('文件超过 50MB，请压缩后再传')
        return f


def _stage_checklist(project, user):
    """
    生成阶段清单：每个阶段有哪些文档类型、传了没有。

    返回 [{'stage': ..., 'label': ..., 'items': [{'type':..,'label':..,'docs':[..]}]}]
    模板据此渲染「已上传 / 还缺」的提示。
    """
    queryset = project.documents.select_related('uploaded_by').order_by('-uploaded_at')
    if user.is_factory_purchase_only:
        queryset = queryset.exclude(doc_type__in=CUSTOMER_PRICE_DOCS)
    docs = list(queryset)
    by_type = {}
    for d in docs:
        by_type.setdefault(d.doc_type, []).append(d)

    checklist = []
    for stage in DocStage:
        items = []
        for dt in DocType:
            if user.is_factory_purchase_only and dt in CUSTOMER_PRICE_DOCS:
                continue
            if DOC_TYPE_STAGE.get(dt) != stage:
                continue
            items.append({
                'type': dt.value,
                'label': dt.label,
                'docs': by_type.get(dt.value, []),
            })
        if items:
            done = sum(1 for i in items if i['docs'])
            checklist.append({
                'stage': stage.value,
                'label': stage.label,
                'items': items,
                'done': done,
                'total': len(items),
                'missing': [i['label'] for i in items if not i['docs']],
            })
    return checklist, docs


@login_required
def document_list(request, pk):
    """档案的全部文档 + 上传入口 + 缺失提示"""
    project = get_object_or_404(Project, pk=pk)
    checklist, docs = _stage_checklist(project, request.user)
    form = DocumentUploadForm(user=request.user)

    missing_total = sum(len(c['missing']) for c in checklist)
    done_total = sum(c['done'] for c in checklist)
    type_total = sum(c['total'] for c in checklist)

    return render(request, 'inventory/projects/documents.html', {
        'project': project,
        'checklist': checklist,
        'documents': docs,
        'form': form,
        'missing_total': missing_total,
        'done_total': done_total,
        'type_total': type_total,
    })


@login_required
def document_upload(request, pk):
    """上传一份文档"""
    project = get_object_or_404(Project, pk=pk)
    if request.method != 'POST':
        return redirect('project_documents', pk=project.pk)

    form = DocumentUploadForm(request.POST, request.FILES, user=request.user)
    if form.is_valid():
        doc = form.save(commit=False)
        doc.project = project
        doc.uploaded_by = request.user
        doc.save()
        messages.success(
            request,
            f'已上传「{doc.get_doc_type_display()}」：{doc.display_title}')
        return redirect('project_documents', pk=project.pk)

    checklist, docs = _stage_checklist(project, request.user)
    messages.error(request, '上传失败，请检查下面的提示')
    return render(request, 'inventory/projects/documents.html', {
        'project': project,
        'checklist': checklist,
        'documents': docs,
        'form': form,
        'missing_total': sum(len(c['missing']) for c in checklist),
        'done_total': sum(c['done'] for c in checklist),
        'type_total': sum(c['total'] for c in checklist),
    })


@login_required
@require_POST
def document_delete(request, pk):
    """删除一份文档 —— 只有管理员"""
    doc = get_object_or_404(ProjectDocument.objects.select_related('project'), pk=pk)
    project = doc.project
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除文档')
        return redirect('project_documents', pk=project.pk)

    label = f'{doc.get_doc_type_display()}：{doc.display_title}'
    # 先删文件，再删记录（文件删不掉也不影响记录清理）
    try:
        doc.file.delete(save=False)
    except OSError:
        pass
    doc.delete()
    messages.success(request, f'已删除文档「{label}」')
    return redirect('project_documents', pk=project.pk)


@login_required
def document_download(request, pk):
    """
    下载文档 —— 走视图而不是直接暴露 media 路径。

    这样能做登录校验，文件路径也不会直接暴露在页面上。
    """
    doc = get_object_or_404(ProjectDocument.objects.select_related('project'), pk=pk)
    if request.user.is_factory_purchase_only and doc.doc_type in CUSTOMER_PRICE_DOCS:
        raise PermissionDenied('客户合同、发货和签收文档不向采购角色开放')
    if not doc.file:
        raise Http404('文件不存在')
    try:
        fh = doc.file.open('rb')
    except (OSError, ValueError):
        raise Http404('文件已丢失，请联系管理员')

    filename = os.path.basename(doc.file.name)
    # 中文文件名按 RFC 5987 编码，避免浏览器乱码
    from urllib.parse import quote
    resp = FileResponse(fh, as_attachment=True, filename=filename)
    resp['Content-Disposition'] = (
        f"attachment; filename*=UTF-8''{quote(filename)}")
    return resp
