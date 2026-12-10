"""Customer orders: sampling and commercial status without stock movement."""
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import DecimalField, F, Q, Sum, Value
from django.forms import inlineformset_factory
from django.db.models import ExpressionWrapper
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.db.models.functions import Coalesce
from django.utils.dateparse import parse_date

from .internal_notices import customer_order_saved
from .product_shipping import FORMAL_ORDER_STATES, formal_sales_lines, sales_lines

from .models import (
    Customer, CustomerOrder, CustomerOrderLine, CustomerOrderStatus, CustomerPurchasePlan, DocSequence,
    Item, ItemKind, OutboundKind, OutboundLine, OutboundOrder,
)

ORDER_PO_FIELDS = ('customer_po_no', 'source_no', 'document_type', 'customer_po_date', 'seller_name')
LINE_PO_FIELDS = ('customer_line_no', 'customer_item_code', 'legacy_item_code', 'customer_item_spec',
                  'customer_model', 'requested_arrival', 'po_state')


class CustomerOrderForm(forms.ModelForm):
    class Meta:
        model = CustomerOrder
        fields = ('customer', 'status', 'order_date', 'delivery_due_date', 'operator_name', 'note', *ORDER_PO_FIELDS)
        widgets = {'note': forms.Textarea(attrs={'rows': 2}),
                   **{key: forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')
                      for key in ('delivery_due_date', 'customer_po_date')}}

    def __init__(self, *args, **kwargs):
        require_po = kwargs.pop('require_po', False)
        super().__init__(*args, **kwargs)
        self.fields['customer'].queryset = Customer.objects.filter(is_active=True)
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            status = self.instance.status if self.instance.pk else None
            self.fields['status'].choices = [choice for choice in CustomerOrderStatus.choices
                if choice[0] == status or choice[0] not in FULFILLED_STATES]
            if self.is_bound:
                for key in ORDER_PO_FIELDS:
                    if self.add_prefix(key) not in self.data and not (require_po and key == 'customer_po_no'):
                        self.fields.pop(key)
            if require_po:
                self.fields['customer_po_no'].required = True
        else:
            for key in ('delivery_due_date', *ORDER_PO_FIELDS):
                self.fields.pop(key)


class CustomerOrderLineForm(forms.ModelForm):
    force_save = False

    def has_changed(self):
        return self.force_save or super().has_changed()

    class Meta:
        model = CustomerOrderLine
        fields = ('product', 'quantity', 'unit_price', 'remark', *LINE_PO_FIELDS)
        widgets = {'requested_arrival': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')}

    def __init__(self, *args, **kwargs):
        show_price = kwargs.pop('show_price', True)
        super().__init__(*args, **kwargs)
        if not show_price:
            self.fields.pop('unit_price', None)
        from .line_forms import ItemSelect
        self.fields['product'].widget=ItemSelect()
        self.fields['product'].queryset = Item.objects.filter(
            kind=ItemKind.FINISHED, is_active=True).order_by('code')
        for key in LINE_PO_FIELDS:
            if (getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory' or
                    (self.is_bound and self.add_prefix(key) not in self.data)):
                self.fields.pop(key)

    def clean(self):
        data = super().clean()
        if (self.instance.pk and (self.instance.first_reply_at or self.instance.draft_delivery)
                and 'product' in self.changed_data and not data.get('DELETE')):
            self.add_error('product', '已登记交期的行不能更换产品，请关闭旧行并新增。')
        return data


class BaseCustomerOrderLines(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(form.instance.pk and (form.instance.first_reply_at or form.instance.draft_delivery)
               for form in self.deleted_forms):
            raise forms.ValidationError('已登记交期的行不能删除，请将客户订单行状态改为已关闭。')


CustomerOrderLineFormSet = inlineformset_factory(
    CustomerOrder, CustomerOrderLine, form=CustomerOrderLineForm,
    formset=BaseCustomerOrderLines, extra=3, can_delete=True,
)


def _can_manage_orders(user):
    return user.is_sales


FORMAL_SOURCES = (CustomerOrderStatus.QUOTATION, CustomerOrderStatus.SAMPLE_CONFIRMED)
FULFILLED_STATES = (CustomerOrderStatus.DELIVERED, CustomerOrderStatus.RECEIVED)


@login_required
@require_http_methods(['GET', 'POST'])
def customer_order_formalize(request, pk):
    from .table_services import audit

    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory' or not _can_manage_orders(request.user):
        return HttpResponseForbidden('无权确认正式订单')
    if request.method == 'GET':
        order = get_object_or_404(CustomerOrder.objects.select_related('customer').prefetch_related('lines__product'),
                                  pk=pk, status__in=FORMAL_SOURCES)
        return render(request, 'inventory/sales/order_formalize.html', {
            'order': order, 'show_amounts': request.user.can_view_sales_amount(), 'revision': order.updated_at.isoformat(),
        })
    with transaction.atomic():
        order = get_object_or_404(CustomerOrder.objects.select_for_update(), pk=pk)
        if order.status not in FORMAL_SOURCES:
            messages.info(request, '订单阶段已变化，请在原单核对。')
        elif request.POST.get('revision') != order.updated_at.isoformat():
            messages.error(request, '原单已变更，请重新打开并核对。')
            return redirect('customer_order_formalize', pk=pk)
        elif (not order.customer.is_active or not order.lines.exists() or
              order.lines.exclude(product__kind=ItemKind.FINISHED, product__is_active=True, quantity__gt=0).exists()):
            messages.error(request, '客户或产品不可用，或明细数量有误，请先修改原单。')
            return redirect('customer_order_detail', pk=pk)
        else:
            previous = order.status
            order.status = CustomerOrderStatus.FORMAL
            order.save(update_fields=['status', 'updated_at'])
            customer_order_saved(order, request.user, previous)
            audit(request.user, 'orders', '转正式订单', [pk], previous_status=previous, order_no=order.order_no)
            messages.success(request, '已转为正式订单，原单号和明细不变。')
    return redirect('customer_order_detail', pk=pk)


@login_required
def customer_order_list(request):
    status = request.GET.get('status', '')
    keyword = request.GET.get('q', '').strip()
    customer_id = request.GET.get('customer', '')
    if customer_id and not customer_id.isdigit():
        customer_id = ''
    date_from = parse_date(request.GET.get('from', ''))
    date_to = parse_date(request.GET.get('to', ''))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    orders = CustomerOrder.objects.exclude(status=CustomerOrderStatus.QUOTATION).select_related('customer', 'operator').prefetch_related(
        'lines__product')
    if status in CustomerOrderStatus.values:
        orders = orders.filter(status=status)
    if customer_id:
        orders = orders.filter(customer_id=customer_id)
    if date_from:
        orders = orders.filter(order_date__gte=date_from)
    if date_to:
        orders = orders.filter(order_date__lte=date_to)
    if keyword:
        orders = orders.filter(
            Q(order_no__icontains=keyword) |
            Q(customer__name__icontains=keyword) |
            Q(customer__short_name__icontains=keyword) |
            Q(note__icontains=keyword) |
            Q(lines__product__code__icontains=keyword) |
            Q(lines__product__name__icontains=keyword) |
            Q(lines__remark__icontains=keyword)
        ).distinct()

    visible_orders = list(orders[:500])
    show_amounts = request.user.can_view_sales_amount()
    order_nos = [order.order_no for order in visible_orders]
    delivery_totals = {}
    if order_nos and show_amounts:
        amount_expr = ExpressionWrapper(
            F('lines__quantity') * F('lines__unit_price'),
            output_field=DecimalField(max_digits=20, decimal_places=2),
        )
        zero = Value(0, output_field=DecimalField(max_digits=20, decimal_places=2))
        deliveries = (OutboundOrder.objects.filter(
            outbound_type=OutboundKind.SALE, sales_order_no__in=order_nos)
            .order_by().values('pk', 'sales_order_no', 'discount', 'received_amount')
            .annotate(subtotal=Coalesce(Sum(amount_expr), zero)))
        for delivery in deliveries:
            row = delivery_totals.setdefault(delivery['sales_order_no'], {
                'amount': 0, 'received': 0, 'count': 0,
            })
            amount = delivery['subtotal'] - delivery['discount']
            row['amount'] += amount
            row['received'] += delivery['received_amount']
            row['count'] += 1
    for order in visible_orders:
        totals = delivery_totals.get(order.order_no, {})
        order.delivery_amount = totals.get('amount', 0)
        order.delivery_received = totals.get('received', 0)
        order.delivery_count = totals.get('count', 0)
        order.delivery_unpaid = max(order.delivery_amount - order.delivery_received, 0)

    return render(request, 'inventory/sales/customer_order_list.html', {
        'orders': visible_orders, 'statuses': CustomerOrderStatus.choices,
        'selected_status': status,
        'keyword': keyword, 'selected_customer': customer_id,
        'customers': Customer.objects.filter(is_active=True).order_by('name'),
        'date_from': request.GET.get('from', ''),
        'date_to': request.GET.get('to', ''),
        'order_count': orders.count(),
        'delivery_amount': sum((o.delivery_amount for o in visible_orders), 0),
        'delivery_unpaid': sum((o.delivery_unpaid for o in visible_orders), 0),
        'show_amounts': show_amounts,
    })


@login_required
def customer_order_create(request):
    factory = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    receive_po = factory and request.GET.get('receive') == '1'
    from_plan = request.GET.get('plan') if factory else None
    return _order_editor(request, initial_status=CustomerOrderStatus.FORMAL if receive_po else None,
                         receive_po=receive_po, from_plan=from_plan)


@login_required
def quotation_create(request):
    return _order_editor(request, initial_status=CustomerOrderStatus.QUOTATION)


@login_required
def customer_order_detail(request, pk):
    return _order_editor(request, pk)


def _order_editor(request, pk=None, initial_status=None, receive_po=False, from_plan=None):
    from .table_services import audit
    from django.core.exceptions import ValidationError
    from django.db import IntegrityError
    from .production_workflow import SCHEDULABLE, active_schedules, order_stock
    from accounts.departments import can_manage_schedules
    from .table_registry import CATALOG, can_write
    order = get_object_or_404(CustomerOrder, pk=pk) if pk else CustomerOrder(operator=request.user)
    workflow_enabled = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    if not pk and initial_status:
        order.status = initial_status
    can_manage = _can_manage_orders(request.user)
    show_amounts = request.user.can_view_sales_amount()
    if not pk and not can_manage:
        return HttpResponseForbidden('无权创建客户订单')
    if request.method == 'POST' and not can_manage:
        return HttpResponseForbidden('无权维护客户订单')
    plan = None
    initial_lines = []
    if from_plan is not None:
        from django.http import Http404
        if not from_plan.isascii() or not from_plan.isdecimal() or len(from_plan) > 18:
            raise Http404
        plan = get_object_or_404(CustomerPurchasePlan.objects.select_related('product', 'customer'), pk=from_plan)
        order.status = CustomerOrderStatus.FORMAL
        order.customer = plan.customer
        order.delivery_due_date = plan.expected_date
        order.source_no = plan.reference
        from .views_customer_purchase_plans import plan_progress
        ordered_quantity, _ = plan_progress([plan]).get(plan.pk, (0, 0))
        initial_lines = [{'product': plan.product_id, 'quantity': max(plan.quantity - ordered_quantity, 0) or None,
            'customer_item_code': plan.customer_code, 'legacy_item_code': plan.legacy_code,
            'customer_item_spec': plan.specification, 'requested_arrival': plan.expected_date}]
    form = CustomerOrderForm(request.POST if request.method == 'POST' else None, instance=order, require_po=receive_po)
    formset = CustomerOrderLineFormSet(request.POST if request.method == 'POST' else None,
        instance=order, prefix='lines', initial=initial_lines, form_kwargs={'show_price': show_amounts})
    if plan and formset.forms:
        formset.forms[0].empty_permitted = False
        formset.forms[0].force_save = True
    if request.method == 'POST' and pk and request.POST.get('action') != 'save_lines':
        status=request.POST.get('status')
        if status not in CustomerOrderStatus.values:
            return HttpResponseForbidden('订单阶段无效')
        with transaction.atomic():
            locked=CustomerOrder.objects.select_for_update().get(pk=pk)
            status_error = _status_error(locked, locked.status, status) if workflow_enabled else ''
            if status_error:
                form.add_error(None, status_error)
            elif status==CustomerOrderStatus.CANCELLED and OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE,sales_order_no=locked.order_no).exists():
                form.add_error(None,'已有送货记录，不能直接取消订单')
            else:
                previous_status = locked.status
                locked.status=status;locked.save(update_fields=['status','updated_at'])
                customer_order_saved(locked, request.user, previous_status)
                audit(request.user,'orders','status',[pk],status=status)
                messages.success(request,'客户订单阶段已更新，库存不变')
                return redirect('customer_order_detail',pk=pk)
    elif request.method == 'POST':
        with transaction.atomic():
            old_status = None
            if pk:
                order = CustomerOrder.objects.select_for_update().get(pk=pk)
                old_customer_id = order.customer_id
                old_status = order.status
                form = CustomerOrderForm(request.POST, instance=order)
                formset = CustomerOrderLineFormSet(request.POST,instance=order,prefix='lines',
                    form_kwargs={'show_price':show_amounts})
            valid = form.is_valid(); lines_valid = formset.is_valid()
            if valid and lines_valid:
                active = [f for f in formset.cleaned_data if f and not f.get('DELETE')]
                has_deliveries = pk and OutboundOrder.objects.filter(outbound_type=OutboundKind.SALE,sales_order_no=order.order_no).exists()
                scheduled = pk and workflow_enabled and active_schedules(order).exists()
                status_error = _status_error(order, old_status, form.cleaned_data['status']) if workflow_enabled else ''
                linked_products = dict(CustomerOrderLine.objects.filter(order_id=pk, purchase_plan__isnull=False)
                                       .values_list('pk', 'product_id')) if pk and workflow_enabled else {}
                source_error = ''
                if plan:
                    locked_plan = CustomerPurchasePlan.objects.select_for_update().filter(pk=plan.pk).first()
                    first = formset.forms[0].cleaned_data if formset.forms else {}
                    if (not locked_plan or locked_plan.status != CustomerPurchasePlan.Status.CONFIRMED or
                            formset.initial_form_count() != 0 or
                            form.cleaned_data['customer'].pk != locked_plan.customer_id or
                            not first.get('product') or first['product'].pk != locked_plan.product_id or
                            not Item.objects.filter(pk=locked_plan.product_id, kind=ItemKind.FINISHED, is_active=True).exists() or
                            first.get('DELETE') or first.get('po_state') == CustomerOrderLine.POState.CANCELLED or
                            form.cleaned_data['status'] != CustomerOrderStatus.FORMAL or
                            sum(line.get('product') == first.get('product') for line in active) != 1):
                        source_error = '来源必须是已确认计划，首行必须保留原计划产品且不能重复，客户和正式订单阶段必须一致。'
                if linked_products:
                    products = [line['product'].pk for line in active if line.get('product')]
                    if (form.cleaned_data['customer'].pk != old_customer_id or
                            any(not any(line.get('id') and line['id'].pk == line_id and line.get('product')
                                        and line['product'].pk == product_id for line in active)
                                or products.count(product_id) != 1 for line_id, product_id in linked_products.items())):
                        source_error = '已有来源计划，不能更换客户、删除或更换来源产品行，也不能重复添加同一产品。'
                if not active:
                    form.add_error(None,'请至少保留一个产品')
                elif source_error:
                    form.add_error(None, source_error)
                elif scheduled and (form.cleaned_data['customer'].pk != old_customer_id or formset.has_changed()):
                    form.add_error(None, '已有生产排单，客户与产品明细已锁定。请先处理已有排单及送货记录。')
                elif status_error:
                    form.add_error('status', status_error)
                elif has_deliveries and (form.cleaned_data['customer'].pk != old_customer_id or formset.has_changed()):
                    form.add_error(None,'该订单已有送货记录，客户与产品明细已锁定，请通过后续送货/退货处理变更')
                elif has_deliveries and form.cleaned_data['status'] == CustomerOrderStatus.CANCELLED:
                    form.add_error('status','该订单已有送货，不能直接取消')
                else:
                    result=form.save(commit=False)
                    if not pk:result.operator=request.user;result.order_no=DocSequence.next_no('CO')
                    result.save();formset.instance=result
                    if plan:
                        formset.forms[0].instance.purchase_plan = locked_plan
                    formset.save()
                    customer_order_saved(result, request.user, old_status)
                    audit(request.user,'orders','edit' if pk else 'create',[result.pk], **({'purchase_plan': plan.pk} if plan else {}))
                    messages.success(request,'客户订单及产品明细已保存，库存不变')
                    return redirect('customer_order_detail',pk=result.pk)
    schedules = order.production_schedules.select_related('product') if pk and workflow_enabled else []
    stock_rows = order_stock(order) if pk and workflow_enabled else []
    deliveries = (OutboundOrder.objects.filter(pk__in=sales_lines().filter(
        order__sales_order_no=order.order_no, order__customer_id=order.customer_id).order_by().values('order_id'))
        .select_related('customer', 'purchase_movement').order_by('-outbound_date', '-pk')) if pk and workflow_enabled else []
    return render(request,'inventory/sales/customer_order_detail.html' if pk else 'inventory/sales/customer_order_form.html',{
        'title':'采购计划转正式订单' if plan else '接收客户订单' if receive_po else '新建客户订单',
        'form':form,'formset':formset,'order':order,'source_plan':plan,
        'show_po_contracts': workflow_enabled and order.status != CustomerOrderStatus.QUOTATION and not request.user.is_factory_purchase_only,
        'can_manage':can_manage,'show_amounts':show_amounts,'statuses':CustomerOrderStatus.choices,
        'schedules': schedules, 'stock_rows': stock_rows, 'deliveries': deliveries,
        'formal_stock_view': workflow_enabled and order.status in SCHEDULABLE,
        'can_formalize': workflow_enabled and can_manage and order.status in FORMAL_SOURCES,
        'can_manual_delivery': can_manage and not (workflow_enabled and order.status in (
            CustomerOrderStatus.QUOTATION, CustomerOrderStatus.CANCELLED, *SCHEDULABLE, *FULFILLED_STATES)),
        'can_ship_order': can_write(request.user, CATALOG['deliveries']),
        'can_send_production': request.user.is_sales,
        'can_make_schedule': can_manage_schedules(request.user)})


def _status_error(order, old, new):
    from .production_workflow import active_schedules

    if old == new:
        return ''
    if new in FULFILLED_STATES:
        return '已送货、已签收由有效发货单和签收记录自动更新。'
    if (order.pk and new not in (*FORMAL_ORDER_STATES, CustomerOrderStatus.CANCELLED)
            and order.lines.filter(purchase_plan__isnull=False).exists()):
        return '有来源计划的正式订单不能改为报价或打样阶段。'
    if order.pk and (active_schedules(order).exists() or formal_sales_lines().filter(
            order__sales_order_no=order.order_no, order__customer_id=order.customer_id).exists()):
        return '已有生产排单或正式发货记录，订单阶段随排产、出货和签收自动更新。'
    return ''
