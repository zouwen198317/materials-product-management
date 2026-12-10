"""项目与项目材料成本统计"""
from collections import OrderedDict
from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.forms import inlineformset_factory
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from inventory.line_forms import RawIssueLineForm
from inventory import outbound_approval
from inventory.models import (
    AssemblyOrder, Customer, Item, ItemKind, OutboundKind,
    OutboundLine, OutboundOrder, latest_purchase_reference,
)
from projects.models import Project, ProjectDevice, ProjectKind

from .forms import ProjectForm


@login_required
def project_list(request):
    """项目档案列表 —— 项目 / 软件开发 / 设备开发 / 产品 等，含材料成本与金额"""
    kind = request.GET.get('kind', '').strip()
    keyword = request.GET.get('q', '').strip()

    qs = Project.objects.select_related('customer', 'manager')
    if kind:
        qs = qs.filter(kind=kind)
    if keyword:
        qs = qs.filter(Q(code__icontains=keyword) |
                       Q(name__icontains=keyword) |
                       Q(description__icontains=keyword) |
                       Q(customer__name__icontains=keyword))

    show_cost = request.user.can_view_purchase_price()
    rows = []
    for p in qs.order_by('-created_at'):
        orders = p.outbound_orders.filter(outbound_type=OutboundKind.PROJECT)
        qty = 0
        cost = Decimal('0')
        for o in orders:
            qty += o.total_qty
            if show_cost:
                cost += _order_cost(o)
        # 金额只对有权看这个项目的人显示
        show_amt = request.user.can_view_project_amount(p)
        rows.append({
            'project': p,
            'order_count': orders.count(),
            'qty': qty,
            'cost': cost if show_cost else None,
            'unit_cost': (cost / qty).quantize(Decimal('0.01')) if show_cost and qty else None,
            'device_count': p.devices.count(),
            'manager_name': _display_name(p.manager),
            'show_amount': show_amt,
            'unpaid': p.unpaid_amount if show_amt else None,
            'progress': p.payment_progress if show_amt else None,
            'invoiced': p.invoiced_amount if show_amt else None,
        })

    # 各类型数量（用于筛选下拉里的计数）
    kind_counts = {k: 0 for k, _ in ProjectKind.choices}
    for row in Project.objects.values('kind'):
        kind_counts[row['kind']] = kind_counts.get(row['kind'], 0) + 1
    kind_options = [(k, label, kind_counts.get(k, 0))
                    for k, label in ProjectKind.choices]

    unmapped = AssemblyOrder.objects.filter(project__isnull=True)
    unmapped_cost = sum(
        ((a.unit_cost or Decimal('0')) * a.quantity for a in unmapped),
        Decimal('0')) if show_cost else None

    return render(request, 'inventory/projects/project_list.html', {
        'rows': rows,
        'total_cost': sum((r['cost'] or Decimal('0') for r in rows), Decimal('0')),
        'unmapped_count': unmapped.count(),
        'unmapped_cost': unmapped_cost,
        'show_any_amount': any(r['show_amount'] for r in rows),
        'kind_options': kind_options,
        'kind_total': Project.objects.count(),
        'selected_kind': kind,
        'keyword': keyword,
        'count': len(rows),
        'show_cost': show_cost,
    })


def _display_name(user):
    if not user:
        return '-'
    return user.get_full_name() or user.username


# ======================================================================
# 项目新建 / 编辑（Web 端，不必再进 Django 后台）
# ======================================================================
@login_required
def project_create(request):
    if not request.user.can_manage_projects():
        messages.error(request, '只有管理员和项目经理可以新建项目')
        return redirect('project_list')
    form = ProjectForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        project = form.save()
        messages.success(
            request, f'档案「{project.code} {project.name}」已创建，可以开始领料')
        return redirect('project_detail', pk=project.pk)
    return render(request, 'inventory/projects/project_form.html', {
        'form': form, 'title': '新建档案',
    })


@login_required
def project_edit(request, pk):
    if not request.user.can_manage_projects():
        messages.error(request, '只有管理员和项目经理可以修改项目')
        return redirect('project_list')
    project = get_object_or_404(Project, pk=pk)
    form = ProjectForm(request.POST or None, instance=project,
                       user=request.user)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, '项目信息已更新')
        return redirect('project_detail', pk=project.pk)
    return render(request, 'inventory/projects/project_form.html', {
        'form': form, 'title': f'编辑档案：{project.code} {project.name}',
        'project': project,
    })


@login_required
@require_POST
def project_delete(request, pk):
    """
    删除项目 —— 只有管理员。

    真实项目往往有历史领料/组装记录，直接删会破坏成本追溯，
    所以有单据的项目改为「已归档」（从常用列表里淡出，历史仍可查）。
    """
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除项目')
        return redirect('project_list')
    project = get_object_or_404(Project, pk=pk)
    label = f'「{project.code} {project.name}」'

    usage = []
    if project.outbound_orders.exists():
        usage.append(f'{project.outbound_orders.count()} 张领料单')
    if project.assembly_orders.exists():
        usage.append(f'{project.assembly_orders.count()} 张组装单')
    if project.devices.exists():
        usage.append(f'{project.devices.count()} 台设备')
    if project.invoices.exists():
        usage.append(f'{project.invoices.count()} 条开票记录')
    if project.receipts.exists():
        usage.append(f'{project.receipts.count()} 条收款记录')
    if project.documents.exists():
        usage.append(f'{project.documents.count()} 份项目文档')

    if usage:
        if project.status != 'archived':
            project.status = 'archived'
            project.save(update_fields=['status'])
            messages.warning(
                request,
                f'档案{label}已有 {"、".join(usage)}，为了成本追溯不能删除，'
                f'已改为「已归档」：仍然可以查看历史，需要恢复请在编辑页把状态改回来。')
        else:
            messages.info(request, f'档案{label}已经是归档状态')
    else:
        project.delete()
        messages.success(request, f'档案{label}已删除')
    return redirect('project_list')


# ======================================================================
# 项目内领料：进入项目 → 添加要领取的物料和数量
# ======================================================================
class ProjectIssueForm(forms.ModelForm):
    """项目内领料 —— 项目由 URL 决定，不需要再选；客户选填"""

    class Meta:
        model = OutboundOrder
        fields = ('customer', 'device', 'receiver', 'outbound_date', 'usage_note')
        labels = {'customer': '客户', 'device': '用在设备上',
                  'receiver': '领用人', 'outbound_date': '领料日期',
                  'usage_note': '用途说明'}
        widgets = {'usage_note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['device'].queryset = (
            project.devices.all() if project else ProjectDevice.objects.none())
        self.fields['device'].required = False
        self.fields['device'].empty_label = '（不指定设备）'
        self.fields['customer'].queryset = Customer.objects.filter(is_active=True)
        self.fields['customer'].required = False
        self.fields['customer'].empty_label = '（不指定客户）'
        self.fields['customer'].help_text = '选填：这个项目是给哪个客户做的'
        self.fields['receiver'].required = False
        self.fields['receiver'].empty_label = '（不指定）'
        self.fields['usage_note'].required = False


ProjectIssueLineFormSet = inlineformset_factory(
    OutboundOrder, OutboundLine,
    form=RawIssueLineForm, fields=('item', 'quantity', 'remark'), extra=3, can_delete=True,
    labels={'item': '物料', 'quantity': '数量', 'remark': '备注'},
)

def _project_issue_context(request, project):
    """项目内领料的表单上下文（GET 与出错回显共用）"""
    order = OutboundOrder(operator=request.user,
                          outbound_type=OutboundKind.PROJECT, project=project)
    form = ProjectIssueForm(request.POST or None, instance=order, project=project)
    formset = ProjectIssueLineFormSet(request.POST or None, instance=order,
                                      prefix='issue_lines')
    approval_form = (outbound_approval.ApprovalChoice(request.POST if request.method == 'POST' else None,
                     actor=request.user, kind='issues') if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' else None)
    if approval_form is not None:
        approval_form.fields['approver'].required = True
        approval_form.fields['approver'].empty_label = '请选择签核人'
    return order, form, formset, approval_form


@login_required
def project_issue(request, pk):
    """在项目里登记领料：选物料 + 填数量，保存后库存扣减并计入该项目成本"""
    if not request.user.can_outbound():
        messages.error(request, '没有出库登记权限')
        return redirect('project_detail', pk=pk)
    project = get_object_or_404(Project, pk=pk)
    order, form, formset, approval_form = _project_issue_context(request, project)

    if request.method == 'POST':
        fields_valid, lines_valid = form.is_valid(), formset.is_valid()
        approval_valid = approval_form is None or approval_form.is_valid()
        if fields_valid and lines_valid and approval_valid:
            try:
                with transaction.atomic():
                    lines = formset.save(commit=False)
                    if approval_form is not None:
                        record = outbound_approval.submit(form.save(commit=False), lines, 'issues', request.user,
                            approval_form.cleaned_data['approver'], approval_form.cleaned_data['approval_key'])
                        messages.success(request, '已提交签核，尚未出库或计入实际用料。')
                        return redirect('outbound_approval_detail', pk=record.pk)
                    order = outbound_approval.post_outbound(form.save(commit=False), lines, 'issues', request.user, request.user)
                    messages.success(request, f'领料单 {order.order_no} 已出库并计入该履约档案的实际用料。')
                    return redirect('project_detail', pk=project.pk)
            except (ValidationError, ValueError, IntegrityError) as exc:
                _, form, formset, approval_form = _project_issue_context(request, project)
                form.add_error(None, '单据保存冲突，请核对后重试。' if isinstance(exc, IntegrityError) else exc)

    return render(request, 'inventory/projects/project_detail.html',
                  _project_detail_context(project, extra={
                      'issue_form': form,
                      'issue_formset': formset,
                      'approval_form': approval_form,
                      'open_issue': True,
                  }, user=request.user))


class ProjectDeviceForm(forms.ModelForm):
    """项目内快速添加设备"""

    class Meta:
        model = ProjectDevice
        fields = ('code', 'name', 'model', 'location')
        labels = {'code': '设备编号', 'name': '设备名称',
                  'model': '设备型号', 'location': '安装位置'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['model'].required = False
        self.fields['location'].required = False


@login_required
def project_device_edit(request, pk):
    device = get_object_or_404(
        ProjectDevice.objects.select_related('project'), pk=pk)
    project = device.project
    if not request.user.can_manage_projects():
        messages.error(request, '只有管理员和项目经理可以修改设备')
        return redirect('project_detail', pk=project.pk)
    form = ProjectDeviceForm(request.POST or None, instance=device)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'设备「{device.code} {device.name}」已更新')
        return redirect('project_detail', pk=project.pk)
    return render(request, 'inventory/form_page.html', {
        'form': form, 'title': f'修改设备：{device.code} {device.name}',
        'back_url': reverse('project_detail', args=[project.pk]),
    })


@login_required
def project_device_create(request, pk):
    """在项目里直接添加设备（领料时可指定用在哪台设备上）"""
    if not request.user.can_manage_projects():
        messages.error(request, '只有管理员和项目经理可以添加设备')
        return redirect('project_detail', pk=pk)
    project = get_object_or_404(Project, pk=pk)
    if request.method == 'POST':
        form = ProjectDeviceForm(request.POST)
        if form.is_valid():
            device = form.save(commit=False)
            device.project = project
            device.save()
            messages.success(request, f'设备「{device.code} {device.name}」已添加')
            return redirect('project_detail', pk=project.pk)
        messages.error(request, '设备保存失败，请检查编号是否重复')
    return redirect('project_detail', pk=project.pk)


@login_required
@require_POST
def project_device_delete(request, pk):
    """删除未被领料单引用的项目设备，仅管理员可操作。"""
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除项目设备')
        return redirect('project_list')
    device = get_object_or_404(ProjectDevice.objects.select_related('project'), pk=pk)
    project = device.project
    if device.outbound_orders.exists():
        messages.error(
            request,
            f'设备「{device.code} {device.name}」已有领料单引用，不能删除；'
            '请保留设备档案以便查看历史记录。')
    else:
        label = f'{device.code} {device.name}'
        device.delete()
        messages.success(request, f'项目设备「{label}」已删除')
    return redirect('project_detail', pk=project.pk)


def _line_unit_cost(line):
    """明细成本单价：优先用领料日快照，其次截至领料日最近采购价"""
    if line.unit_price is not None:
        return line.unit_price, '领用时成本'
    price = latest_purchase_reference(line.item_id, as_of_date=line.order.outbound_date)
    if price is not None:
        return price, '领用日最近采购参考价'
    item_price = Item.objects.filter(pk=line.item_id).values_list(
        'purchase_price', flat=True).first()
    if item_price is not None:
        return item_price, '物料档案参考价'
    return Decimal('0'), '无价格'


def _order_cost(order):
    total = Decimal('0')
    for l in order.lines.all():
        unit, _ = _line_unit_cost(l)
        total += unit * l.quantity
    return total.quantize(Decimal('0.01'))


@login_required
def project_detail(request, pk):
    """项目材料成本：按物料汇总 + 明细 + 关联生产领料；页面内可直接领料"""
    project = get_object_or_404(Project, pk=pk)
    order, form, formset, approval_form = _project_issue_context(request, project)
    return render(request, 'inventory/projects/project_detail.html',
                  _project_detail_context(project, extra={
                      'issue_form': form,
                      'issue_formset': formset,
                      'approval_form': approval_form,
                  }, user=request.user))


def _doc_missing_count(project):
    """还有多少类资料没上传（用于项目页上的红点提示）"""
    from .models import DocType, ProjectDocument
    have = set(project.documents.values_list('doc_type', flat=True))
    return len([dt for dt in DocType if dt.value not in have])


def _project_detail_context(project, extra=None, user=None):
    """项目详情页的上下文（领料页出错回显时也复用）"""
    project.manager_name = _display_name(project.manager)
    orders = list(project.outbound_orders
                  .filter(outbound_type=OutboundKind.PROJECT)
                  .select_related('device', 'customer', 'operator', 'receiver')
                  .order_by('-outbound_date', '-id'))
    for o in orders:
        o.receiver_name = _display_name(o.receiver)
        o.customer_name = o.customer.name if o.customer_id else ''

    show_cost = bool(user and user.can_view_purchase_price())
    # 按物料汇总
    agg = OrderedDict()
    for o in orders:
        for l in o.lines.select_related('item'):
            if not show_cost:
                continue
            unit, src = _line_unit_cost(l)
            amount = (unit * l.quantity).quantize(Decimal('0.01'))
            row = agg.setdefault(l.item_id, {
                'item': l.item, 'qty': 0, 'cost': Decimal('0'),
                'sources': set(), 'devices': set(), 'price_dates': set(),
            })
            row['qty'] += l.quantity
            row['cost'] += amount
            row['sources'].add(src)
            row['price_dates'].add(o.outbound_date)
            if o.device:
                row['devices'].add(o.device.name)
    item_rows = list(agg.values())
    for r in item_rows:
        r['sources'] = '、'.join(sorted(r['sources']))
        date_labels = [d.isoformat() for d in sorted(r.pop('price_dates'))]
        r['price_dates'] = '、'.join(date_labels[:3])
        if len(date_labels) > 3:
            r['price_dates'] += f' 等{len(date_labels)}个日期'
        r['devices'] = '、'.join(sorted(r['devices'])) or '-'
        r['avg_price'] = (r['cost'] / r['qty']).quantize(Decimal('0.01')) if r['qty'] else 0

    # 该项目下的生产领料（组装单）
    assemblies = (AssemblyOrder.objects.filter(project=project)
                  .select_related('product', 'operator'))
    material_rows = []
    for a in assemblies if show_cost else ():
        for r in a.material_rows():
            component = r['component']
            price = latest_purchase_reference(
                component.id, as_of_date=a.assemble_date)
            price_source = '生产日最近采购参考价' if price is not None else '物料档案价'
            if price is None:
                price = component.purchase_price
            if price is None:
                price_source = '无价格'
            price_date = component.purchase_price_date
            material_rows.append({
                'order': a, 'component': r['component'],
                'required': r['required'], 'price': price,
                'price_source': price_source, 'price_date': price_date,
                'amount': ((price or 0) * r['required']).quantize(Decimal('0.01')),
            })

    material_cost = sum((r['cost'] for r in item_rows), Decimal('0'))
    assembly_cost = sum((r['amount'] for r in material_rows), Decimal('0'))

    # 按分类汇总，方便看成本构成
    by_category = OrderedDict()
    for r in item_rows:
        key = r['item'].category.name
        by_category[key] = by_category.get(key, Decimal('0')) + r['cost']

    total = material_cost + assembly_cost
    by_category = [(k, v, (v / total * 100).quantize(Decimal('0.1')) if total else 0)
                   for k, v in by_category.items()]

    # 合同/回款/开票：只有有权限的人才能看到（按项目逐个判断）
    show_amount = bool(user and user.can_view_project_amount(project))
    project_receipts = list(
        project.receipts.select_related('operator')) if show_amount else []
    for receipt in project_receipts:
        receipt.operator_display = _display_name(receipt.operator)
    ctx = {
        'project': project,
        'devices': list(project.devices.all()),
        'orders': orders,
        'item_rows': item_rows,
        'material_rows': material_rows,
        'by_category': by_category,
        'total_cost': total if show_cost else None,
        'material_cost': material_cost if show_cost else None,
        'assembly_cost': assembly_cost if show_cost else None,
        'show_cost': show_cost,
        'total_qty': sum((r['qty'] for r in item_rows), 0),
        'device_form': ProjectDeviceForm(),
        'show_amount': show_amount,
        'invoices': list(project.invoices.all()) if show_amount else [],
        'project_receipts': project_receipts,
        'doc_missing': _doc_missing_count(project),
    }
    if extra:
        ctx.update(extra)
    return ctx
