from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from .models import CustomerOrderLine, CustomerPurchasePlan, Item, ItemKind
from .product_shipping import FORMAL_ORDER_STATES, formal_sales_lines
from .table_registry import can_write
from .table_services import audit
from .views import _today


KEY = 'customer-purchase-plans'
ZERO = Decimal(0)
HEADERS = ('序号', '客户', '产品编码', '客户产品编码', '旧产品编码', '产品名称', '规格型号', '单位',
           '需求汇总', '已制单数', '未交数', '查看状态')


class PlanFilter(forms.Form):
    q = forms.CharField(label='客户／计划号／产品名称', max_length=160, required=False)
    code = forms.CharField(label='产品编码', max_length=80, required=False)
    legacy = forms.CharField(label='旧产品编码', max_length=80, required=False)
    start = forms.DateField(label='创建日期从', required=False, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    end = forms.DateField(label='创建日期至', required=False, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    period = forms.DateField(label='计划交货期', required=False, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    status = forms.ChoiceField(label='计划状态', required=False,
        choices=[('', '未关闭计划'), *CustomerPurchasePlan.Status.choices, ('all', '全部状态')])

    def clean(self):
        data = super().clean()
        if data.get('start') and data.get('end') and data['start'] > data['end']:
            self.add_error('end', '不能早于开始日期。')
        if data.get('period') and not 1900 <= data['period'].year <= 2099:
            self.add_error('period', '计划交货期须在 1900 至 2099 年之间。')
        return data


def plan_progress(plans):
    lines = list(CustomerOrderLine.objects.filter(purchase_plan__in=[plan.pk for plan in plans],
        order__status__in=FORMAL_ORDER_STATES, product__kind=ItemKind.FINISHED,
        order__customer_id=F('purchase_plan__customer_id'), product_id=F('purchase_plan__product_id'))
        .exclude(po_state=CustomerOrderLine.POState.CANCELLED)
        .values_list('purchase_plan_id', 'order__order_no', 'order__customer_id', 'product_id', 'quantity'))
    shipped = {}
    if lines:
        shipped = {(number, customer, product): quantity for number, customer, product, quantity in
            formal_sales_lines().filter(order__sales_order_no__in={line[1] for line in lines},
                item_id__in={line[3] for line in lines}).order_by()
            .values_list('order__sales_order_no', 'order__customer_id', 'item_id').annotate(quantity=Sum('quantity'))}
    totals = defaultdict(lambda: (ZERO, ZERO))
    for plan_id, number, customer, product, quantity in lines:
        ordered, delivered = totals[plan_id]
        key = (number, customer, product)
        assigned = min(quantity, shipped.get(key, ZERO))
        shipped[key] = shipped.get(key, ZERO) - assigned
        totals[plan_id] = ordered + quantity, delivered + assigned
    return totals


def _plans():
    return CustomerPurchasePlan.objects.select_related('customer', 'product', 'viewed_by').order_by(
        'customer__name', 'product__code', 'expected_date', 'pk')


def _period(anchor, monthly):
    beginning = anchor.replace(day=1) if monthly else anchor - timedelta(days=anchor.weekday())
    if monthly:
        following = (beginning + timedelta(days=32)).replace(day=1)
    else:
        following = beginning + timedelta(days=7)
    return beginning, following


def _group(plans, progress, days):
    groups = {}
    for plan in plans:
        spec = plan.specification or plan.product.material_specification
        key = (plan.customer_id, plan.product_id, plan.customer_code or '', plan.legacy_code or '', spec, plan.status == plan.Status.CLOSED)
        row = groups.setdefault(key, {'plan': plan, 'spec': spec, 'closed': key[-1], 'days': defaultdict(lambda: ZERO),
            'quantity': ZERO, 'ordered': ZERO, 'pending': ZERO, 'viewed': 0, 'plans': []})
        ordered, shipped = progress.get(plan.pk, (ZERO, ZERO))
        plan.ordered, plan.shipped = ordered, shipped
        plan.pending = max(ZERO, plan.quantity - shipped)
        row['days'][plan.expected_date] += plan.quantity
        row['quantity'] += plan.quantity
        row['ordered'] += ordered
        row['pending'] += plan.pending
        row['viewed'] += bool(plan.viewed_at)
        row['plans'].append(plan)
    for number, row in enumerate(groups.values(), 1):
        plan = row['plan']
        row['cells'] = (number, plan.customer.name, plan.product.code, plan.customer_code, plan.legacy_code,
            plan.product.name, row['spec'], plan.product.unit, row['quantity'], row['ordered'], row['pending'],
            ('已关闭 · ' if row['closed'] else '') + f"{row['viewed']}/{len(row['plans'])} 已查看")
        row['day_cells'] = [(day, row['days'].get(day)) for day in days]
    return list(groups.values())


def _export(rows, days, plans):
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('产品计划汇总')
    sheet.freeze_panes = 'D2'
    sheet.append([*HEADERS, *(day.isoformat() for day in days)])

    def literal(ws, value):
        cell = WriteOnlyCell(ws, value=value)
        if isinstance(value, str):
            cell.data_type = 's'
        return cell

    for row in rows:
        sheet.append([*(literal(sheet, value) for value in row['cells']), *(value for _, value in row['day_cells'])])
    detail = workbook.create_sheet('客户计划明细')
    detail.append(['客户计划号', '客户', '产品编码', '客户产品编码', '旧产品编码', '产品名称', '规格型号', '单位',
        '创建时间', '预计交货日', '需求数', '已制单数', '已交数', '未交数', '计划状态', '查看时间', '备注'])
    for plan in plans:
        detail.append([literal(detail, value) for value in (plan.reference, plan.customer.name, plan.product.code,
            plan.customer_code, plan.legacy_code, plan.product.name, plan.specification or plan.product.material_specification,
            plan.product.unit, plan.created_at.isoformat(sep=' ', timespec='seconds') if plan.created_at else '',
            plan.expected_date, plan.quantity, plan.ordered, plan.shipped, plan.pending, plan.get_status_display(),
            plan.viewed_at.isoformat(sep=' ', timespec='seconds') if plan.viewed_at else '', plan.note)])
    stream = BytesIO()
    workbook.save(stream)
    stream.seek(0)
    return FileResponse(stream, as_attachment=True, filename='客户采购计划.xlsx',
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _pk(value):
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 18:
        raise Http404
    return int(value)


@require_http_methods(['GET', 'POST'])
def plan_list(request, table):
    from .views_tables import make_form

    writable = can_write(request.user, table)
    list_url = reverse('table_page', args=[KEY])
    query = request.GET.copy()
    for name in ('edit', 'plan', 'page', 'format'):
        query.pop(name, None)
    back_url = f'{list_url}?{query.urlencode()}'
    edit = request.GET.get('edit')
    detail_id = request.GET.get('plan')
    selected = get_object_or_404(_plans(), pk=_pk(detail_id)) if detail_id is not None else None
    editor = None
    if edit is not None or request.method == 'POST':
        if not writable:
            raise PermissionDenied
        action = request.POST.get('action', 'save')
        with transaction.atomic():
            queryset = CustomerPurchasePlan.objects
            if request.method == 'POST':
                queryset = queryset.select_for_update()
            if action == 'view' and selected and request.method == 'POST':
                plan = get_object_or_404(queryset, pk=selected.pk)
                if not plan.viewed_at:
                    plan.viewed_at, plan.viewed_by = timezone.now(), request.user
                    plan.save(update_fields=['viewed_at', 'viewed_by'])
                    audit(request.user, KEY, '标记已查看', [plan.pk])
                return redirect(f'{list_url}?{_query_params(query, plan=plan.pk)}')
            if action == 'delete' and selected and request.method == 'POST':
                if not request.user.can_delete():
                    raise PermissionDenied
                plan = get_object_or_404(queryset, pk=selected.pk)
                if plan.order_lines.exists():
                    messages.error(request, '已有来源订单，请关闭计划并保留记录。')
                    return redirect(f'{list_url}?{_query_params(query, plan=plan.pk)}')
                entry = (plan.pk, plan.reference)
                plan.delete()
                audit(request.user, KEY, 'delete', [entry[0]], reference=entry[1])
                messages.success(request, '已删除客户采购计划。')
                return redirect(back_url)
            if edit is None or action != 'save':
                raise Http404
            instance = None if edit == 'new' else get_object_or_404(queryset, pk=_pk(edit))
            before = queryset.get(pk=instance.pk) if instance else None
            editor = make_form(table, KEY, request.user, request.POST if request.method == 'POST' else None,
                               instance, {'expected_date': _today()} if instance is None else None)
            if request.method == 'POST' and editor.is_valid():
                plan = editor.save(commit=False)
                try:
                    if before:
                        plan.validate_order_identity(before)
                    if not Item.objects.select_for_update().filter(pk=plan.product_id, kind=ItemKind.FINISHED, is_active=True).exists():
                        raise ValidationError('该产品已停用或不再属于产品档案。')
                except ValidationError as exc:
                    editor.add_error(None, exc)
                else:
                    plan.save()
                    audit(request.user, KEY, 'edit' if before else 'create', [plan.pk], reference=plan.reference,
                          changes={field: {'before': str(getattr(before, field, '')), 'after': str(getattr(plan, field))}
                                   for field in editor.changed_data})
                    messages.success(request, '客户采购计划已保存。')
                    return redirect(f'{list_url}?{_query_params(query, plan=plan.pk)}')

    monthly = request.GET.get('view') == 'month'
    filters = request.GET.copy()
    filters.setdefault('period', _today().isoformat())
    form = PlanFilter(filters)
    plans = []
    beginning, following = _period(_today(), monthly)
    if form.is_valid():
        data = form.cleaned_data
        beginning, following = _period(data['period'] or _today(), monthly)
        qs = _plans().filter(expected_date__gte=beginning, expected_date__lt=following)
        if data['q']:
            qs = qs.filter(Q(reference__icontains=data['q']) | Q(customer__name__icontains=data['q']) |
                           Q(product__name__icontains=data['q']) | Q(specification__icontains=data['q']))
        if data['code']:
            qs = qs.filter(Q(product__code__icontains=data['code']) | Q(customer_code__icontains=data['code']))
        if data['legacy']:
            qs = qs.filter(legacy_code__icontains=data['legacy'])
        if data['start']:
            qs = qs.filter(created_at__date__gte=data['start'])
        if data['end']:
            qs = qs.filter(created_at__date__lte=data['end'])
        if not data['status']:
            qs = qs.exclude(status=CustomerPurchasePlan.Status.CLOSED)
        elif data['status'] != 'all':
            qs = qs.filter(status=data['status'])
        plans = list(qs)
    progress = plan_progress([*plans, *([selected] if selected else [])])
    if selected:
        selected.ordered, selected.shipped = progress.get(selected.pk, (ZERO, ZERO))
        selected.pending = max(ZERO, selected.quantity - selected.shipped)
    days = [beginning + timedelta(days=offset) for offset in range((following - beginning).days)]
    rows = _group(plans, progress, days)
    mode = request.GET.get('format') if not form.errors else ''
    if mode == 'xlsx':
        return _export(rows, days, plans)
    page = Paginator(rows, 40).get_page(request.GET.get('page'))

    def link(**values):
        return '?' + _query_params(query, **values)

    return render(request, 'inventory/sales/customer_purchase_plans.html', {
        'headers': HEADERS, 'rows': rows if mode == 'print' else page.object_list, 'page': page, 'days': days,
        'beginning': beginning, 'ending': following - timedelta(days=1), 'filter': form, 'monthly': monthly,
        'editor': editor, 'selected': selected, 'writable': writable, 'can_delete': request.user.can_delete(),
        'linked_lines': selected.order_lines.select_related('order').order_by('-order_id') if selected else (),
        'base_query': query.urlencode(), 'back_url': back_url, 'printing': mode == 'print',
        'week_url': link(view='week'), 'month_url': link(view='month'),
        'previous_period': link(period=(beginning - timedelta(days=1)).isoformat()),
        'next_period': link(period=following.isoformat()),
    })


def _query_params(query, **values):
    params = query.copy()
    for name, value in values.items():
        params[name] = value
    return params.urlencode()
