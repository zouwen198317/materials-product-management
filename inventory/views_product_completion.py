from decimal import Decimal
from pathlib import PurePosixPath
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from accounts.departments import DEPARTMENT_LABELS, can_manage_product_delivery, departments_for_user
from accounts.models import PermissionGrant, Role

from .models import (CompletionStage as Stage, Customer, CustomerOrder, CustomerOrderStatus,
                     Item, ItemKind, OutboundKind, OutboundOrder, ProductCompletionAttachment,
                     ProductCompletionCheck, ProductCompletionPlan, StockLedger)
from .product_shipping import completion_plans, plan_shipment_label
from .order_department_work import document_states, may_view_document
from .table_services import audit
from .views import _today


STAGES = {
    'procurement': (Stage.NEED_PURCHASE, Stage.ORDERED, Stage.STOCK_READY),
    'production': (Stage.SCHEDULED, Stage.PRODUCED),
    'engineering': (Stage.TESTED, Stage.TEST_REPORT),
    'business': (Stage.BUSINESS_RECEIVED, Stage.DELIVERY_READY, Stage.CUSTOMER_SIGNED),
}
OWNERS = {stage: group for group, stages in STAGES.items() for stage in stages}
PREREQUISITES = {
    Stage.TEST_REPORT: (Stage.TESTED,),
    Stage.BUSINESS_RECEIVED: (Stage.PRODUCED, Stage.TESTED),
    Stage.CUSTOMER_SIGNED: (Stage.DELIVERY_READY,),
}
CUSTOMER_DOCUMENTS = (Stage.DELIVERY_READY, Stage.CUSTOMER_SIGNED)
DATE_FIELD = forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'})
MAX_FILE_SIZE = 25 * 1024 * 1024


def can_manage_completion_plan(user):
    return can_manage_product_delivery(user)


def can_view_customer_documents(user):
    return not user.is_factory_purchase_only and (
        user.is_finance_role or user.can_view_sales_amount() or can_manage_completion_plan(user))


def can_update_stage(user, stage):
    if user.is_admin_role:
        return True
    owner = OWNERS[stage]
    if owner == 'business':
        return can_manage_completion_plan(user) and (stage not in CUSTOMER_DOCUMENTS or can_view_customer_documents(user))
    grant = {'production': PermissionGrant.PRODUCTION, 'procurement': PermissionGrant.PURCHASE,
             'engineering': PermissionGrant.ENGINEERING}[owner]
    return user.has_grant(grant) or (user.role != Role.VIEWER and owner in departments_for_user(user))


def _require_site():
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        raise Http404


class OrderChoice(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f'{obj.order_no} · {obj.customer.name} · {obj.get_status_display()}'


class DeliveryChoice(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f'{obj.delivery_no or obj.order_no} · {obj.customer.name} · {obj.outbound_date:%Y-%m-%d}'


class PlanForm(forms.ModelForm):
    order = OrderChoice(queryset=CustomerOrder.objects.none(), label='关联客户订单', required=False)
    delivery = DeliveryChoice(queryset=OutboundOrder.objects.none(), label='关联送货单', required=False)

    class Meta:
        model = ProductCompletionPlan
        fields = ('batch_name', 'customer', 'purpose', 'quantity', 'due_date', 'order', 'delivery', 'note')
        widgets = {'due_date': DATE_FIELD, 'note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, product, **kwargs):
        super().__init__(*args, **kwargs)
        self.product = product
        orders = CustomerOrder.objects.filter(lines__product=product).exclude(status=CustomerOrderStatus.CANCELLED)
        deliveries = OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE, lines__item=product, customer__isnull=False)
        if self.instance.pk:
            orders = CustomerOrder.objects.filter(Q(pk=self.instance.order_id) | Q(pk__in=orders.values('pk')))
        self.fields['order'].queryset = orders.select_related('customer').distinct()
        self.fields['delivery'].queryset = deliveries.select_related('customer').distinct()
        self.fields['customer'].queryset = Customer.objects.filter(Q(is_active=True) | Q(pk=self.instance.customer_id))
        self.fields['customer'].widget.attrs['data-quick-table'] = 'customers'
        self.fields['due_date'].initial = _today
        if self.instance.pk and self.instance.checks.filter(Q(checked=True) | Q(files__isnull=False)).exists():
            for name in ('customer', 'order', 'purpose', 'quantity'):
                self.fields[name].disabled = True
            if self.instance.checks.filter(stage=Stage.CUSTOMER_SIGNED, checked=True).exists():
                self.fields['delivery'].disabled = True

    def clean(self):
        cleaned = super().clean()
        customer, order, delivery = (cleaned.get(name) for name in ('customer', 'order', 'delivery'))
        if customer and order and order.customer_id != customer.pk:
            self.add_error('order', '订单客户必须与计划客户一致。')
        if customer and delivery and delivery.customer_id != customer.pk:
            self.add_error('delivery', '送货单客户必须与计划客户一致。')
        elif order and delivery and delivery.sales_order_no and delivery.sales_order_no != order.order_no:
            self.add_error('delivery', '送货单关联的客户订单与计划不一致。')
        return cleaned


class CheckForm(forms.ModelForm):
    attachment = forms.FileField(label='上传文件或图片', required=False, max_length=255)

    class Meta:
        model = ProductCompletionCheck
        fields = ('checked', 'event_date', 'note')
        widgets = {'event_date': DATE_FIELD, 'note': forms.Textarea(attrs={'rows': 2})}

    def __init__(self, *args, plan, stage, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan = plan
        self.stage = stage
        self.fields['checked'].label = Stage(stage).label
        if self.instance.pk and not self.instance.checked:
            self.fields['event_date'].initial = _today

    def clean_attachment(self):
        upload = self.cleaned_data['attachment']
        if upload and not 0 < upload.size <= MAX_FILE_SIZE:
            raise forms.ValidationError('请选择非空文件，单个文件最多 25 MB。')
        if upload and self.instance.pk and self.instance.files.count() >= 20:
            raise forms.ValidationError('本节点附件已达 20 份。')
        return upload

    def clean(self):
        cleaned = super().clean()
        recorded = set(self.plan.checks.filter(checked=True).values_list('stage', flat=True))
        if cleaned.get('checked'):
            missing = set(PREREQUISITES.get(self.stage, ())) - recorded
            if missing:
                labels = '、'.join(Stage(s).label for s in Stage.values if s in missing)
                self.add_error('checked', f'请先确认：{labels}。')
            today = _today()
            when = cleaned.get('event_date') or today
            if when > today:
                self.add_error('event_date', '实际确认日期不能晚于今天。')
            elif 'event_date' in cleaned:
                cleaned['event_date'] = when
            if self.stage == Stage.TEST_REPORT and not cleaned.get('attachment') and not (
                self.instance.pk and self.instance.files.exists()
            ):
                self.add_error('attachment', '请先上传测试报告。')
        else:
            for stage, requirements in PREREQUISITES.items():
                if self.stage in requirements and stage in recorded:
                    self.add_error('checked', f'请先取消「{Stage(stage).label}」。')
            if 'event_date' in cleaned:
                cleaned['event_date'] = None
        return cleaned


def material_snapshot(plan):
    bom = list(plan.product.bom_lines.select_related('component'))
    stock = dict(StockLedger.objects.filter(item_id__in=[line.component_id for line in bom])
                 .values('item_id').annotate(total=Sum('change_qty')).values_list('item_id', 'total'))
    rows = []
    for line in bom:
        required = line.quantity * plan.quantity
        available = stock.get(line.component_id, Decimal(0))
        rows.append({'item': line.component, 'per_unit': line.quantity, 'required': required,
                     'available': available, 'shortage': max(required - max(available, Decimal(0)), Decimal(0))})
    return rows


def _detail_url(plan, stage=''):
    url = reverse('product_completion_detail', args=[plan.product_id, plan.pk])
    return f'{url}#{stage}' if stage else url


TEST_STATUS = {'pending': '待测试通过', 'report': '待归档报告', 'done': '报告已归档'}


@login_required
@require_safe
def test_list(request):
    _require_site()
    if not may_view_document(request.user, 'engineering'):
        raise PermissionDenied('没有查看工程测试列表的权限。')
    keyword = request.GET.get('q', '').strip()[:200]
    status = request.GET.get('status', '')
    if status not in TEST_STATUS:
        status = ''
    checks = ProductCompletionCheck.objects.filter(plan_id=OuterRef('pk'), checked=True)
    plans = (ProductCompletionPlan.objects.filter(cancelled=False, product__kind=ItemKind.FINISHED)
             .select_related('product', 'order', 'customer')
             .annotate(test_passed=Exists(checks.filter(stage=Stage.TESTED)),
                       report_filed=Exists(checks.filter(stage=Stage.TEST_REPORT)))
             .order_by('report_filed', 'due_date', '-pk'))
    if keyword:
        plans = plans.filter(Q(batch_name__icontains=keyword) | Q(product__code__icontains=keyword)
            | Q(product__name__icontains=keyword) | Q(product__model_no__icontains=keyword)
            | Q(order__order_no__icontains=keyword) | Q(customer__name__icontains=keyword))
    if status == 'pending':
        plans = plans.filter(test_passed=False)
    elif status == 'report':
        plans = plans.filter(test_passed=True, report_filed=False)
    elif status == 'done':
        plans = plans.filter(test_passed=True, report_filed=True)

    params = urlencode({'q': keyword, 'status': status})
    fmt = request.GET.get('format')
    page = None if fmt in ('xlsx', 'print') else Paginator(plans, 25).get_page(request.GET.get('page'))
    rows = []
    for plan in plans.iterator() if page is None else page:
        stage = Stage.TEST_REPORT if plan.test_passed else Stage.TESTED
        label = TEST_STATUS['pending' if not plan.test_passed else 'done' if plan.report_filed else 'report']
        rows.append({'plan': plan, 'label': label, 'url': _detail_url(plan, stage)})
    if fmt == 'xlsx':
        from openpyxl import Workbook
        from .views import _excel_response, _write_header
        from .views_tables import excel_value

        book = Workbook()
        sheet = book.active
        sheet.title = '产品测试'
        _write_header(sheet, ('产品编码', '产品名称', '批次', '客户', '订单号', '计划日期', '测试状态'), [22] * 7)
        for row in rows:
            plan = row['plan']
            sheet.append([excel_value(value) for value in (plan.product.code, plan.product.name,
                plan.batch_name, plan.customer.name, plan.order and plan.order.order_no, plan.due_date, row['label'])])
        return _excel_response(book, '产品测试.xlsx')
    return render(request, 'inventory/production/test_list.html', {
        'rows': rows, 'q': keyword, 'status': status, 'status_choices': TEST_STATUS.items(),
        'page': page, 'page_query': params, 'printing': fmt == 'print',
    })


@login_required
@require_http_methods(['GET', 'POST'])
def create_plan(request, pk):
    _require_site()
    product = get_object_or_404(Item, pk=pk, kind=ItemKind.FINISHED, is_active=True)
    source_id = request.GET.get('customer_order')
    if source_id is not None:
        if not (may_view_document(request.user, 'engineering') and can_update_stage(request.user, Stage.TESTED)):
            raise PermissionDenied
        if not source_id.isascii() or not source_id.isdecimal() or len(source_id) > 18:
            raise Http404
        return create_order_test_plan(request, product, source_id)
    if not can_manage_completion_plan(request.user):
        raise PermissionDenied
    form = PlanForm(request.POST if request.method == 'POST' else None, product=product)
    if request.method == 'POST' and form.is_valid():
        plan = form.save(commit=False)
        plan.product = product
        plan.created_by = request.user
        plan.save()
        messages.success(request, '已建立产品完成计划。')
        return redirect(_detail_url(plan))
    return render(request, 'inventory/production/completion_create.html', {'form': form, 'product': product})


class OrderTestPlanForm(forms.Form):
    batch_name = forms.CharField(label='批次 / 计划名称', max_length=100)
    due_date = forms.DateField(label='要求完成日期', widget=DATE_FIELD)
    note = forms.CharField(label='测试要求 / 备注', max_length=2000, required=False,
                           widget=forms.Textarea(attrs={'rows': 3}))


@transaction.atomic
def create_order_test_plan(request, product, source_id):
    posted = request.method == 'POST'
    source = CustomerOrder.objects.select_for_update() if posted else CustomerOrder.objects.all()
    order = get_object_or_404(source, pk=source_id, status__in=document_states('engineering'))
    quantity = order.lines.filter(product=product).aggregate(qty=Sum('quantity'))['qty']
    if not quantity:
        raise Http404
    existing = order.completion_plans.filter(product=product, purpose=ProductCompletionPlan.Purpose.FORMAL,
                                            cancelled=False).first()
    if existing:
        return redirect(_detail_url(existing, Stage.TESTED))
    schedule = order.production_schedules.filter(product=product).exclude(status='cancelled').first()
    form = OrderTestPlanForm(request.POST if posted else None, initial={
        'batch_name': f'{order.order_no} · 工程测试', 'due_date': schedule.due_date if schedule else _today()})
    if posted and form.is_valid():
        if quantity >= Decimal('1000000000'):
            form.add_error(None, '订单数量超出单个测试计划上限。')
        else:
            plan = ProductCompletionPlan.objects.create(product=product, customer=order.customer, order=order,
                quantity=quantity, purpose=ProductCompletionPlan.Purpose.FORMAL,
                created_by=request.user, **form.cleaned_data)
            audit(request.user, '产品完成计划', '订单转工程测试', [plan.pk], customer_order=order.order_no)
            messages.success(request, '已建立工程测试计划。')
            return redirect(_detail_url(plan, Stage.TESTED))
    return render(request, 'inventory/production/completion_create.html',
                  {'form': form, 'product': product, 'source_order': order, 'test_quantity': quantity})


def _store_check(form, user):
    record = form.save(commit=False)
    record.updated_by = user
    record.save()
    upload = form.cleaned_data.get('attachment')
    if upload:
        name = PurePosixPath(upload.name.replace('\\', '/')).name
        evidence = ProductCompletionAttachment(checkpoint=record, uploaded_by=user,
            original_name=''.join(char for char in name if char.isprintable())[:255] or '附件', file=upload)
        try:
            evidence.save()
        except Exception:
            if evidence.file._committed:
                evidence.file.delete(save=False)
            raise


@login_required
@require_http_methods(['GET', 'POST'])
def plan_detail(request, pk, plan_id):
    _require_site()
    user = request.user
    can_manage = can_manage_completion_plan(user)
    source = completion_plans().select_related('product', 'customer', 'order', 'delivery')
    editing = None
    header_form = None
    invalid_form = None
    if request.method == 'POST':
        action = request.POST.get('action')
        with transaction.atomic():
            plan = get_object_or_404(source.select_for_update(of=('self',)), pk=plan_id, product_id=pk)
            if action == 'header' and can_manage and not plan.cancelled:
                header_form = PlanForm(request.POST, instance=plan, product=plan.product)
                if header_form.is_valid():
                    header_form.save()
                    messages.success(request, '已更新计划资料。')
                    return redirect(_detail_url(plan))
                plan.refresh_from_db()
            elif action == 'cancel' and can_manage and not plan.cancelled:
                if plan.checks.filter(stage=Stage.CUSTOMER_SIGNED, checked=True).exists():
                    messages.error(request, '客户已回签，须先更正回签状态才能取消。')
                else:
                    plan.cancelled = True
                    plan.save(update_fields=['cancelled', 'updated_at'])
                    messages.success(request, '计划已取消，原记录和附件已保留。')
                return redirect(_detail_url(plan))
            elif action in OWNERS and not plan.cancelled and can_update_stage(user, action):
                editing = action
                record = plan.checks.filter(stage=action).first() or ProductCompletionCheck(plan=plan, stage=action)
                invalid_form = CheckForm(request.POST, request.FILES, instance=record, plan=plan, stage=action, prefix=action)
                if invalid_form.is_valid():
                    _store_check(invalid_form, user)
                    messages.success(request, '已保存节点。')
                    return redirect(_detail_url(plan, action))
            else:
                raise PermissionDenied('没有修改此计划节点的权限。')
    else:
        plan = get_object_or_404(source, pk=plan_id, product_id=pk)

    commercial = can_view_customer_documents(user)
    attachments = ProductCompletionAttachment.objects.all()
    if not commercial:
        attachments = attachments.exclude(checkpoint__stage__in=CUSTOMER_DOCUMENTS)
    records = {record.stage: record for record in plan.checks.select_related('updated_by').prefetch_related(
        Prefetch('files', queryset=attachments))}
    signed = plan.signed
    shipping_label, shipping_badge = plan_shipment_label(plan)
    materials = material_snapshot(plan)
    printing = request.GET.get('format') == 'print'
    groups = []
    for owner, stages in STAGES.items():
        rows = []
        for stage in stages:
            record = records.get(stage)
            rows.append({'code': stage.value, 'label': stage.label, 'record': record,
                         'note_visible': commercial or stage not in CUSTOMER_DOCUMENTS,
                         'editing': editing == stage, 'files': record.files.all() if record else (),
                         'form': (invalid_form if editing == stage else CheckForm(
                             instance=record, plan=plan, stage=stage, prefix=stage))
                         if not printing and not plan.cancelled and can_update_stage(user, stage) else None})
        groups.append({'name': DEPARTMENT_LABELS[owner], 'rows': rows})

    if request.GET.get('format') == 'xlsx':
        return _export_plan(plan, materials, groups)
    can_edit = can_manage and not plan.cancelled and not printing
    return render(request, 'inventory/production/completion_detail.html', {
        'plan': plan, 'groups': groups, 'materials': materials, 'printing': printing, 'signed': signed,
        'shipping_label': shipping_label, 'shipping_badge': shipping_badge,
        'late': not plan.cancelled and not signed and plan.due_date < _today(),
        'header_form': (header_form if header_form is not None else PlanForm(instance=plan, product=plan.product)) if can_edit else None,
        'can_cancel': can_edit and not signed, 'header_editing': header_form is not None,
        'can_open_testing': may_view_document(user, 'engineering'),
    })


def _export_plan(plan, materials, groups):
    from openpyxl import Workbook
    from .views import _excel_response, _write_header
    from .views_tables import excel_value

    book = Workbook()
    sheet = book.active
    sheet.title = '完成计划'
    _write_header(sheet, ('产品', '批次', '客户', '用途', '计划数量', '交期', '客户订单号', '送货单号', '备注', '出货状态'), [22] * 10)
    sheet.append([excel_value(value) for value in (plan.product.name, plan.batch_name, plan.customer.name,
        plan.get_purpose_display(), plan.quantity, plan.due_date, plan.order and plan.order.order_no,
        plan.delivery and (plan.delivery.delivery_no or plan.delivery.order_no), plan.note, plan_shipment_label(plan)[0])])
    sheet = book.create_sheet('计划节点')
    _write_header(sheet, ('部门', '节点', '确认状态', '日期', '经办人', '备注'), [22] * 6)
    for group in groups:
        for row in group['rows']:
            record = row['record']
            sheet.append([excel_value(value) for value in (group['name'], row['label'],
                '已确认' if record and record.checked else '未确认', record and record.event_date,
                str(record.updated_by) if record and record.updated_by else '',
                record.note if record and row['note_visible'] else '')])
    sheet = book.create_sheet('物料核对')
    _write_header(sheet, ('编码', '物料', '单位', '单件用量', '本批需求', '当前库存', '当前缺口'), [18] * 7)
    for row in materials:
        sheet.append([excel_value(value) for value in (row['item'].code, row['item'].name, row['item'].unit,
            row['per_unit'], row['required'], row['available'], row['shortage'])])
    return _excel_response(book, f'产品完成计划-{plan.pk}.xlsx')


@login_required
@require_safe
def download_attachment(request, pk, plan_id, attachment_id):
    _require_site()
    record = get_object_or_404(ProductCompletionAttachment.objects.select_related('checkpoint'), pk=attachment_id,
                               checkpoint__plan_id=plan_id, checkpoint__plan__product_id=pk)
    if record.checkpoint.stage in CUSTOMER_DOCUMENTS and not can_view_customer_documents(request.user):
        raise PermissionDenied('此客户凭证仅对授权账号开放。')
    try:
        stream = record.file.open('rb')
    except FileNotFoundError as exc:
        raise Http404('附件文件不存在。') from exc
    response = FileResponse(stream, as_attachment=True, filename=record.original_name, content_type='application/octet-stream')
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
