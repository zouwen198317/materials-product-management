from decimal import Decimal
from datetime import date
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from openpyxl import Workbook

from inventory.views import _excel_response, _today, _write_header
from .forms import FinanceAttachmentForm, FinanceEntryForm, save_attachment
from .models import EntryKind, FinanceAccount, FinanceAttachment, FinanceEntry


def admin_required(view):
    @login_required
    def wrapped(request, *args, **kwargs):
        if not request.user.is_finance_role:
            messages.error(request, '只有管理员或财务人员可以访问财务管理')
            return redirect('dashboard')
        return view(request, *args, **kwargs)
    return wrapped


def filtered_entries(request):
    entries = FinanceEntry.objects.select_related('operator', 'account').prefetch_related('attachments')
    query = request.GET.get('q', '').strip()
    project = request.GET.get('project', '').strip()
    kind = request.GET.get('kind', '').strip()
    date_from = request.GET.get('from', '').strip()
    date_to = request.GET.get('to', '').strip()
    if query:
        entries = entries.filter(
            Q(voucher_no__icontains=query) | Q(summary__icontains=query) |
            Q(purpose__icontains=query) | Q(project__icontains=query) |
            Q(operator_name__icontains=query) |
            Q(operator__username__icontains=query) |
            Q(operator__first_name__icontains=query) | Q(operator__last_name__icontains=query)
        )
    if project:
        entries = entries.filter(project__icontains=project)
    if kind in EntryKind.values:
        entries = entries.filter(kind=kind)
    if date_from:
        entries = entries.filter(date__gte=date_from)
    if date_to:
        entries = entries.filter(date__lte=date_to)
    return entries, {'q': query, 'project': project, 'kind': kind,
                     'from': date_from, 'to': date_to}


def with_balances(entries):
    balances = {}
    result = []
    for entry in entries.order_by('date', 'id'):
        key = entry.account_id
        balances[key] = balances.get(key, Decimal('0.00')) + entry.balance_delta
        entry.running_balance = balances[key]
        result.append(entry)
    return result


@admin_required
def entry_list(request):
    if request.method == 'POST':
        new_entry_form = FinanceEntryForm(request.POST, user=request.user)
        attachment_form = FinanceAttachmentForm(request.POST, request.FILES)
        entry_valid = new_entry_form.is_valid()
        attachment_valid = attachment_form.is_valid()
        if entry_valid and attachment_valid:
            with transaction.atomic():
                entry = new_entry_form.save(commit=False)
                entry.operator = request.user
                entry.save()
                uploaded_file = attachment_form.cleaned_data.get('attachment')
                if uploaded_file:
                    save_attachment(entry, uploaded_file, request.user)
            messages.success(request, '财务记录已添加')
            return redirect('finance_list')
    else:
        new_entry_form = FinanceEntryForm(user=request.user, initial={
            'date': date.today(), 'kind': EntryKind.EXPENSE,
        })
        attachment_form = FinanceAttachmentForm()

    entries, filters = filtered_entries(request)
    all_rows = with_balances(FinanceEntry.objects.select_related('operator', 'account').prefetch_related('attachments'))
    selected_ids = set(entries.values_list('pk', flat=True))
    rows = [entry for entry in all_rows if entry.pk in selected_ids]
    income = sum((e.amount for e in rows if e.kind == EntryKind.INCOME), Decimal('0.00'))
    expense = sum((e.amount for e in rows if e.kind == EntryKind.EXPENSE), Decimal('0.00'))
    all_opening = sum((e.amount for e in all_rows if e.kind == EntryKind.OPENING), Decimal('0.00'))
    closing_balance = (all_opening +
                       sum((e.amount for e in all_rows if e.kind == EntryKind.INCOME), Decimal('0.00')) -
                       sum((e.amount for e in all_rows if e.kind == EntryKind.EXPENSE), Decimal('0.00')))
    project_groups = {}
    for entry in rows:
        label = entry.project.strip() or '未填写项目'
        totals = project_groups.setdefault(label, {
            'project': label, 'income': Decimal('0.00'), 'expense': Decimal('0.00'),
        })
        if entry.kind == EntryKind.INCOME:
            totals['income'] += entry.amount
        elif entry.kind == EntryKind.EXPENSE:
            totals['expense'] += entry.amount
    project_totals = [
        {**totals, 'net': totals['income'] - totals['expense']}
        for _, totals in sorted(project_groups.items())
    ]
    return render(request, 'finance/entry_list.html', {
        'entries': rows, 'filters': filters,
        'income_total': income, 'expense_total': expense,
        'opening_total': all_opening, 'balance_total': closing_balance,
        'project_totals': project_totals,
        'kind_choices': EntryKind.choices,
        'new_entry_form': new_entry_form,
        'attachment_form': attachment_form,
    })


@admin_required
def entry_create(request):
    if request.method == 'POST':
        return entry_list(request)
    return redirect('finance_list')


@admin_required
def entry_edit(request, pk):
    entry = get_object_or_404(FinanceEntry, pk=pk)
    form = FinanceEntryForm(request.POST or None, instance=entry, user=request.user)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, '财务记录已更新')
        return redirect('finance_list')
    return render(request, 'finance/entry_form.html', {'form': form, 'title': '编辑财务记录'})


@admin_required
@require_POST
def attachment_upload(request, pk):
    entry = get_object_or_404(FinanceEntry, pk=pk)
    form = FinanceAttachmentForm(request.POST, request.FILES)
    if form.is_valid() and form.cleaned_data.get('attachment'):
        save_attachment(entry, form.cleaned_data['attachment'], request.user)
        messages.success(request, '附件已上传')
    elif form.is_valid():
        messages.error(request, '请选择要上传的附件')
    else:
        for error in form.errors.get('attachment', []):
            messages.error(request, error)
    return redirect('finance_list')


@admin_required
def attachment_download(request, pk):
    attachment = get_object_or_404(FinanceAttachment, pk=pk)
    try:
        file_handle = attachment.file.open('rb')
    except (OSError, ValueError):
        raise Http404('附件不存在或已丢失')
    response = FileResponse(file_handle, as_attachment=True,
                            filename=attachment.original_name)
    response['Content-Disposition'] = (
        f"attachment; filename*=UTF-8''{quote(attachment.original_name)}")
    return response


@admin_required
@require_POST
def entry_delete(request, pk):
    get_object_or_404(FinanceEntry, pk=pk).delete()
    messages.success(request, '财务记录已删除')
    return redirect('finance_list')


@admin_required
def entry_export(request):
    entries, _ = filtered_entries(request)
    all_rows = with_balances(
        FinanceEntry.objects.select_related('operator', 'account'))
    balances = {entry.pk: entry.running_balance for entry in all_rows}
    rows = list(entries.order_by('date', 'id'))
    for entry in rows:
        entry.running_balance = balances[entry.pk]
    wb = Workbook()
    ws = wb.active
    ws.title = '收支明细'
    headers = ['序号', '日期', '凭证编号', '摘要', '期初余额（元）',
               '收入（元）', '支出（元）', '余额（元）', '账户', '用途', '项目', '经办人']
    _write_header(ws, headers, [8, 14, 16, 32, 16, 16, 16, 16, 18, 28, 32, 16])
    for number, entry in enumerate(rows, 1):
        ws.append([number, entry.date, entry.voucher_no, entry.summary,
                   entry.amount if entry.kind == EntryKind.OPENING else Decimal('0.00'),
                   entry.amount if entry.kind == EntryKind.INCOME else Decimal('0.00'),
                   entry.amount if entry.kind == EntryKind.EXPENSE else Decimal('0.00'),
                   entry.running_balance, entry.account.name if entry.account else '未指定', entry.purpose,
                   entry.project, entry.operator_name])
    return _excel_response(wb, f'收支明细_{_today():%Y%m%d}.xlsx')


@admin_required
def account_statistics(request):
    accounts = list(FinanceAccount.objects.filter(is_active=True))
    rows = []
    for account in accounts:
        entries = account.entries.all()
        rows.append({
            'account': account,
            'opening': sum((e.amount for e in entries.filter(kind=EntryKind.OPENING)), Decimal('0')),
            'income': sum((e.amount for e in entries.filter(kind=EntryKind.INCOME)), Decimal('0')),
            'expense': sum((e.amount for e in entries.filter(kind=EntryKind.EXPENSE)), Decimal('0')),
        })
    unassigned = FinanceEntry.objects.filter(account__isnull=True)
    rows.append({
        'account': None,
        'opening': sum((e.amount for e in unassigned.filter(kind=EntryKind.OPENING)), Decimal('0')),
        'income': sum((e.amount for e in unassigned.filter(kind=EntryKind.INCOME)), Decimal('0')),
        'expense': sum((e.amount for e in unassigned.filter(kind=EntryKind.EXPENSE)), Decimal('0')),
    })
    for row in rows:
        row['balance'] = row['opening'] + row['income'] - row['expense']
    if request.GET.get('export') == 'xlsx':
        wb = Workbook()
        ws = wb.active
        ws.title = '账户统计'
        headers = ['账户', '类型', '期初余额', '收入', '支出', '账面余额']
        _write_header(ws, headers, [24, 18, 18, 18, 18, 18])
        for row in rows:
            account = row['account']
            ws.append([account.name if account else '未指定账户',
                       account.account_type if account else '', row['opening'],
                       row['income'], row['expense'], row['balance']])
        return _excel_response(wb, f'账户统计_{_today():%Y%m%d}.xlsx')
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        account_type = request.POST.get('account_type', '').strip()
        if name:
            FinanceAccount.objects.get_or_create(name=name, defaults={'account_type': account_type})
            messages.success(request, '账户已新增或已存在')
            return redirect('account_statistics')
    return render(request, 'finance/account_statistics.html', {'rows': rows})
