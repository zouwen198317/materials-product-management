"""Same-page document editors; validate and post all lines in one transaction."""
from collections import defaultdict
from decimal import Decimal
from uuid import uuid4
from django import forms
from django.contrib import messages
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods
from accounts.departments import can_edit_raw_issue
from . import models as m
from .table_registry import CATALOG, can_write
from .table_services import audit, guard_production_record, guard_purchase_record, guard_receipt_returns, managed_purchase_record, validate_delivery_order
from . import production_workflow as production
from .internal_notices import shipment_changed
from . import outbound_approval as approvals
from .issue_purchasing import submit_request


def delivery_details(lines):
    return sorted((line.item_id, line.quantity, line.unit_price is None, line.unit_price or Decimal(0), line.remark)
                  for line in lines)


@login_required
def document_form(request,kind,pk=None, *, retry=None):
    from .views_procurement import InboundOrderForm, InboundLineFormSet
    from .views_issue import IssueOrderForm, IssueLineFormSet
    from .views_sales import DeliveryForm, DeliveryLineFormSet
    configs={
        'inbound':(m.InboundOrder,InboundOrderForm,InboundLineFormSet,'inventory/procurement/inbound_form.html','inbound_detail','入库单'),
        'issues':(m.OutboundOrder,IssueOrderForm,IssueLineFormSet,'inventory/issue_form.html','issue_detail','领料单'),
        'deliveries':(m.OutboundOrder,DeliveryForm,DeliveryLineFormSet,'inventory/sales/delivery_form.html','delivery_detail','送货单'),
    }
    if kind not in configs:raise PermissionDenied
    if not can_write(request.user,CATALOG[kind]):raise PermissionDenied('没有维护该业务单据的权限')
    model,form_cls,fs_cls,template,detail,title=configs[kind]
    show_price=request.user.can_view_sales_amount() if kind=='deliveries' else request.user.can_view_purchase_price()
    form_kwargs={'show_price':show_price} if kind=='issues' else {}
    defaults=CATALOG[kind].defaults.copy()
    workflow_enabled = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    initial_lines=[];initial={}
    source_order=None
    preset_product=None
    issue_purchase = workflow_enabled and kind == 'issues' and not pk and not retry
    purchase_intent = issue_purchase and request.POST.get('intent') == 'purchase'
    purchase_key_field = forms.UUIDField(required=True)
    purchase_key = uuid4() if request.method == 'GET' else request.POST.get('issue_purchase_key', '')
    if issue_purchase and request.method == 'GET' and request.GET.get('resume_purchase'):
        sources = m.IssuePurchaseRequest.objects.all()
        if not request.user.is_admin_role:
            sources = sources.filter(requester=request.user)
        source_id = request.GET['resume_purchase']
        if not source_id.isascii() or not source_id.isdecimal() or len(source_id) > 18:
            raise PermissionDenied
        issue_source = get_object_or_404(sources, pk=source_id)
        initial = issue_source.payload['header'].copy()
        initial_lines = issue_source.payload['lines']
    if retry and request.method == 'GET':
        header = retry.payload['header']
        initial = {name: header.get(model._meta.get_field(name).attname) for name in form_cls.Meta.fields
                   if name in approvals.HEADINGS[kind] and name not in ('delivery_no', 'operator_name')}
        initial_lines = [{**row, 'item': row['item_id']} for row in retry.payload['lines']]
        if not show_price:
            for row in initial_lines:
                row.pop('unit_price', None)
    if not retry and not pk and request.method=='GET':
        if kind=='inbound' and request.GET.get('item','').isdigit():
            item=get_object_or_404(m.Item,pk=request.GET['item'],kind=m.ItemKind.PURCHASED)
            initial_lines=[{'item':item.pk,'quantity':1,'unit_price':item.purchase_price}]
            initial['supplier']=item.supplier_id
        if kind=='issues':
            from projects.models import Project
            project_id=request.GET.get('project','')
            if project_id.isdigit():
                project=get_object_or_404(Project,pk=project_id);initial['project']=project.pk
                if request.GET.get('from_plan'):
                    initial_lines=[{'item':r.item_id,'quantity':r.quantity,'remark':r.remark}
                        for r in project.plan_lines.filter(line_type='material').select_related('item')]
            product_id=request.GET.get('product','')
            if product_id.isdigit():
                product=get_object_or_404(m.Item,pk=product_id,kind=m.ItemKind.FINISHED)
                preset_product=product
                try:factor=Decimal(request.GET.get('quantity','1'))
                except Exception:factor=Decimal('0')
                if factor<=0 or not factor.is_finite():
                    messages.error(request,'领料倍数必须为正数')
                else:initial_lines=[{'item':r.component_id,'quantity':r.quantity*factor,'remark':r.remark} for r in product.bom_lines.all()]
        if kind=='deliveries' and request.GET.get('customer_order','').isdigit():
            source_order=get_object_or_404(m.CustomerOrder.objects.select_related('customer'),pk=request.GET['customer_order'])
            if workflow_enabled and source_order.status in (m.CustomerOrderStatus.QUOTATION, m.CustomerOrderStatus.CANCELLED):
                messages.error(request, '报价单或已取消订单不能直接开送货单。')
                return redirect('customer_order_detail', pk=source_order.pk)
            initial.update(customer=source_order.customer_id, sales_order_no=source_order.order_no,
                contact_person=source_order.customer.contact_person, contact_phone=source_order.customer.phone,
                delivery_address=source_order.customer.delivery_address or source_order.customer.address)
            from .product_shipping import SAMPLE_ORDER_STATES
            delivered=production.delivered_quantities(source_order, sample=source_order.status in SAMPLE_ORDER_STATES)
            caps = production.quantities(source_order.lines, 'product_id')
            for item_id in caps:
                caps[item_id] -= delivered[item_id]
            if workflow_enabled:
                if source_order.status in production.SCHEDULABLE:
                    caps = {row['product'].pk: row['shippable'] for row in production.order_stock(source_order)}
                if request.GET.get('batch_product','').isdecimal() and len(request.GET['batch_product']) <= 18:
                    target = int(request.GET['batch_product'])
                    caps = {target: caps.get(target, 0)}
            for line in source_order.lines.all():
                used = min(line.quantity, delivered[line.product_id])
                delivered[line.product_id] -= used
                remaining = min(line.quantity-used, caps.get(line.product_id, 0))
                if remaining > 0:
                    caps[line.product_id] -= remaining
                    initial_lines.append({'item':line.product_id,'quantity':remaining,'unit_price':line.unit_price,'remark':line.remark})
            if workflow_enabled and not initial_lines and source_order.status in production.SCHEDULABLE:
                messages.info(request, '本订单所选产品当前没有可发的库存。')
    order=get_object_or_404(model,pk=pk,**defaults) if pk else model(operator=request.user,**defaults)
    if pk and kind == 'issues' and not can_edit_raw_issue(request.user, order):
        raise PermissionDenied('只能更正自己办理的领料单。')
    if pk and managed_purchase_record(order):
        messages.error(request, '采购生成的单据不能直接编辑，请在原采购单办理。')
        return redirect(detail, pk=pk)
    if pk:
        try:
            guard_production_record(order)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect(detail, pk=pk)
    if pk and request.method=='POST' and 'lines-TOTAL_FORMS' not in request.POST:
        # Older header-only forms keep their persisted lines. Their headers still
        # pass the same receipt/payment guards as the full document editor.
        payload=request.POST.copy()
        existing=list(order.lines.all())
        payload.update({'lines-TOTAL_FORMS':str(len(existing)), 'lines-INITIAL_FORMS':str(len(existing)),
                        'lines-MIN_NUM_FORMS':'0','lines-MAX_NUM_FORMS':'1000'})
        for index,line in enumerate(existing):
            for name,value in [('id',line.pk),('item',line.item_id),('quantity',line.quantity),('unit_price',line.unit_price),('remark',line.remark)]:
                payload[f'lines-{index}-{name}']='' if value is None else str(value)
        request.POST=payload
    if pk and request.method=='GET':
        initial['operator_name']=order.operator_name or str(order.operator)
    elif not pk:initial['operator_name']=request.user.get_full_name() or request.user.username
    # The rendered formset must contain room for every imported plan line.
    fs_type=fs_cls
    if len(initial_lines)>fs_cls.extra:
        fs_type=type('Prefilled'+fs_cls.__name__,(fs_cls,),{'extra':len(initial_lines)+1})
    form=form_cls(request.POST if request.method=='POST' else None,instance=order,initial=initial)
    if issue_purchase:
        form.fields['usage_note'].required = True
        form.fields['usage_note'].error_messages['required'] = '请填写领料用途。'
    formset=fs_type(request.POST if request.method=='POST' else None,instance=order,prefix='lines',initial=initial_lines,form_kwargs=form_kwargs)
    approval_form = (approvals.ApprovalChoice(request.POST if request.method == 'POST' else None,
                     actor=request.user, kind=kind) if workflow_enabled and not pk and kind in approvals.HEADINGS else None)
    if approval_form is not None:
        approval_form.fields['approver'].required = True
        approval_form.fields['approver'].empty_label = '请选择签核人'
    if request.method=='POST':
        try:
            with transaction.atomic():
                old = None
                if retry:
                    retry = m.OutboundApproval.objects.select_for_update().get(pk=retry.pk)
                    if not approvals.may_retry(request.user, retry):
                        raise PermissionDenied('没有权限重提这张签核单。')
                    successor = approvals.replacement(retry)
                    if successor:
                        return redirect('outbound_approval_detail', pk=successor.pk)
                if pk:
                    order=model.objects.select_for_update().get(pk=pk,**defaults)
                    if kind == 'issues' and not can_edit_raw_issue(request.user, order):
                        raise PermissionDenied('只能更正自己办理的领料单。')
                    guard_purchase_record(order)
                    guard_production_record(order)
                    if kind=='deliveries':
                        from copy import copy
                        old = copy(order)
                        old_lines = delivery_details(order.lines.all())
                    form=form_cls(request.POST,instance=order)
                    formset=fs_cls(request.POST,instance=order,prefix='lines',form_kwargs=form_kwargs)
                valid=form.is_valid();lines_valid=formset.is_valid()
                approval_valid = purchase_intent or approval_form is None or approval_form.is_valid()
                if valid and lines_valid and approval_valid:
                    active=[f.save(commit=False) for f in formset.forms if f.cleaned_data and not f.cleaned_data.get('DELETE')]
                    if not active:raise ValidationError('请至少保留一条物料明细')
                    before=defaultdict(Decimal)
                    if pk:
                        for line in order.lines.all():before[line.item_id]+=line.quantity
                    desired=defaultdict(Decimal)
                    for line in active:desired[line.item_id]+=line.quantity
                    result=form.save(commit=False)
                    parent = None
                    if kind == 'deliveries':
                        if old and old.signed_at and (old.customer_id != result.customer_id or
                                old.sales_order_no != result.sales_order_no or old_lines != delivery_details(active) or
                                old.outbound_date != result.outbound_date or old.discount != result.discount or
                                old.delivery_no != result.delivery_no or old.delivery_address != result.delivery_address or
                                old.contact_person != result.contact_person or old.contact_phone != result.contact_phone):
                            raise ValidationError('已签收送货单的客户、抬头、明细和金额不能直接修改，请先处理签收。')
                        if old and old.is_sample and (old.sales_order_no != result.sales_order_no or old.customer_id != result.customer_id):
                            raise ValidationError('送样单不能改挂其他客户或订单，请作废后重开。')
                        numbers = {result.sales_order_no, old.sales_order_no if old else ''} - {''}
                        previous_parents = list(m.CustomerOrder.objects.select_for_update().filter(order_no__in=numbers).order_by('pk'))
                        from_snapshot = retry and 'is_sample' in retry.payload['header']
                        if from_snapshot:
                            result.is_sample = retry.payload['header']['is_sample']
                        parent = validate_delivery_order(result, active, classify=not pk and not from_snapshot)
                    items = production.lock_items(set(before) | set(desired))
                    if kind in ('issues', 'inbound'):
                        for item_id in desired:
                            item = items.get(item_id)
                            if not item or not item.is_active:
                                raise ValidationError('单据包含已删除或已停用的原料，请重新选择。')
                            m.StockLedger.require_item_kind(item, m.ItemKind.PURCHASED)
                    if purchase_intent:
                        try:
                            key = purchase_key_field.clean(purchase_key)
                        except ValidationError as exc:
                            raise ValidationError('提交凭据无效，请重新打开领料单。') from exc
                        source = submit_request(key, request.user, result, active, items)
                        messages.info(request, f'{source.number} 已提交，未扣减库存。')
                        return redirect('issue_purchase_detail', pk=source.pk)
                    if approval_form is not None:
                        record = approvals.submit(result, active, kind, request.user,
                                                  approval_form.cleaned_data['approver'], approval_form.cleaned_data['approval_key'],
                                                  replaces=retry)
                        messages.success(request, '已提交签核，尚未出库或扣减库存。')
                        return redirect('outbound_approval_detail', pk=record.pk)
                    allocations = []
                    if kind=='deliveries' and workflow_enabled:
                        allocations = production.prepare_delivery(parent, old, result, before, desired)
                    if not pk:
                        result.operator=request.user
                        result.order_no=m.DocSequence.next_no('RK' if kind=='inbound' else 'CK')
                    if kind=='inbound':
                        supplier=form.cleaned_data.get('supplier')
                        name=form.cleaned_data.get('supplier_new','').strip()
                        if name:
                            supplier=m.Supplier.objects.filter(name__iexact=name).first()
                            if supplier is None:supplier=m.Supplier.objects.create(name=name,code=m.DocSequence.next_no('GYS'))
                        if pk:
                            guard_receipt_returns(model.objects.get(pk=pk), active=active, supplier_id=supplier.pk if supplier else None)
                        amount=sum((l.quantity*(l.unit_price or 0) for l in active),Decimal('0'))
                        paid=order.payments.aggregate(s=Sum('amount'))['s'] or 0 if pk else 0
                        if pk and (order.payments.exists() or order.invoices.exists()):
                            old=model.objects.get(pk=pk)
                            if old.supplier_id!=(supplier.pk if supplier else None):raise ValidationError('本单已有付款记录，不能更换供应商；若为发票关联也请先处理票据')
                        if amount<paid:
                            raise ValidationError(
                                f'修改后的入库金额 {amount} 不能低于已付款金额 {paid}；'
                                '请先核对付款记录或按退款流程处理')
                        result.supplier=supplier
                    if kind=='deliveries':
                        if any(l.unit_price is None for l in active):raise ValidationError('每条送货明细都需要单价')
                        subtotal=sum((l.quantity*l.unit_price for l in active),Decimal('0'))
                        if result.discount>subtotal:raise ValidationError({'discount':'折扣不能超过明细金额'})
                        received=order.receipts.aggregate(s=Sum('amount'))['s'] or 0 if pk else 0
                        if subtotal-result.discount<received:
                            raise ValidationError(
                                f'修改后的送货应收金额 {subtotal-result.discount} 不能低于已收金额 {received}；'
                                '请先核对收款记录或按退款流程处理')
                        if pk and order.receipts.exists() and model.objects.get(pk=pk).customer_id!=result.customer_id:raise ValidationError('本单已有收款记录，不能更换客户')
                        if not result.delivery_no:result.delivery_no=m.DocSequence.next_no('SH')
                        if result.customer:
                            result.contact_person=result.contact_person or result.customer.contact_person
                            result.contact_phone=result.contact_phone or result.customer.phone
                            result.delivery_address=result.delivery_address or result.customer.delivery_address or result.customer.address
                    result.save();formset.instance=result
                    for f in formset.forms:
                        if f.cleaned_data.get('DELETE') and f.instance.pk:f.instance.delete()
                    for line in active:line.order=result;line.save()
                    if not pk:
                        production.apply_allocations(result, allocations)
                        (m.StockLedger.apply_inbound if kind=='inbound' else m.StockLedger.apply_outbound)(result,active,operator=request.user)
                        if kind == 'deliveries':
                            shipment_changed(result, request.user, 'posted')
                    else:
                        for item_id in sorted(set(before)|set(desired)):
                            change=desired[item_id]-before[item_id]
                            if kind!='inbound':change=-change
                            if change:m.StockLedger._post(item=m.Item.objects.get(pk=item_id),change_qty=change,
                                ledger_type=m.LedgerType.INBOUND_FIX if kind=='inbound' else m.LedgerType.ADJUST,
                                ref_type='inbound' if kind=='inbound' else 'outbound',ref_id=result.pk,
                                ref_no=result.order_no,operator=request.user,note=title+'明细更正')
                        if kind == 'deliveries':
                            changed_fields = [str(model._meta.get_field(name).verbose_name)
                                              for name in approvals.HEADINGS[kind]
                                              if getattr(old, model._meta.get_field(name).attname) !=
                                                 getattr(result, model._meta.get_field(name).attname)]
                            if old_lines != delivery_details(active):
                                changed_fields.append('发货明细')
                            if changed_fields:
                                shipment_changed(result, request.user, 'updated', changed_fields=changed_fields)
                    if kind=='deliveries' and workflow_enabled:
                        for affected in previous_parents:
                            production.refresh_order_stage(affected)
                    audit(request.user,kind,'edit' if pk else 'create',[result.pk],stock_posted=True)
                    messages.success(request,title+'及明细已保存，库存与报表已更新')
                    return redirect(detail,pk=result.pk)
        except (ValidationError,ValueError,IntegrityError) as exc:
            # Rebind after rollback so failed new rows never render phantom database IDs.
            order=model.objects.get(pk=pk) if pk else model(operator=request.user,**defaults)
            form=form_cls(request.POST,instance=order)
            formset=fs_cls(request.POST,instance=order,prefix='lines',form_kwargs=form_kwargs)
            form.is_valid();formset.is_valid()
            if isinstance(exc,ValidationError):
                for name,errors in (exc.message_dict if hasattr(exc,'message_dict') else {'__all__':exc.messages}).items():
                    form.add_error(name if name in form.fields else None,errors)
            else:form.add_error(None,'单据已变化或编号重复，请核对后重试' if isinstance(exc,IntegrityError) else str(exc))
    shipping_customer = None
    if kind == 'deliveries':
        try:
            shipping_customer = form.fields['customer'].to_python(form['customer'].value())
        except ValidationError:
            pass  # The form displays the invalid selection error.
    return render(request,template,{'form':form,'formset':formset,'title':('编辑' if pk else '新建')+title,
        'show_price':show_price,'is_edit':bool(pk),'order':order,'source_order':source_order,
        'shipping_customer':shipping_customer,
        'preset_product':preset_product,'preset_valid':bool(initial_lines),'preset_line_count':len(initial_lines),
        'approval_form':approval_form, 'retry': retry, 'issue_purchase':issue_purchase,
        'issue_purchase_key':purchase_key})


@login_required
@require_http_methods(['GET', 'POST'])
def outbound_approval_retry(request, pk):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        raise PermissionDenied
    record = get_object_or_404(approvals.visible(request.user), pk=pk)
    if not approvals.may_retry(request.user, record):
        raise PermissionDenied('没有权限重提这张签核单。')
    successor = approvals.replacement(record)
    if successor:
        return redirect('outbound_approval_detail', pk=successor.pk)
    if record.payload.get('production_schedule_id'):
        from .views_production_workflow import schedule_issue
        return schedule_issue(request, record.payload['production_schedule_id'], retry=record)
    return document_form(request, record.kind, retry=record)


@login_required
@require_http_methods(['GET', 'POST'])
def outbound_approval_detail(request, pk):
    record = get_object_or_404(approvals.visible(request.user).select_related('requester', 'approver'), pk=pk)
    actor = request.user
    pending = record.status == approvals.Status.PENDING
    can_sign = pending and actor.pk == record.approver_id and approvals.eligible(actor, record.kind)
    can_cancel = pending and actor.pk == record.requester_id
    form = forms.Form(request.POST if request.method == 'POST' else None)
    form.fields['opinion'] = forms.CharField(label='签核意见 / 原因', max_length=2000, required=False,
                                            widget=forms.Textarea(attrs={'rows': 3}))
    if request.method == 'POST' and form.is_valid():
        try:
            approvals.decide(pk, actor, request.POST.get('action', ''), form.cleaned_data['opinion'])
            return redirect('outbound_approval_detail', pk=pk)
        except (ValidationError, ValueError, IntegrityError) as exc:
            form.add_error(None, '单据编号冲突，请核对后重试。' if isinstance(exc, IntegrityError) else
                           '；'.join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
    sale = record.kind == 'deliveries'
    price = actor.can_view_sales_amount() if sale else actor.can_view_purchase_price()
    retry_url = reverse('outbound_approval_retry', args=[record.pk]) if (
        getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and approvals.may_retry(actor, record)) else ''
    source_id = record.payload.get('replaces_id')
    display = record.payload['display']
    shipping_customer = next((value for name, _, value in display if name == 'customer'), '') if sale else ''
    lines = record.payload['lines']
    items = m.Item.objects.in_bulk(line['item_id'] for line in lines)
    rows = [(item, line, items.get(line['item_id'])) for item, line in zip(record.payload['items'], lines)]
    return render(request, 'inventory/outbound_approval.html', dict(
        record=record, form=form, can_sign=can_sign, can_cancel=can_cancel, show_price=price,
        retry_url=retry_url, replacement=approvals.replacement(record) if retry_url else None,
        replaces=approvals.visible(actor).filter(pk=source_id).first() if source_id else None,
        headers=[(label, value) for name, label, value in display
                 if (price or name != 'discount') and not (sale and name == 'customer')],
        rows=rows, sale=sale, shipping_customer=shipping_customer,
        detail_route='delivery_detail' if sale else 'issue_detail',
        list_route='delivery_list' if sale else 'issue_list'))


@login_required
def assembly_edit(request,pk):
    from .views_production import AssemblyForm
    if not can_write(request.user,CATALOG['assemblies']):raise PermissionDenied('没有维护生产记录的权限')
    order=get_object_or_404(m.AssemblyOrder,pk=pk)
    try:
        guard_production_record(order)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect('assembly_detail', pk=pk)
    show_price=request.user.can_view_purchase_price()
    form=AssemblyForm(request.POST if request.method=='POST' else None,instance=order,show_price=show_price)
    if request.method=='POST':
        try:
            with transaction.atomic():
                original=m.AssemblyOrder.objects.select_for_update().get(pk=pk)
                guard_production_record(original)
                old_product_id,old_quantity=original.product_id,original.quantity
                form=AssemblyForm(request.POST,instance=original,show_price=show_price)
                if form.is_valid():
                    desired=form.save(commit=False)
                    before={r['item_id']:r['qty'] for r in m.StockLedger.objects.filter(ref_type='assembly',ref_id=pk).values('item_id').annotate(qty=Sum('change_qty'))}
                    if not before:raise ValidationError('原始生产流水缺失，不能自动修改')
                    if desired.product_id==old_product_id:
                        after={item_id:qty*desired.quantity/old_quantity for item_id,qty in before.items()}
                    else:
                        material=desired.material_rows()
                        if not material:raise ValidationError('新产品没有配方，请先维护 BOM')
                        after=defaultdict(Decimal)
                        for row in material:after[row['component'].pk]-=row['required']
                        after[desired.product_id]+=desired.quantity
                    all_ids=sorted(set(before)|set(after))
                    list(m.Item.objects.select_for_update().filter(pk__in=all_ids).order_by('pk'))
                    for item_id in all_ids:
                        change=after.get(item_id,Decimal('0'))-before.get(item_id,Decimal('0'))
                        if change:m.StockLedger._post(item=m.Item.objects.get(pk=item_id),change_qty=change,
                            ledger_type=m.LedgerType.ADJUST,ref_type='assembly',ref_id=pk,
                            ref_no=desired.order_no,operator=request.user,note='生产单更正，按原始用料快照调整')
                    if desired.product_id!=old_product_id and not show_price:desired.unit_cost=desired.calc_unit_cost()
                    desired.save();audit(request.user,'assemblies','edit',[pk],stock_posted=True)
                    messages.success(request,'生产单已更新，成品与用料库存已按差额调整')
                    return redirect('assembly_detail',pk=pk)
        except (ValidationError,ValueError) as exc:
            order=m.AssemblyOrder.objects.get(pk=pk)
            form=AssemblyForm(request.POST,instance=order,show_price=show_price);form.is_valid();form.add_error(None,str(exc))
    return render(request,'inventory/production/assembly_form.html',{'form':form,'title':'编辑生产记录','preview':order.material_rows(),'order':order})
