from pathlib import PurePosixPath
from urllib.parse import urlencode
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from accounts.departments import workspace_departments_for_user
from accounts.internal_messages import publish
from accounts.models import InternalMessage, InternalMessageKind, Role

from .models import EngineeringTestRequest as TestRequest, Item, ItemKind, Supplier
from .table_services import audit
from .views import _today


LISTS = {
    'production': ('production_test_requests', '生产送检申请'),
    'procurement': ('procurement_test_requests', '材料承认申请'),
    'engineering': ('engineering_test_requests', '工程送检待办'),
}
DATE_INPUT = forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'})
SOURCE = 'engineering_test'


def _require_site():
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        raise Http404


def _can_access(user, department):
    return user.is_admin_role or department in workspace_departments_for_user(user)


def _can_act(user, department):
    return _can_access(user, department) and (user.role != Role.VIEWER or user.is_admin_role)


def visible_test_requests(user):
    qs = TestRequest.objects.all()
    if _can_access(user, 'engineering'):
        return qs
    return qs.filter(department__in=workspace_departments_for_user(user))


class ItemChoice(forms.ModelChoiceField):
    def label_from_instance(self, item):
        return ' · '.join(filter(None, ('成品' if item.kind == ItemKind.FINISHED else '原料',
                                        item.code, item.name, item.model_no)))


class ApplicationForm(forms.Form):
    key = forms.UUIDField(widget=forms.HiddenInput)
    item = ItemChoice(label='送检产品或原料', queryset=Item.objects.none())
    supplier = forms.ModelChoiceField(label='供应商', queryset=Supplier.objects.none())
    batch = forms.CharField(label='样品 / 批次编号', max_length=120, required=False)
    due_date = forms.DateField(label='期望完成日期', required=False, widget=DATE_INPUT)
    requirements = forms.CharField(label='测试项目、要求及判定标准', max_length=5000, widget=forms.Textarea(attrs={'rows': 5}))

    def __init__(self, *args, department, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['key'].initial = uuid4
        selected = Item.objects.filter(is_active=True)
        if department == TestRequest.Department.PROCUREMENT:
            selected = selected.filter(kind=ItemKind.PURCHASED)
            self.fields['item'].label = '送检原料'
            self.fields['supplier'].queryset = Supplier.objects.filter(is_active=True).order_by('name')
        else:
            self.fields.pop('supplier')
        self.fields['item'].queryset = selected.order_by('kind', 'code')


class ReportForm(forms.Form):
    result = forms.ChoiceField(label='测试结论', choices=[('', '请选择'), *TestRequest.Result.choices])
    result_note = forms.CharField(label='结论说明', max_length=5000, widget=forms.Textarea(attrs={'rows': 4}))
    report = forms.FileField(label='报告附件', max_length=255)

    def clean_report(self):
        upload = self.cleaned_data['report']
        if not 0 < upload.size <= 25 * 1024 * 1024:
            raise forms.ValidationError('请选择非空报告文件，单个文件最多 25 MB。')
        return upload


class ReturnForm(forms.Form):
    reason = forms.CharField(label='退回原因', max_length=500, widget=forms.Textarea(attrs={'rows': 3}))


def _task_key(doc):
    return f'engineering-test:{doc.pk}:requested'


@transaction.atomic
def _submit(user, department, form):
    data = form.cleaned_data
    previous = TestRequest.objects.filter(idempotency_key=data['key']).first()
    if previous:
        if previous.applicant_id == user.pk and previous.department == department:
            return previous
        form.add_error(None, '此申请识别码已使用，请重新打开申请表。')
        return None
    item = form.fields['item'].queryset.select_for_update().filter(pk=data['item'].pk).first()
    if item is None:
        form.add_error('item', '档案状态已变化，请重新选择。')
        return None
    supplier = data.get('supplier')
    if supplier and not form.fields['supplier'].queryset.select_for_update().filter(pk=supplier.pk).exists():
        form.add_error('supplier', '供应商状态已变化，请重新选择。')
        return None
    doc, created = TestRequest.objects.get_or_create(idempotency_key=data['key'], defaults={
        'department': department, 'item': item, 'item_kind': item.kind, 'item_code': item.code,
        'item_name': item.name, 'item_model': item.model_no, 'supplier': supplier, 'batch': data['batch'],
        'due_date': data['due_date'], 'requirements': data['requirements'], 'applicant': user,
        'applicant_name': (user.get_full_name() or user.username)[:150],
    })
    if not created and (doc.applicant_id != user.pk or doc.department != department):
        form.add_error(None, '此申请识别码已使用，请重新打开申请表。')
        return None
    if created:
        publish(key=_task_key(doc), title=f'{LISTS[department][1]}待受理 · {doc.number}',
                body=f'{doc.item_code} · {doc.item_name}', sender=user, departments=('engineering',),
                source=(SOURCE, doc.pk))
        audit(user, '工程送检', '提交申请', [doc.pk], number=doc.number, department=department, item=item.code)
    return doc


@login_required
@require_http_methods(['GET', 'POST'])
def request_list(request, department):
    _require_site()
    if not _can_access(request.user, department):
        raise PermissionDenied('没有查看该部门送检申请的权限。')
    can_submit = department != 'engineering' and _can_act(request.user, department)
    form = None
    if request.method == 'POST':
        if not can_submit:
            raise PermissionDenied('没有提交该部门申请的权限。')
        form = ApplicationForm(request.POST, department=department)
        if form.is_valid():
            doc = _submit(request.user, department, form)
            if doc:
                messages.success(request, '申请已送交工程部。')
                return redirect('engineering_test_detail', pk=doc.pk)
    elif can_submit and request.GET.get('format') not in ('xlsx', 'print'):
        form = ApplicationForm(department=department)
    q = request.GET.get('q', '').strip()[:200]
    status = request.GET.get('status', '')
    if status not in TestRequest.Status.values:
        status = ''
    rows = visible_test_requests(request.user).select_related('supplier', 'item')
    if department != 'engineering':
        rows = rows.filter(department=department)
    if q:
        matches = (Q(item_code__icontains=q) | Q(item_name__icontains=q) | Q(item_model__icontains=q)
                   | Q(batch__icontains=q) | Q(supplier__name__icontains=q) | Q(applicant_name__icontains=q))
        number = q.upper().removeprefix('TST-')
        if number.isascii() and number.isdecimal() and len(number) <= 18:
            matches |= Q(pk=int(number))
        rows = rows.filter(matches)
    if status:
        rows = rows.filter(status=status)
    page_query = urlencode({'q': q, 'status': status})
    fmt = request.GET.get('format') if request.method == 'GET' else ''
    if fmt == 'xlsx':
        return _export_list(rows, LISTS[department][1])
    page = None if fmt == 'print' else Paginator(rows, 25).get_page(request.GET.get('page'))
    return render(request, 'inventory/engineering_tests/list.html', {
        'title': LISTS[department][1], 'form': form, 'reuse_department': department, 'form_open': request.method == 'POST' or request.GET.get('new') == '1',
        'rows': rows if page is None else page, 'page': page, 'page_query': page_query,
        'q': q, 'status': status, 'status_choices': TestRequest.Status.choices, 'printing': fmt == 'print',
    })


def _can_cancel(user, doc):
    return doc.status == TestRequest.Status.PENDING and (user.is_admin_role or (
        user.pk == doc.applicant_id and _can_act(user, doc.department)))


def _close_task(doc, user):
    now = timezone.now()
    task = InternalMessage.objects.filter(event_key=_task_key(doc)).first()
    if task:
        task.deliveries.filter(department='engineering', handled=False).update(
            handled=True, handled_at=now, handled_by=user, handled_name=user.username)


def _report(doc, user, form):
    data = form.cleaned_data
    upload = data['report']
    display_name = PurePosixPath(upload.name.replace('\\', '/')).name
    doc.report_name = ''.join(ch for ch in display_name if ch.isprintable())[:255] or '测试报告'
    doc.report = upload
    doc.status = TestRequest.Status.COMPLETED
    doc.result, doc.result_note = data['result'], data['result_note']
    doc.reported_at, doc.reported_by = timezone.now(), user
    doc.save(update_fields=['report', 'report_name', 'status', 'result', 'result_note', 'reported_at', 'reported_by'])
    _close_task(doc, user)
    publish(key=f'engineering-test:{doc.pk}:reported', title=f'{doc.report_label}已出具 · {doc.number}',
            body=f'{doc.item_code} · {doc.item_name}\n结论：{doc.get_result_display()}', sender=user,
            users=(doc.applicant_id,), departments=(doc.department,), source=(SOURCE, doc.pk))
    audit(user, '工程送检', '出具' + doc.report_label, [doc.pk], number=doc.number, result=doc.result)


@login_required
@require_http_methods(['GET', 'POST'])
def request_detail(request, pk):
    _require_site()
    user = request.user
    visible = visible_test_requests(user)
    form = None
    saved_file = None
    return_form = ReturnForm()
    if request.method == 'POST':
        try:
            with transaction.atomic():
                doc = get_object_or_404(visible.select_for_update(), pk=pk)
                action = request.POST.get('action')
                if action == 'accept' and _can_act(user, 'engineering') and doc.status == TestRequest.Status.PENDING:
                    doc.status, doc.accepted_by, doc.accepted_at = TestRequest.Status.TESTING, user, timezone.now()
                    doc.save(update_fields=['status', 'accepted_by', 'accepted_at'])
                    audit(user, '工程送检', '受理申请', [doc.pk], number=doc.number)
                    return redirect('engineering_test_detail', pk=pk)
                if action == 'cancel' and _can_cancel(user, doc):
                    doc.status = TestRequest.Status.CANCELLED
                    doc.save(update_fields=['status'])
                    _close_task(doc, user)
                    audit(user, '工程送检', '撤回申请', [doc.pk], number=doc.number)
                    return redirect('engineering_test_detail', pk=pk)
                if action == 'return' and _can_act(user, 'engineering') and doc.status == TestRequest.Status.PENDING:
                    return_form = ReturnForm(request.POST, request.FILES)
                    if return_form.is_valid():
                        doc.status = TestRequest.Status.RETURNED
                        doc.returned_by, doc.returned_at = user, timezone.now()
                        doc.return_reason = return_form.cleaned_data['reason']
                        doc.save(update_fields=['status', 'returned_by', 'returned_at', 'return_reason'])
                        _close_task(doc, user)
                        publish(key=f'engineering-test:{doc.pk}:returned', title=f'送检申请已退回 · {doc.number}',
                                body=doc.return_reason, sender=user, users=(doc.applicant_id,), departments=(doc.department,),
                                source=(SOURCE, doc.pk), kind=InternalMessageKind.RESULT)
                        audit(user, '工程送检', '退回申请', [doc.pk], number=doc.number, reason=doc.return_reason)
                        messages.success(request, '已退回，并通知申请人和申请部门。')
                        return redirect('engineering_test_detail', pk=pk)
                elif action == 'report' and _can_act(user, 'engineering') and doc.status == TestRequest.Status.TESTING:
                    form = ReportForm(request.POST, request.FILES)
                    if form.is_valid():
                        saved_file = doc
                        _report(doc, user, form)
                        messages.success(request, '报告已归档，已通知申请部门和申请人。')
                        return redirect('engineering_test_detail', pk=pk)
                else:
                    raise PermissionDenied('当前状态或账号无权执行此操作。')
        except Exception:
            if saved_file and saved_file.report and saved_file.report._committed:
                saved_file.report.delete(save=False)
            raise
    doc = get_object_or_404(visible.select_related('supplier', 'accepted_by', 'returned_by', 'reported_by'), pk=pk)
    engineer = _can_act(user, 'engineering')
    selected = request.session.get('active_department')
    back = selected if selected in (doc.department, 'engineering') and _can_access(user, selected) else (
        'engineering' if _can_access(user, 'engineering') else doc.department)
    printing = request.GET.get('format') == 'print'
    return render(request, 'inventory/engineering_tests/detail.html', {
        'doc': doc, 'back_url': reverse(LISTS[back][0]), 'printing': printing,
        'can_accept': not printing and engineer and doc.status == TestRequest.Status.PENDING,
        'can_cancel': not printing and _can_cancel(user, doc),
        'return_form': return_form,
        'form': (form if form is not None else ReportForm()) if not printing and engineer and doc.status == TestRequest.Status.TESTING else None,
    })


@login_required
@require_safe
def download_report(request, pk):
    _require_site()
    doc = get_object_or_404(visible_test_requests(request.user), pk=pk, status=TestRequest.Status.COMPLETED)
    try:
        stream = doc.report.open('rb')
    except FileNotFoundError as exc:
        raise Http404('报告文件不存在。') from exc
    response = FileResponse(stream, as_attachment=True, filename=doc.report_name, content_type='application/octet-stream')
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _export_list(rows, title):
    from openpyxl import Workbook
    from .views import _excel_response, _write_header
    from .views_tables import excel_value

    book = Workbook()
    sheet = book.active
    sheet.title = title
    _write_header(sheet, ('单号', '部门', '申请人', '编码', '送检名称', '送检规格', '批次', '供应商', '申请日期',
                          '期望完成日期', '状态', '结论', '报告文件'), [22] * 13)
    for doc in rows.iterator():
        submitted = timezone.localdate(doc.submitted_at) if timezone.is_aware(doc.submitted_at) else doc.submitted_at.date()
        sheet.append([excel_value(value) for value in (doc.number, doc.get_department_display(), doc.applicant_name,
            doc.item_code, doc.item_name, doc.material_specification, doc.batch, doc.supplier.name if doc.supplier else '',
            submitted, doc.due_date, doc.get_status_display(), doc.get_result_display(), doc.report_name)])
    return _excel_response(book, f'{title}_{_today():%Y%m%d}.xlsx')
