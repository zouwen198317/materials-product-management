"""项目收款与开票 —— 合同价、收了多少、还欠多少、开票开了多少

金额敏感，按项目逐个判断权限（User.can_view_project_amount）：
  · 高管/管理员/销售：全部项目
  · 项目经理：只有自己负责的项目
  · 研发部/其他：一个都看不到
"""
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from datetime import date
from django.views.decorators.http import require_POST
from openpyxl import Workbook

from inventory.models import Customer
from inventory.views import THIN_BORDER, _excel_response, _today, _write_header
from projects.models import Project, ProjectInvoice, ProjectReceipt


def _can(request, project=None):
    """能不能看这个项目的金额"""
    if project is None:
        return request.user.can_view_sales_amount()
    return request.user.can_view_project_amount(project)


def _guard(request, project):
    if not _can(request, project):
        messages.error(request, '你没有查看这个项目金额的权限')
        return False
    return True


# ======================================================================
# 项目收款（手工登记，不依赖送货单）
# ======================================================================
class ProjectReceiptForm(forms.ModelForm):
    class Meta:
        model = ProjectReceipt
        fields = ('receipt_date', 'amount', 'method', 'note')
        labels = {'receipt_date': '收款日期', 'amount': '本次收款金额',
                  'method': '收款方式', 'note': '备注'}
        widgets = {
            'receipt_date': forms.DateInput(attrs={'type': 'date'}),
            'method': forms.TextInput(attrs={'placeholder': '转账 / 承兑 / 现金'}),
            'note': forms.TextInput(attrs={'placeholder': '如「第一期款」'}),
        }

    def __init__(self, *args, **kwargs):
        self.project = kwargs.pop('project')
        super().__init__(*args, **kwargs)
        unpaid = self.project.unpaid_amount
        if not self.instance.pk and unpaid and unpaid > 0:
            self.fields['amount'].initial = unpaid
        if self.project.contract_amount:
            self.fields['amount'].help_text = (
                f'合同 {self.project.contract_amount}，'
                f'已收 {self.project.paid_amount}，还欠 {unpaid}')


@login_required
def project_receipt_create(request, pk):
    """登记项目收款"""
    project = get_object_or_404(Project, pk=pk)
    if not _guard(request, project):
        return redirect('project_list')

    form = ProjectReceiptForm(request.POST or None, project=project)
    if request.method == 'POST' and form.is_valid():
        receipt = form.save(commit=False)
        receipt.operator = request.user
        with transaction.atomic():
            project = Project.objects.select_for_update().get(pk=project.pk)
            receipt.project = project
            receipt.save()
            _recalc_paid(project)
        messages.success(
            request,
            f'已登记收款 ¥{receipt.amount}，项目「{project.name}」累计已收 '
            f'¥{project.paid_amount}'
            + (f'，还欠 ¥{project.unpaid_amount}'
               if project.unpaid_amount is not None else ''))
        return redirect('project_detail', pk=project.pk)

    return render(request, 'inventory/projects/receipt_form.html', {
        'form': form, 'project': project,
        'title': f'登记项目收款：{project.code} {project.name}',
    })


@login_required
def project_receipt_edit(request, pk):
    receipt = get_object_or_404(
        ProjectReceipt.objects.select_related('project'), pk=pk)
    project = receipt.project
    if not _guard(request, project):
        return redirect('project_list')

    form = ProjectReceiptForm(
        request.POST or None, instance=receipt, project=project)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            project = Project.objects.select_for_update().get(pk=project.pk)
            receipt = form.save(commit=False)
            receipt.project = project
            receipt.save()
            _recalc_paid(project)
        messages.success(request, '项目收款记录已更新，累计收款已重新汇总')
        return redirect('project_detail', pk=project.pk)

    return render(request, 'inventory/projects/receipt_form.html', {
        'form': form, 'project': project,
        'title': f'修改项目收款：{project.code} {project.name}',
    })


def _recalc_paid(project):
    total = project.receipts.aggregate(total=Sum('amount'))['total'] or Decimal('0')
    project.paid_amount = total
    project.save(update_fields=['paid_amount'])


@login_required
@require_POST
def project_receipt_delete(request, pk):
    receipt = get_object_or_404(
        ProjectReceipt.objects.select_related('project'), pk=pk)
    project = receipt.project
    if not _guard(request, project):
        return redirect('project_list')
    amount = receipt.amount
    with transaction.atomic():
        project = Project.objects.select_for_update().get(pk=project.pk)
        receipt.delete()
        _recalc_paid(project)
    messages.success(request, f'已删除项目收款 ¥{amount}，累计已收 ¥{project.paid_amount}')
    return redirect('project_detail', pk=project.pk)


# ======================================================================
# 项目开票
# ======================================================================
class ProjectInvoiceForm(forms.ModelForm):
    class Meta:
        model = ProjectInvoice
        fields = ('invoice_date', 'amount', 'invoice_no', 'invoice_type', 'note')
        labels = {'invoice_date': '开票日期', 'amount': '开票金额',
                  'invoice_no': '发票号', 'invoice_type': '发票类型',
                  'note': '备注'}
        widgets = {
            'invoice_date': forms.DateInput(attrs={'type': 'date'}),
            'invoice_no': forms.TextInput(attrs={'placeholder': '选填'}),
            'invoice_type': forms.TextInput(
                attrs={'placeholder': '增值税专用发票 / 普通发票'}),
        }

    def __init__(self, *args, **kwargs):
        self.project = kwargs.pop('project')
        super().__init__(*args, **kwargs)
        self.fields['invoice_date'].initial = date.today()
        uninvoiced = self.project.uninvoiced_amount
        if uninvoiced and uninvoiced > 0:
            self.fields['amount'].initial = uninvoiced
        if self.project.contract_amount:
            self.fields['amount'].help_text = (
                f'合同 {self.project.contract_amount}，'
                f'已开票 {self.project.invoiced_amount}，'
                f'还可开 {uninvoiced}')


def _recalc_invoiced(project):
    total = project.invoices.aggregate(s=Sum('amount'))['s'] or Decimal('0')
    project.invoiced_amount = total
    project.save(update_fields=['invoiced_amount'])


@login_required
def invoice_create(request, pk):
    """给项目登记一笔开票"""
    project = get_object_or_404(Project, pk=pk)
    if not _guard(request, project):
        return redirect('project_list')

    form = ProjectInvoiceForm(request.POST or None, project=project)
    if request.method == 'POST' and form.is_valid():
        inv = form.save(commit=False)
        inv.project = project
        inv.operator = request.user
        inv.save()
        _recalc_invoiced(project)
        messages.success(
            request,
            f'已登记开票 ¥{inv.amount}，项目「{project.name}」累计开票 '
            f'¥{project.invoiced_amount}')
        return redirect('project_detail', pk=project.pk)

    return render(request, 'inventory/projects/invoice_form.html', {
        'form': form, 'project': project,
        'title': f'登记开票：{project.code} {project.name}',
    })


@login_required
def invoice_edit(request, pk):
    inv = get_object_or_404(ProjectInvoice.objects.select_related('project'), pk=pk)
    project = inv.project
    if not _guard(request, project):
        return redirect('project_list')
    form = ProjectInvoiceForm(request.POST or None, instance=inv, project=project)
    if request.method == 'POST' and form.is_valid():
        form.save()
        _recalc_invoiced(project)
        messages.success(request, '项目开票记录已更新')
        return redirect('outgoing_invoice_report')
    return render(request, 'inventory/projects/invoice_form.html', {
        'form': form, 'project': project,
        'title': f'编辑开票：{project.code} {project.name}',
    })


@login_required
@require_POST
def invoice_delete(request, pk):
    """删除一笔开票记录"""
    inv = get_object_or_404(ProjectInvoice.objects.select_related('project'), pk=pk)
    project = inv.project
    if not _guard(request, project):
        return redirect('project_list')
    amount = inv.amount
    inv.delete()
    _recalc_invoiced(project)
    messages.success(request, f'已删除 ¥{amount} 的开票记录，'
                              f'项目累计开票 ¥{project.invoiced_amount}')
    return redirect('project_detail', pk=project.pk)


# ======================================================================
# 客户生意总览
# ======================================================================
def _customer_rows(request, keyword=''):
    """每个客户的生意规模（只算请求者有权看的项目）"""
    rows = []
    customers = Customer.objects.all()
    if keyword:
        customers = customers.filter(
            Q(name__icontains=keyword) | Q(short_name__icontains=keyword) |
            Q(outbound_orders__outbound_type='sale', outbound_orders__order_no__icontains=keyword) |
            Q(outbound_orders__outbound_type='sale', outbound_orders__delivery_no__icontains=keyword) |
            Q(outbound_orders__outbound_type='sale', outbound_orders__sales_order_no__icontains=keyword) |
            Q(customer_orders__order_no__icontains=keyword) |
            Q(customer_orders__note__icontains=keyword) |
            Q(customer_orders__lines__product__code__icontains=keyword) |
            Q(customer_orders__lines__product__name__icontains=keyword) |
            Q(projects__code__icontains=keyword) |
            Q(projects__name__icontains=keyword)
        ).distinct()
    for cust in customers.order_by('name'):
        projects = list(cust.projects.all())
        visible = [p for p in projects if _can(request, p)]
        # 送货单（销售出库）
        sales = cust.outbound_orders.filter(outbound_type='sale')
        customer_order_count = cust.customer_orders.count()
        if not visible and not sales.exists() and not customer_order_count:
            continue
        sales_total = sum((o.total_amount for o in sales), Decimal('0'))
        sales_received = sum((o.received_amount or Decimal('0') for o in sales),
                             Decimal('0'))
        sales_unpaid = (sales_total - sales_received).quantize(Decimal('0.01'))

        contract = sum((p.contract_amount or Decimal('0') for p in visible),
                       Decimal('0'))
        proj_paid = sum((p.paid_amount or Decimal('0') for p in visible),
                        Decimal('0'))
        invoiced = sum((p.invoiced_amount or Decimal('0') for p in visible),
                       Decimal('0'))

        rows.append({
            'customer': cust,
            'project_count': len(visible),
            'projects': visible,
            'customer_order_count': customer_order_count,
            'sales_count': sales.count(),
            'sales_total': sales_total,
            'sales_received': sales_received,
            'sales_unpaid': sales_unpaid,
            'contract': contract,
            'proj_paid': proj_paid,
            'invoiced': invoiced,
            'total_business': (contract + sales_total).quantize(Decimal('0.01')),
            'total_paid': (proj_paid + sales_received).quantize(Decimal('0.01')),
            'total_unpaid': ((contract + sales_total)
                             - (proj_paid + sales_received)).quantize(Decimal('0.01')),
        })
    return rows


@login_required
def customer_business(request):
    """客户生意总览：跟每个客户做了多少钱、还欠多少、开票多少"""
    if not _can(request):
        messages.error(request, '你没有查看客户金额的权限')
        return redirect('dashboard')

    keyword = request.GET.get('q', '').strip()
    rows = _customer_rows(request, keyword)

    totals = {
        'business': sum((r['total_business'] for r in rows), Decimal('0')),
        'paid': sum((r['total_paid'] for r in rows), Decimal('0')),
        'unpaid': sum((r['total_unpaid'] for r in rows), Decimal('0')),
        'invoiced': sum((r['invoiced'] for r in rows), Decimal('0')),
        'customer_count': len(rows),
        'project_count': sum(r['project_count'] for r in rows),
        'customer_order_count': sum(r['customer_order_count'] for r in rows),
    }
    return render(request, 'inventory/sales/customer_business.html', {
        'rows': rows, 'totals': totals, 'keyword': keyword,
    })


@login_required
def customer_business_detail(request, pk):
    """单个客户：做了哪些项目、哪些产品、付款到什么程度"""
    cust = get_object_or_404(Customer, pk=pk)
    if not _can(request):
        messages.error(request, '你没有查看客户金额的权限')
        return redirect('dashboard')

    projects = [p for p in cust.projects.all().order_by('-created_at')
                if _can(request, p)]
    for p in projects:
        p.unpaid = p.unpaid_amount
        p.progress = p.payment_progress
        p.inv_progress = p.invoice_progress

    sales = (cust.outbound_orders.filter(outbound_type='sale')
             .select_related('operator').order_by('-outbound_date', '-id'))
    sales_total = sum((o.total_amount for o in sales), Decimal('0'))
    sales_received = sum((o.received_amount or Decimal('0') for o in sales),
                         Decimal('0'))

    contract = sum((p.contract_amount or Decimal('0') for p in projects),
                   Decimal('0'))
    proj_paid = sum((p.paid_amount or Decimal('0') for p in projects),
                    Decimal('0'))
    invoiced = sum((p.invoiced_amount or Decimal('0') for p in projects),
                   Decimal('0'))

    return render(request, 'inventory/sales/customer_business_detail.html', {
        'customer': cust,
        'projects': projects,
        'sales': sales,
        'contract': contract,
        'proj_paid': proj_paid,
        'invoiced': invoiced,
        'sales_total': sales_total,
        'sales_received': sales_received,
        'sales_unpaid': (sales_total - sales_received).quantize(Decimal('0.01')),
        'total_business': (contract + sales_total).quantize(Decimal('0.01')),
        'total_paid': (proj_paid + sales_received).quantize(Decimal('0.01')),
        'total_unpaid': ((contract + sales_total) - (proj_paid + sales_received)
                         ).quantize(Decimal('0.01')),
    })


@login_required
def customer_business_export(request):
    """导出客户生意汇总"""
    if not _can(request):
        messages.error(request, '你没有查看客户金额的权限')
        return redirect('dashboard')

    wb = Workbook()
    ws = wb.active
    ws.title = '客户合同与金额'
    headers = ['客户', '简称', '联系人', '电话', '合同档案数', '客户订单数', '送货单数',
               '合同金额', '合同已收', '送货单金额', '送货单已收',
               '累计生意额', '累计已收', '累计未收', '已开票金额']
    widths = [28, 14, 12, 16, 10, 10, 10, 14, 14, 14, 14, 14, 14, 14, 14]
    _write_header(ws, headers, widths)

    for row, r in enumerate(_customer_rows(request), start=2):
        c = r['customer']
        values = [
            c.name, c.short_name, c.contact_person, c.phone,
            r['project_count'], r['customer_order_count'], r['sales_count'],
            float(r['contract']), float(r['proj_paid']),
            float(r['sales_total']), float(r['sales_received']),
            float(r['total_business']), float(r['total_paid']),
            float(r['total_unpaid']), float(r['invoiced']),
        ]
        for col, v in enumerate(values, start=1):
            ws.cell(row=row, column=col, value=v).border = THIN_BORDER

    return _excel_response(wb, f'客户合同与金额_{_today():%Y%m%d}.xlsx')
