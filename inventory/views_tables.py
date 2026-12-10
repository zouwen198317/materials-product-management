"""Factory same-page tables, guarded writes, export/print and private evidence."""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Sum, DecimalField, Value
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Coalesce, Trim
from django.forms import modelform_factory
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST, require_safe
from openpyxl import Workbook
from accounts.departments import can_create_products, can_view_product_material_price

from . import models as m
from .audit_display import AUTH_ACTIONS, INTERNAL_MODELS, summary as audit_summary
from .catalog_attributes import ATTRIBUTES, attribute_datalists
from .table_registry import CATALOG, LIST_ROUTES, allowed, can_add, can_write
from .table_services import (audit, delete_record, lock_financial_parent,
    plan_parent_permission, sync_balances, validate_financial)
from .pricing import item_purchase_price_map, inventory_value
from .stock_scopes import stock_scope, stock_scopes
from projects.models import Project, ProjectInvoice, ProjectReceipt
from finance.models import FinanceAccount, FinanceEntry

AMOUNTS = {'purchase_price','latest_price','average_price','inventory_value','unit_price','unpaid_amount',
           'amount','paid_amount','received_amount','contract_amount','tax_amount','income','expense','net','business_amount','business_paid','business_unpaid','running_balance'}
SUM_FIELDS = {'stock','quantity','amount','inventory_value','paid_amount','received_amount','unpaid_amount',
              'contract_amount','tax_amount','business_amount','business_paid','business_unpaid','change_qty','valid_in','valid_out','production_in','production_out','sample_net','adjustments'}
STOCK_QUANTITY_FIELDS = {'stock', 'valid_in', 'valid_out', 'production_in', 'production_out', 'sample_net', 'adjustments'}
STOCK_LABELS = {m.ItemKind.PURCHASED: '原料', m.ItemKind.FINISHED: '成品'}
FK_TARGETS = {'customer':'customers','supplier':'suppliers','category':'categories',
    'item':'items','component':'items','product':'products','project':'projects',
    'account':'accounts','customer_order':'orders'}


def config(key, user):
    table = CATALOG.get(key)
    if table is None:
        raise Http404('未知数据表')
    if not allowed(user, table.read):
        raise PermissionDenied('没有查看该表格的权限')
    return table


def price_allowed(user, permission, *, editing=False):
    return not permission or {'purchase': user.can_view_purchase_price if editing else user.can_view_material_cost,
        'purchase_finance': lambda:user.can_view_purchase_price() or user.is_finance_role,
        'sales': user.can_view_sales_amount, 'delivery_amount': lambda: user.can_view_sales_amount() or user.is_finance_role,
        'finance':lambda:user.is_finance_role}[permission]()


def columns(table, user, product_plan=False):
    return [c for c in table.columns if (can_view_product_material_price(user)
            if product_plan and c[0] in ('unit_price', 'amount') else price_allowed(user, c[2]))]


def base_queryset(key, table):
    qs = table.model.objects.filter(**table.defaults)
    if key == 'supplier-returns':
        return qs.select_related('receipt_line__order__supplier', 'receipt_line__item')
    if table.model is m.CustomerOrder and key == 'orders':
        qs = qs.exclude(status='quotation')
    if table.model is m.Item:
        qs = qs.select_related('category','supplier').annotate(
            stock=Coalesce(Sum('ledger__change_qty'),Value(0),
                           output_field=DecimalField(max_digits=20,decimal_places=3)))
    elif table.model in (m.InboundOrder,m.OutboundOrder):
        qs = qs.select_related('operator').prefetch_related('lines__item')
        if key == 'deliveries':
            qs = qs.select_related('customer', 'purchase_movement').annotate(
                has_receipts=Exists(m.Receipt.objects.filter(order_id=OuterRef('pk'))))
    elif table.model is m.CustomerOrder:
        qs = qs.select_related('customer','operator').prefetch_related('lines__product')
    else:
        relations=[f.name for f in table.model._meta.fields if f.is_relation]
        if relations:
            qs=qs.select_related(*relations)
    return qs


def filter_queryset(request,key,table):
    qs=base_queryset(key,table)
    if key == 'stock':
        kind, _ = stock_scope(request.GET)
        if kind:
            qs = qs.filter(kind=kind)
    if key == 'audit':
        login_paths = [reverse(route) for route in AUTH_ACTIONS]
        qs = qs.exclude(table__in=INTERNAL_MODELS).filter(
            Q(details__secondary__isnull=True) | Q(details__secondary=False),
            ~Q(table='http.request') | Q(path__in=login_paths, details__response_status=302),
        ).defer('changes')
    record = request.GET.get('record')
    if record:
        record_id = forms.IntegerField(min_value=1, max_value=2**63-1).clean(record)
        qs = qs.filter(pk=record_id)
    keyword=request.GET.get('q','').strip()
    if keyword and key != 'audit':
        query=Q()
        for f in table.search:
            query |= Q(**{f+'__icontains':keyword})
        qs=qs.filter(query).distinct()
    for name in table.filters:
        if key == 'stock' and name == 'kind':
            continue
        value=request.GET.get(name,'').strip()
        if not value: continue
        f=table.model._meta.get_field(name)
        if f.is_relation:
            if not value.isdigit(): raise ValidationError(f'{table.filters[name]}筛选值无效')
            qs=qs.filter(**{name+'_id':int(value)})
        elif table.model is m.Item and name in ATTRIBUTES:
            qs=qs.alias(**{f'attribute_{name}': Trim(name)}).filter(**{f'attribute_{name}': value})
        else:
            lookup = name if f.choices or (name == 'code' and table.model is m.Item) else name+'__icontains'
            qs=qs.filter(**{lookup:value})
    if table.date:
        for key_,op in [('from','gte'),('to','lte')]:
            raw=request.GET.get(key_,'')
            if raw:
                val=parse_date(raw)
                if not val: raise ValidationError('日期格式应为 YYYY-MM-DD')
                field=table.date
                if table.model._meta.get_field(field).get_internal_type()=='DateTimeField': field+='__date'
                qs=qs.filter(**{field+'__'+op:val})
    if request.GET.get('from') and request.GET.get('to') and request.GET['from']>request.GET['to']:
        raise ValidationError('开始日期不能晚于结束日期')
    if table.model is m.PlanningLine:
        if not any(request.GET.get(f) for f in ['project','product','customer_order']):
            raise ValidationError('请先选择所属产品或客户订单')
    ids=request.GET.get('ids','')
    if ids:
        try: selected={int(s) for s in ids.split(',') if s}
        except ValueError: raise ValidationError('勾选记录编号无效')
        qs=qs.filter(pk__in=selected)
    if key == 'audit' and keyword:
        term = keyword.casefold()
        matches = [event.pk for event in qs.iterator(chunk_size=500)
                   if term in event.actor.casefold() or term in audit_summary(event).casefold()]
        qs = qs.filter(pk__in=matches)
    return qs.order_by('-outbound_date','-pk') if key == 'deliveries' else qs.order_by('-pk')


def _choice_label(obj,name):
    value=getattr(obj,name,None)
    fn=getattr(obj,'get_'+name+'_display',None)
    if fn:return fn()
    if isinstance(value,bool):return '是' if value else '否'
    return value


def row_values(obj,table,key,user,prices,product_plan=False):
    if key == 'audit':
        at = timezone.localtime(obj.created_at) if timezone.is_aware(obj.created_at) else obj.created_at
        return {'created_at': at.strftime('%Y-%m-%d %H:%M:%S'), 'actor': obj.actor, 'summary': audit_summary(obj)}
    values={}
    lines=list(obj.lines.all()) if table.model in (m.InboundOrder,m.OutboundOrder,m.CustomerOrder) else []
    if key == 'deliveries':
        due = (sum((line.quantity * line.unit_price for line in lines if line.unit_price is not None), Decimal(0))
               - obj.discount).quantize(Decimal('0.01'))
        paid = obj.received_amount
    for name,label,_ in columns(table,user,product_plan):
        val=None
        if name=='order' and isinstance(obj,m.SupplierPayment):
            val=obj.purchase_order or obj.order
        elif key == 'stock' and name == 'kind' and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            val = STOCK_LABELS[obj.kind]
        elif name=='paid_amount' and isinstance(obj,m.InboundOrder) and getattr(obj,'purchase_movement',None):
            val=None  # Payment is attached to the purchase order, not repeated across batches.
        elif name in ('material_names', 'material_specs'):
            items = (line.product if table.model is m.CustomerOrder else line.item for line in lines)
            val = '\n'.join(
                (' '.join(item.name.split()) if name == 'material_names' else item.material_specification) or '—'
                for item in items
            )
        elif name in ('item_specification', 'product_specification'):
            item = getattr(obj, name.removesuffix('_specification'), None)
            val = item.material_specification or '—' if item else '—'
        elif name in ('item', 'product') and isinstance(getattr(obj, name, None), m.Item):
            val = getattr(obj, name).name
        elif name=='quantity' and table.model in (m.InboundOrder,m.OutboundOrder,m.CustomerOrder):
            val=sum((l.quantity for l in lines),Decimal('0'))
        elif key == 'deliveries' and name == 'customer':
            val = obj.customer.name if obj.customer_id else '未登记客户'
        elif key == 'deliveries' and name == 'shipment_purpose':
            val = '送样' if obj.is_sample else '正式发货'
        elif key == 'deliveries' and name == 'signature_status':
            signed = getattr(obj, 'purchase_movement', None) or obj
            val = '已签收' if signed.signed_at else '待签收'
        elif key == 'deliveries' and name in ('amount','unpaid_amount','collection_progress'):
            if name == 'amount':
                val = due
            elif name == 'unpaid_amount':
                val = due - paid
            elif due <= 0:
                val = '无需回款'
            elif not paid:
                val = '未回款 · 0%'
            elif paid >= due:
                val = '已结清 · 100%'
            else:
                rate = (paid * 100 / due).quantize(Decimal('0.01'))
                percent = '<0.01%' if rate == 0 else '>99.99%' if rate == 100 else f'{rate.normalize():f}%'
                val = f'部分回款 · {percent}'
        elif name=='amount' and table.model in (m.InboundOrder,m.OutboundOrder,m.CustomerOrder):
            missing=any(l.unit_price is None for l in lines)
            val=None if missing else sum((l.quantity*l.unit_price for l in lines),Decimal('0'))
            if val is not None and table.model is m.OutboundOrder and obj.outbound_type==m.OutboundKind.SALE:
                val-=obj.discount
        elif table.model is m.Item and name in ('latest_price','latest_date','average_price','price_warning'):
            val=prices.get(obj.pk,{}).get(name)
            if name=='price_warning':val='价差超限，请核对' if val else '正常'
        elif table.model is m.Item and name=='inventory_value':
            val=inventory_value(obj.stock,prices.get(obj.pk,{}).get('average_price'))
        elif name=='operator_name':
            val=getattr(obj,'operator_name','') or str(getattr(obj,'operator','') or '')
        elif table.model is m.PlanningLine and name=='unit':
            val=obj.item.unit if obj.item_id else ''
        elif table.model is m.PlanningLine and name=='amount':
            val=obj.quantity*obj.unit_price if obj.line_type=='material' and obj.quantity is not None and obj.unit_price is not None else None
        else:
            val=_choice_label(obj,name)
        if isinstance(obj,Project) and name in AMOUNTS and not user.can_view_project_amount(obj):val=None
        if isinstance(val,(Decimal,int,float)) and not isinstance(val,bool):
            if name in AMOUNTS:val=Decimal(val).quantize(Decimal('0.01'))
        elif isinstance(val,(date,datetime)):val=val.isoformat(sep=' ') if isinstance(val,datetime) else val.isoformat()
        elif val is not None:val=str(val)
        values[name]=val
    return values


def stock_business_values(objects):
    ids=[o.pk for o in objects]
    def grouped(qs,field,qty):
        return dict(qs.filter(**{field+'__in':ids}).values(field).annotate(v=Sum(qty)).values_list(field,'v'))
    ins=grouped(m.InboundLine.objects,'item_id','quantity')
    outs=grouped(m.OutboundLine.objects.exclude(order__purchase_movement__kind=m.PurchaseMovement.Kind.DIRECT),
                 'item_id','quantity')
    active=m.AssemblyOrder.objects.values('pk')
    production=list(m.StockLedger.objects.filter(ref_type='assembly',ref_id__in=active,item_id__in=ids).values('item_id','ref_id').annotate(v=Sum('change_qty')))
    prod_in=defaultdict(Decimal);prod_out=defaultdict(Decimal)
    for p in production:
        if p['v']>0:prod_in[p['item_id']]+=p['v']
        else:prod_out[p['item_id']]-=p['v']
    ledger_net=dict(m.StockLedger.objects.filter(item_id__in=ids)
                    .values('item_id').annotate(v=Sum('change_qty'))
                    .values_list('item_id','v'))
    sample_net = grouped(m.StockLedger.objects.filter(ledger_type__in=(m.LedgerType.SAMPLE_ISSUE,
                         m.LedgerType.SAMPLE_RETURN)), 'item_id', 'change_qty')
    for obj in objects:
        # Show the ledger-vs-valid-documents difference once; don't count normal
        # outbound ADJUST ledger entries a second time as corrections.
        adjustment=(ledger_net.get(obj.pk,Decimal('0'))
                    -ins.get(obj.pk,Decimal('0'))
                    +outs.get(obj.pk,Decimal('0'))
                    -prod_in.get(obj.pk,Decimal('0'))
                    +prod_out.get(obj.pk,Decimal('0'))-sample_net.get(obj.pk,Decimal('0')))
        for field,mapping in [('valid_in',ins),('valid_out',outs),
                              ('production_in',prod_in),('production_out',prod_out),('sample_net',sample_net)]:
            setattr(obj,field,mapping.get(obj.pk,Decimal('0')))
        obj.adjustments=adjustment


def total_values(rows, visible, *, table_key=None):
    totals={}
    stock_buckets = defaultdict(list)
    split_stock = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and table_key in ('stock', 'items', 'products')
    if split_stock:
        default_type = {'items': '原料', 'products': '成品'}.get(table_key)
        for row in rows:
            values = row['values']
            unit = (values.get('unit') or '').strip()
            if unit:
                stock_buckets[(default_type or values['kind'], unit)].append(values)
    for name,label,_ in visible:
        if name not in SUM_FIELDS:continue
        if split_stock and name in STOCK_QUANTITY_FIELDS:
            for (stock_type, unit), bucket in sorted(stock_buckets.items()):
                quantities = [values.get(name) for values in bucket]
                totals[f'{name}:{stock_type}:{unit}'] = {
                    'label': f'{stock_type} · {label}（{unit}）',
                    'value': sum((v for v in quantities if v is not None), Decimal('0')),
                    'missing': quantities.count(None), 'money': False,
                }
            continue
        vals=[r['values'].get(name) for r in rows]
        numeric=[v for v in vals if isinstance(v,(Decimal,int,float))]
        totals[name]={'label':label,'value':sum(numeric,Decimal('0')),'missing':sum(v is None for v in vals),
                      'money':name in AMOUNTS}
    return totals


def dataset(request,key,table):
    from accounts.departments import can_edit_raw_issue
    from .table_services import managed_purchase_record, production_record_guard
    objects=list(filter_queryset(request,key,table))
    enrich_objects(key,objects,request.user)
    prices=item_purchase_price_map([o.pk for o in objects]) if key in ('items', 'stock') and request.user.can_view_material_cost() else {}
    if key=='stock':stock_business_values(objects)
    rows=[]
    for obj in objects:
        protected=managed_purchase_record(obj) or bool(production_record_guard(obj))
        writable=can_write(request.user,table) and not protected
        if key == 'issues':
            writable = writable and can_edit_raw_issue(request.user, obj)
        if table.model is m.PlanningLine:writable=writable and plan_parent_permission(request.user,obj,True)
        row={'id':obj.pk,'values':row_values(obj,table,key,request.user,prices,key=='plans' and bool(request.GET.get('product'))),'edit':writable,
             'delete':bool(request.user.can_delete() and not protected and (not table.readonly or key=='audit')), 'detail':''}
        if table.detail_url:
            row['detail']=reverse(table.detail_url,args=[obj.pk])
            if table.detail_url=='item_price_history' and not request.user.can_view_material_cost():row['detail']=''
        if key == 'audit':
            row['links'] = [{'label': '打开事项', 'url': reverse('audit_open', args=[obj.pk])}]
        if key == 'items':
            row['links'] = [{'label': '查原料库存', 'url': reverse('stock_report') + '?' + urlencode({
                'kind': m.ItemKind.PURCHASED, 'code': obj.code})}]
        if key == 'deliveries':
            from .views_sales import can_register_delivery_receipt
            if can_register_delivery_receipt(request.user, obj) and (row['values'].get('unpaid_amount') or 0) > 0:
                row['links'] = [{'label': '登记收款', 'url': reverse('receipt_create', args=[obj.pk])}]
            if obj.has_receipts or obj.signed_at:
                row['delete'] = False
        if key in ('items', 'products') and request.user.is_admin_role and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            row['conversion'] = {
                'url': reverse('item_convert', args=[obj.pk, obj.kind]),
                'label': '转为产品' if key == 'items' else '转为原料',
            }
        if key == 'stock':
            raw = obj.kind == m.ItemKind.PURCHASED
            profile_url = (reverse('dashboard') + '?' + urlencode({'code': obj.code}) if raw
                           else reverse('product_detail', args=[obj.pk]))
            row['links'] = [
                {'label': '原料档案' if raw else '产品详情', 'url': profile_url},
                {'label': '库存流水', 'url': reverse('table_page', args=['ledger']) + f'?item={obj.pk}'},
            ]
            if raw and obj.is_active and request.user.can_inbound():
                row['inbound_url'] = reverse('inbound_create') + f'?item={obj.pk}'
        if table.model is m.Category:
            row['detail'] = reverse('product_list' if key == 'product-categories' else 'dashboard') + f'?category={obj.pk}'
        if isinstance(obj,(m.SupplierPayment,m.SupplierInvoice)) and obj.purchase_order_id:
            row['detail']=reverse('purchase_detail',args=[obj.purchase_order_id])
        row['cells']=list(row['values'].values())
        rows.append(row)
        lines = list(obj.lines.all()) if table.model in (m.InboundOrder,m.OutboundOrder,m.CustomerOrder) else []
        if lines:
            permission = price_allowed(request.user, 'delivery_amount') if key == 'deliveries' else (
                request.user.can_view_sales_amount() if key in ('orders','quotations') else request.user.can_view_material_cost())
            row['lines'] = []
            for line in lines:
                item = line.product if table.model is m.CustomerOrder else line.item
                row['lines'].append({
                    'name': item.name, 'specification': item.material_specification, 'code': item.code,
                    'quantity': line.quantity, 'unit': item.unit,
                    'price': line.unit_price if permission else None,
                    'amount': line.quantity * line.unit_price if permission and line.unit_price is not None else None,
                    'show_price': permission, 'remark': line.remark,
                })
    return objects,rows


def filter_options(table, stock_kind=None):
    result=[]
    attributes = attribute_datalists(table.defaults['kind']) if table.model is m.Item and 'kind' in table.defaults else {}
    for key,label in table.filters.items():
        if stock_kind is not None and (key == 'kind' or (key == 'supplier' and stock_kind == m.ItemKind.FINISHED)):
            continue
        f=table.model._meta.get_field(key)
        if f.is_relation:
            qs = f.related_model.objects.all()
            category_kind = stock_kind or table.defaults.get('kind')
            if f.related_model is m.Category and category_kind:
                qs = qs.filter(kind=category_kind)
            options=[(str(o.pk), category_scope_label(o) if f.related_model is m.Category and not category_kind else str(o)) for o in qs]
        else:options=list(f.choices or [])
        if table.model is m.CustomerOrder and table.title == '客户订单' and key == 'status':
            options=[option for option in options if option[0] != 'quotation']
        result.append({'name':key,'label':label,'options':options,'text':not f.is_relation and not f.choices,
                       'suggestions':attributes.get(key)})
    return result


def category_scope_label(category):
    prefix = '产品' if category.kind == m.ItemKind.FINISHED else '原料'
    return f'{prefix} · {category.name}'


def _request_error(exc,status=400):
    errors=exc.message_dict if hasattr(exc,'message_dict') else {'__all__':getattr(exc,'messages',[str(exc)])}
    return JsonResponse({'ok':False,'errors':errors},status=status)


@login_required
def table_page(request,key):
    table=config(key,request.user)
    if key == 'supplier-returns':
        from .views_supplier_returns import return_list
        return return_list(request)
    if key == 'customer-purchase-plans':
        from .views_customer_purchase_plans import plan_list
        return plan_list(request, table)
    if request.GET.get('format') in ('xlsx','print'):
        return table_data(request,key)
    stock_kind = None
    title = table.title
    material_arrivals = key == 'inbound' and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
    if material_arrivals:
        title = '物料到货'
    if key == 'stock':
        try:
            stock_kind, title = stock_scope(request.GET)
        except ValidationError as exc:
            return _request_error(exc)
    ctx={'table_key':key,'table':table,'table_title':title,'visible_columns':columns(table,request.user,key=='plans' and bool(request.GET.get('product'))),
         'can_add':can_add(request.user,key,table),'can_delete':request.user.can_delete() and (not table.readonly or key=='audit'),
         'filter_options':filter_options(table, stock_kind),'group_options':[(n,table.filters.get(n,'产品/订单关联')) for n in table.groups
             if not (stock_kind == m.ItemKind.FINISHED and n == 'supplier')],
         'table_api':reverse('table_data',args=[key]),'table_form':reverse('table_form',args=[key]),
         'table_create_url':(reverse(table.create_url) +
                             ('?status=quotation' if key == 'quotations' else '')
                             if table.create_url else ''),
         'table_zero_fields':[(f,table.model._meta.get_field(f).verbose_name) for f in table.zero_fields],
         'table_readonly':table.readonly,'table_help':''}
    if material_arrivals:
        ctx['table_help'] = '供应商来料入库（采购入库单）'
    if key == 'issues' and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and ctx['can_add']:
        ctx['issue_purchase_list_url'] = reverse('issue_purchase_list')
    if key == 'stock':
        stock_url = reverse('stock_report')
        ctx['stock_scopes'] = [
            {'title': label, 'url': stock_url + ('?' + urlencode({'kind': kind}) if kind else ''),
             'active': kind == stock_kind} for kind, label in stock_scopes().items()
        ]
        ctx['stock_reset_url'] = next(scope['url'] for scope in ctx['stock_scopes'] if scope['active'])
        ctx['stock_kind'] = stock_kind
        ctx['finished_stock_scope'] = stock_kind == m.ItemKind.FINISHED
        ctx['has_finished_batches'] = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
        ctx['table_help'] = ('按成品编码汇总现存量（包括未分批库存）；不含原料。' if ctx['finished_stock_scope'] else
                             '待入库采购和供应商直发不计库存。')
        ctx['table_help'] += ' 冲销/更正/盘点栏与有效单据合计不重复。'
        if request.user.can_view_material_cost():
            ctx['table_help'] += ' 库存计价采用有效入库数量加权采购价，仅用于估值。'
    if key=='plans':
        ctx['table_help']='计划物料与事项保存不扣库存。实际领料提交后才扣库存；事项不计数量和金额。'
    try:
        payload=json.loads(table_data(request,key).content)
        if payload.get('ok'):
            for row in payload['rows']:
                row['display_cells'] = [
                    {'label': column['label'], 'value': value, 'money': column['money'],
                     'lines': value.splitlines() if column['key'] in ('material_names', 'material_specs') and value else ()}
                    for column, value in zip(payload['columns'], row['cells'])
                ]
            ctx['initial_data']=payload
            ctx['initial_rows']=payload['rows']
    except (ValidationError,ValueError):
        pass
    if can_add(request.user,key,table) and not table.create_url:
        if key!='plans':
            ctx['initial_form']=make_form(table,key,request.user)
    return render(request,'inventory/tables/list.html',ctx)


@login_required
def table_data(request,key):
    table=config(key,request.user)
    title = table.title
    try:
        if key == 'stock':
            _, title = stock_scope(request.GET)
        objects,rows=dataset(request,key,table)
    except ValidationError as exc:return _request_error(exc)
    fmt=request.GET.get('format')
    raw_ids=request.GET.get('ids','').strip()
    if fmt in ('xlsx','print') and raw_ids:
        parts=raw_ids.split(',')
        if any(not part.isdigit() for part in parts) or len(set(parts))!=len(parts):
            return _request_error(ValidationError('所选记录编号无效'))
        selected=set(map(int,parts))
        available={obj.pk for obj in objects}
        if not selected or not selected.issubset(available):
            return _request_error(ValidationError('所选记录已不在当前筛选范围，请刷新后重新选择'))
        paired=[(obj,row) for obj,row in zip(objects,rows) if obj.pk in selected]
        objects=[obj for obj,_ in paired]
        rows=[row for _,row in paired]
    visible=columns(table,request.user,key=='plans' and bool(request.GET.get('product')))
    totals=total_values(rows, visible, table_key=key)
    if key=='finance':
        income=sum((o.amount for o in objects if o.kind=='income'),Decimal('0'))
        expense=sum((o.amount for o in objects if o.kind=='expense'),Decimal('0'))
        opening=sum((o.amount for o in objects if o.kind=='opening'),Decimal('0'))
        for name,label,val in [('income','收入',income),('expense','支出',expense),('net','本范围净额（含期初）',opening+income-expense)]:
            totals[name]={'label':label,'value':val,'missing':0,'money':True}

    groups=[]
    group=request.GET.get('group','') if key != 'audit' else ''
    if group:
        if group not in table.groups:return _request_error(ValidationError('不支持该汇总字段'))
        grouped=defaultdict(list)
        for obj,row in zip(objects,rows):
            label = (category_scope_label(obj.category) if key == 'stock' and group == 'category' else
                     row['values']['kind'] if key == 'stock' and group == 'kind' else _choice_label(obj, group))
            if key in ('items', 'products') and group in ATTRIBUTES:
                label = (label or '').strip()
            grouped[str(label or '未指定')].append(row)
        groups=[{'label':name,'count':len(items),'totals':total_values(items, visible, table_key=key)} for name,items in grouped.items()]
    if fmt=='xlsx':
        wb=Workbook();ws=wb.active;ws.title=title if key == 'stock' else '查询结果'
        ws.append([c[1] for c in visible])
        for row in rows:
            ws.append([excel_value(v) for v in row['cells']])
        if any(name in ('material_names', 'material_specs') for name, _, _ in visible):
            from openpyxl.styles import Alignment
            for index, (name, _, _) in enumerate(visible, start=1):
                if name in ('material_names', 'material_specs'):
                    ws.column_dimensions[ws.cell(1, index).column_letter].width = 26
                    for row_index in range(2, len(rows) + 2):
                        ws.cell(row_index, index).alignment = Alignment(vertical='top', wrap_text=True)
        if key == 'audit':
            for col, width in {'A': 22, 'B': 20, 'C': 64}.items():
                ws.column_dimensions[col].width = width
        else:
            ws.append([]);ws.append(['全部所选范围合计 / 条数',len(rows)])
        for v in totals.values():ws.append([v['label'],v['value'],f"缺值 {v['missing']} 条"])
        if groups:
            ws.append([]);ws.append(['分组汇总'])
            for g in groups:
                ws.append([excel_value(g['label']),g['count']]+[f"{v['label']}: {v['value']}（缺值 {v['missing']}）" for v in g['totals'].values()])
        line_rows=[(row,line) for row in rows for line in row.get('lines',[])]
        if line_rows:
            detail=wb.create_sheet('单据明细')
            money=any(line['show_price'] for _,line in line_rows)
            item_label = '产品' if key in ('orders', 'quotations', 'deliveries') else '物料'
            detail_columns = ['记录编号', item_label + '编码', item_label + '名称', item_label + '规格']
            if key == 'deliveries':
                detail_columns.append('收货客户')
            detail.append(detail_columns + ['数量', '单位'] + (['单价', '行金额'] if money else []) + ['备注'])
            for row, line in line_rows:
                values = [row['id'], excel_value(line['code']), excel_value(line['name']), excel_value(line['specification'])]
                if key == 'deliveries':
                    values.append(excel_value(row['values']['customer']))
                detail.append(values + [line['quantity'], excel_value(line['unit'])]
                              + ([line['price'], line['amount']] if money else []) + [excel_value(line['remark'])])
        response=HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = (content_disposition_header(True, title + '.xlsx')
            if key == 'stock' else f'attachment; filename=factory-{key}.xlsx')
        wb.save(response);return response
    if fmt=='print':
        return render(request,'inventory/tables/print.html',{'table_title':title,'columns':visible,
            'rows':rows,'totals':totals,'groups':groups,'filters':request.GET,
            'hide_kind_filter':key == 'stock', 'audit_log': key == 'audit', 'multiline_cells': any(name == 'material_specs' for name, _, _ in visible),
            'has_money':any(c[0] in AMOUNTS for c in visible) or any(line['show_price']
                for row in rows for line in row.get('lines', [])),
            'count':len(rows),'printed_at':datetime.now(),'selected':bool(request.GET.get('ids'))})
    per_page=request.GET.get('page_size','20')
    per_page=int(per_page) if per_page in ('10','20','50','100') else 20
    page=Paginator(rows,per_page).get_page(request.GET.get('page'))
    return JsonResponse({'ok':True,'rows':list(page),'count':len(rows),'page':page.number,
        'pages':page.paginator.num_pages,'totals':totals,'page_totals':total_values(list(page), visible, table_key=key),
        'groups':groups,'columns':[{'key':c[0],'label':c[1],'money':c[0] in AMOUNTS} for c in visible]})


def excel_value(val):
    if isinstance(val,str) and val.lstrip().startswith(('=','+','-','@')):return "'"+val
    return val


def make_form(table,key,user,data=None,instance=None,initial=None):
    if table.model is m.Item:
        from .item_forms import ItemForm, restrict_item_kind
        form=ItemForm(data,instance=instance,initial=initial,default_kind=m.ItemKind.FINISHED if key=='products' else None)
        # Stock changes belong to explicit inbound/stocktake workflows.
        form.fields.pop('stock_qty',None)
        form.fields.pop('new_category',None)
        restrict_item_kind(form, table.defaults['kind'])
        if key == 'products':
            form.fields.pop('purchase_price', None)
            form.fields.pop('purchase_price_date', None)
            form.fields.pop('supplier', None)
            form.fields['code'].label = '成品编码'
            form.fields['name'].label = '产品名称'
        form.fields['category'].required=True
    elif table.model is m.Category:
        from .views_category import CategoryForm
        form = CategoryForm(data, instance=instance, initial=initial, kind=table.defaults['kind'])
    elif table.model is Project:
        from projects.forms import ProjectForm
        form=ProjectForm(data,instance=instance,initial=initial,user=user)
        for f in ['paid_amount','invoiced_amount']:form.fields.pop(f,None)
        for name,label in [('code','档案编号'),('name','档案名称'),('manager','负责人'),('description','档案说明')]:
            form.fields[name].label=label
    elif table.model is FinanceEntry:
        from finance.forms import FinanceEntryForm
        form=FinanceEntryForm(data,instance=instance,initial=initial,user=user)
    else:
        cls=modelform_factory(table.model,fields=table.fields)
        form=cls(data,instance=instance,initial=initial)
        if table.model in (ProjectInvoice, ProjectReceipt):
            form.fields['project'].label = '历史履约档案'
    for name,f in list(form.fields.items()):
        if name in AMOUNTS:
            permission='finance' if table.model is FinanceEntry else ('sales' if table.model in (Project,ProjectInvoice,ProjectReceipt,m.Receipt) else 'purchase_finance' if table.model is m.SupplierInvoice else 'purchase')
            allowed_price = (can_view_product_material_price(user) if key == 'plans' and instance and instance.product_id
                             else price_allowed(user, permission, editing=True))
            if not allowed_price:form.fields.pop(name);continue
        if isinstance(f,forms.DateField):
            f.widget=forms.DateInput(format='%Y-%m-%d',attrs={'type':'date'})
            if (not instance or not instance.pk) and key != 'environmental-documents':f.initial=date.today()
        if isinstance(f.widget,forms.Textarea):f.widget.attrs.update(rows=3)
        if name in ('summary','title','note','remark','description','purpose'):f.widget.attrs['class']='wide-text'
        target=FK_TARGETS.get(name)
        if key == 'products' and name == 'category':
            target = 'product-categories'
        if target and isinstance(f,forms.ModelChoiceField):
            f.widget.attrs['data-quick-table']=target
        if isinstance(f,forms.ModelChoiceField):
            if hasattr(f.queryset.model,'is_active'):f.queryset=f.queryset.filter(is_active=True)
            if name=='order' and table.model is m.Receipt:f.queryset=f.queryset.filter(outbound_type=m.OutboundKind.SALE)
            if (table.model,name) in ((m.SupplierPayment,'order'),(m.SupplierInvoice,'inbound_order'),(m.Receipt,'order')):
                f.queryset=f.queryset.filter(purchase_movement__isnull=True)
        if name=='operator_name' and not data and not instance:f.initial=user.get_full_name() or user.username
    return form


def form_payload(request,key,table,form,**extra):
    html=render_to_string('inventory/tables/fields.html',{'form':form},request=request)
    return {'ok':not form.errors,'html':html,**extra}


def get_parent(request,instance=None):
    values={}
    for name in ('project','product','customer_order'):
        raw=request.GET.get(name,'')
        if raw:
            if not raw.isdigit():raise ValidationError('所属档案编号无效')
            values[name+'_id']=int(raw)
    if instance:
        values={n+'_id':getattr(instance,n+'_id') for n in ('project','product','customer_order') if getattr(instance,n+'_id')}
    if len(values)!=1:raise ValidationError('请指定唯一的所属产品或订单')
    if 'project_id' in values:get_object_or_404(Project,pk=values['project_id'])
    if 'product_id' in values:get_object_or_404(m.Item,pk=values['product_id'],kind=m.ItemKind.FINISHED)
    if 'customer_order_id' in values:get_object_or_404(m.CustomerOrder,pk=values['customer_order_id'])
    return values


@login_required
@transaction.atomic
def table_form(request,key):
    table=config(key,request.user)
    if key == 'supplier-returns':
        from .views_supplier_returns import return_legacy_form
        return return_legacy_form(request)
    if not can_write(request.user,table):raise PermissionDenied('没有维护该表格的权限')
    if table.create_url:raise PermissionDenied('该单据须使用业务表单维护')
    pk=request.GET.get('id','')
    if pk and not pk.isdecimal():
        raise Http404
    source = (m.Item.objects.filter(**table.defaults).select_for_update()
              if pk and request.method == 'POST' and table.model is m.Item else base_queryset(key, table))
    instance=get_object_or_404(source,pk=pk) if pk else None
    if table.model is m.Item:
        from copy import copy
        from .item_duplicates import duplicate_check, lock_identity
        original = copy(instance) if instance else None
    if instance is None and not can_add(request.user,key,table):
        raise PermissionDenied('没有新增该资料的权限')
    from .table_services import guard_purchase_record, managed_purchase_record
    if instance and managed_purchase_record(instance):
        return _request_error(ValidationError('请在原采购单或关联送货单办理。'), status=403)
    initial={}
    if not instance:
        for f in table.fields:
            if request.GET.get(f):initial[f]=request.GET[f]
    if key=='plans':
        try:parent=get_parent(request,instance)
        except ValidationError as exc:return _request_error(exc)
        obj=instance or m.PlanningLine(**parent)
        if not plan_parent_permission(request.user,obj,True):raise PermissionDenied('没有维护该档案计划的权限')
        if not instance:instance=obj
        initial['line_type']=request.GET.get('line_type','material')
    data=request.POST if request.method=='POST' else None
    if data is not None:
        data=data.copy()
        for f in ('name','code'):
            if f in data:data[f]=data[f].strip()
    if data is not None and not pk and key in ('customers','suppliers') and not data.get('code'):
        data['code']=m.DocSequence.next_no('KH' if key=='customers' else 'GYS')
    form=make_form(table,key,request.user,data,instance,initial)
    if data is None:return JsonResponse(form_payload(request,key,table,form))
    # Duplicate names are a user decision, never a silent merge of different models.
    if table.model is not m.Item and not pk and 'name' in form.fields and data.get('name'):
        dup=base_queryset(key,table).filter(name__iexact=data['name']).first()
        if dup:
            return JsonResponse({'ok':False,'duplicate':{'id':dup.pk,'label':str(dup),'unit':getattr(dup,'unit',''),'active':getattr(dup,'is_active',True)},
                **{'html':render_to_string('inventory/tables/fields.html',{'form':form},request=request)},
                'errors':{'name':['发现同名资料，请选用已有资料，或修改名称/型号后保存']}},status=409)
    if not form.is_valid():return JsonResponse(form_payload(request,key,table,form,errors=form.errors),status=400)
    if table.model is m.Item:
        lock_identity(form.instance)
        match = duplicate_check(request, form.instance, original=original, scope=key)
        if match:
            from .views_issue_purchasing import raw_option
            extra = ({'duplicate': raw_option(match['duplicate'], include_stock=False)} if 'duplicate' in match
                     else {'confirm_variant': {'token': match['token'], 'labels': match['labels']}})
            return JsonResponse(form_payload(request, key, table, form, errors={'name': [match['message']]},
                                             **extra) | {'ok': False}, status=409)
    obj=form.save(commit=False)
    if key=='products':obj.kind=m.ItemKind.FINISHED
    if hasattr(obj,'operator_id') and not obj.operator_id:obj.operator=request.user
    old_parent=None
    if obj.pk:
        old=table.model.objects.get(pk=obj.pk)
        old_parent=getattr(old,'order_id',None) or getattr(old,'project_id',None)
    try:
        with transaction.atomic():
            if obj.pk:
                existing=table.model.objects.select_for_update().get(pk=obj.pk)
                guard_purchase_record(existing)
                if key == 'customer-purchase-plans':
                    obj.validate_order_identity(existing)
                if isinstance(obj,m.Receipt):
                    old_parent = existing.order_id
                    receipt_updated = any(getattr(existing, field) != getattr(obj, field)
                                          for field in ('order_id','receipt_date','amount','method','note'))
                if isinstance(obj,m.Item) and obj.kind!=existing.kind:
                    raise ValidationError({'kind':'物料类型已变化，请刷新后重试'})
            if key == 'customer-purchase-plans' and not m.Item.objects.select_for_update().filter(
                    pk=obj.product_id, kind=m.ItemKind.FINISHED, is_active=True).exists():
                raise ValidationError({'product':'该产品已停用或不再属于产品档案。'})
            lock_financial_parent(obj,old_parent)
            guard_purchase_record(obj)
            if isinstance(obj,m.SupplierInvoice) and obj.inbound_order_id and obj.inbound_order.supplier_id!=obj.supplier_id:
                raise ValidationError({'inbound_order':'入库单供应商与发票供应商不一致'})
            validate_financial(obj)
            if isinstance(obj,m.PlanningLine):
                if obj.line_type=='material' and obj.unit_price is None:
                    from .pricing import estimated_unit_cost
                    obj.unit_price=estimated_unit_cost(obj.item, obj.date)[0]
                obj.full_clean()
            before_price=None
            if isinstance(obj,m.Item) and obj.pk:before_price=m.Item.objects.get(pk=obj.pk).purchase_price
            if key == 'customer-purchase-plans' and obj.pk:
                obj.save(update_fields=form.fields.keys())
            else:
                obj.save()
            form.save_m2m();sync_balances(obj,old_parent)
            if isinstance(obj,m.Receipt) and (not pk or receipt_updated):
                from .internal_notices import receipt_changed
                receipt_changed(obj, request.user, 'receipt_updated' if pk else 'receipt_added', previous_order=old_parent)
            if isinstance(obj,m.Item) and (before_price != obj.purchase_price or (not pk and obj.purchase_price is not None)):
                m.ItemPriceHistory.objects.create(item=obj,unit_price=obj.purchase_price,
                    effective_date=obj.purchase_price_date or date.today(),source=m.ItemPriceHistory.Source.MANUAL,
                    note='资料表维护参考价',changed_by=request.user)
            audit(request.user,key,'edit' if pk else 'create',[obj.pk])
    except (ValidationError,ValueError,IntegrityError) as exc:
        if isinstance(exc,ValidationError):
            for name,errors in (exc.message_dict if hasattr(exc,'message_dict') else {'__all__':exc.messages}).items():
                form.add_error(name if name in form.fields else None,errors)
        else:form.add_error(None,'资料已变化或存在重复，请核对字段后重试' if isinstance(exc,IntegrityError) else str(exc))
        return JsonResponse(form_payload(request,key,table,form,errors=form.errors),status=400)
    return JsonResponse({'ok':True,'id':obj.pk,'label':str(obj),'unit':getattr(obj,'unit',''),'message':'已保存',
                         **({'material_specification': obj.material_specification} if isinstance(obj, m.Item) else {})})


def selection(request,key,table,payload):
    qs=filter_queryset(request,key,table)
    scope=payload.get('scope','selected')
    if scope not in ('selected','all'):raise ValidationError('请选择本页勾选或全部筛选结果')
    if scope=='selected':
        ids=payload.get('ids',[])
        if not isinstance(ids,list) or not ids or any(not str(x).isdigit() for x in ids):raise ValidationError('请勾选记录')
        ids={int(x) for x in ids}
        qs=qs.filter(pk__in=ids)
        if qs.count()!=len(ids):raise ValidationError('部分记录不属于当前筛选范围，请刷新')
    return qs


def fingerprint(qs):
    raw=list(qs.order_by('pk').values())
    return hashlib.sha256(json.dumps(raw,sort_keys=True,default=str,ensure_ascii=False).encode()).hexdigest()


@login_required
@require_POST
def table_action(request,key):
    table=config(key,request.user)
    if key == 'supplier-returns':
        raise PermissionDenied('退货单须在详情办理取消，只有未提交草稿可删除。')
    if not request.user.can_delete() or (table.readonly and key!='audit'):raise PermissionDenied('仅管理员可批量维护开放的表格')
    try:
        payload=json.loads(request.body)
        qs=selection(request,key,table,payload)
        action=payload.get('action','delete')
        field=payload.get('field','')
        if action not in ('delete','zero'):raise ValidationError('操作不支持')
        if action=='zero' and (key=='audit' or field not in table.zero_fields):raise ValidationError('该字段不允许清零；日志、库存、金额和台账禁止直接清零')
        ids=list(qs.values_list('pk',flat=True))
        if not ids:raise ValidationError('当前范围没有可操作记录')
        state={'key':key,'user':request.user.pk,'ids':sorted(ids),'hash':fingerprint(qs),
               'action':action,'field':field,'scope':payload.get('scope','selected')}
        if not payload.get('token'):
            if key == 'audit':
                impact = '永久删除所选日志，不影响业务数据，也不会生成新的操作日志。'
            elif action == 'delete':
                impact = '将按单据逐笔校验并反冲库存；有关联付款、收款或历史引用时整批拒绝'
            else:
                impact = f'仅清零 {table.model._meta.get_field(field).verbose_name}，库存与金额不变'
            return JsonResponse({'ok':True,'preview':True,'count':len(ids),
                'scope':'全部筛选结果' if state['scope']=='all' else '本页勾选记录',
                'impact':impact,
                'token':signing.dumps(state,salt='factory-tables')})
        signed=signing.loads(payload['token'],salt='factory-tables',max_age=300)
        if signed!=state:raise ValidationError('筛选范围或资料已变化，请重新预览确认')
        with transaction.atomic():
            targets=table.model.objects.filter(pk__in=ids)
            locks=targets.select_for_update().order_by('pk')
            locked=list(locks.values_list('pk', flat=True) if key == 'audit' else locks)
            if fingerprint(qs)!=state['hash'] or len(locked)!=len(ids):raise ValidationError('资料已变化，请刷新后重试')
            if key == 'audit':
                targets.delete()
                return JsonResponse({'ok':True,'count':len(ids),'message':'所选操作日志已删除'})
            # Lock all affected item rows in a stable order before reversal.
            item_ids=set()
            customer_order_numbers=set()
            for obj in locked:
                if isinstance(obj,(m.InboundOrder,m.OutboundOrder)):
                    item_ids.update(obj.lines.values_list('item_id',flat=True))
                if isinstance(obj,m.OutboundOrder) and obj.outbound_type==m.OutboundKind.SALE and obj.sales_order_no:
                    customer_order_numbers.add(obj.sales_order_no)
                if isinstance(obj,m.AssemblyOrder):
                    item_ids.update(m.StockLedger.objects.filter(ref_type='assembly',ref_id=obj.pk).values_list('item_id',flat=True))
            list(m.CustomerOrder.objects.select_for_update().filter(order_no__in=customer_order_numbers).order_by('pk'))
            list(m.Item.objects.select_for_update().filter(pk__in=item_ids).order_by('pk'))
            for obj in locked:
                if action=='delete':delete_record(obj,request.user)
                else:setattr(obj,field,0);obj.save(update_fields=[field])
            audit(request.user,key,action,ids,field=field,scope=state['scope'])
        return JsonResponse({'ok':True,'count':len(ids),'message':'操作完成'})
    except (ValidationError,ValueError,ProtectedError,signing.BadSignature,TypeError,KeyError,IntegrityError) as exc:
        if isinstance(exc,ProtectedError):exc=ValidationError('记录已有其他业务引用，请保留历史并先处理关联业务；本批次未执行')
        if isinstance(exc,signing.BadSignature):exc=ValidationError('预览已过期，请重新预览确认')
        return _request_error(exc)


@login_required
def table_catalog(request):
    data={key:{'title':table.title,'write':can_write(request.user,table),'can_add':can_add(request.user,key,table),
        'form':reverse('table_form',args=[key]),'create':reverse(table.create_url) if table.create_url else ''}
        for key,table in CATALOG.items() if allowed(request.user,table.read)}
    if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and can_write(request.user, CATALOG['issues']):
        data['issue-raw'] = {'title': '原料档案', 'can_add': True, 'form': reverse('issue_quick_raw')}
    return JsonResponse({'ok':True,'tables':data,'selectors':FK_TARGETS})


@login_required
@transaction.atomic
def attachment_list(request,key,pk):
    table=config(key,request.user)
    queryset = base_queryset(key,table)
    if request.method == 'POST' and key in ('items', 'products'):
        queryset = m.Item.objects.select_for_update().filter(**table.defaults)
    if request.method == 'POST' and key == 'supplier-returns':
        queryset = m.SupplierReturnRecord.objects.select_for_update()
    obj=get_object_or_404(queryset,pk=pk)
    if customer_document_attachment_restricted(request.user,key):
        if request.method=='POST':raise PermissionDenied('客户单据凭证不向采购角色开放')
        return JsonResponse({'ok':True,'files':[],'can_upload':False})
    if request.method=='POST':
        writable=can_write(request.user,table)
        if key=='plans':writable=writable and plan_parent_permission(request.user,obj,True)
        if not writable:raise PermissionDenied('没有上传凭证的权限')
        upload=request.FILES.get('attachment')
        if not upload or upload.size>100*1024*1024:return _request_error(ValidationError('请选择不超过 100MB 的附件'))
        record=m.TableAttachment(table=key,object_id=pk,original_name=Path(upload.name).name,uploaded_by=request.user)
        try:
            record.file=upload;record.save()
            audit(request.user,key,'attachment_upload',[pk],attachment=record.pk)
        except Exception:
            if record.file.name:record.file.delete(save=False)
            raise
    files=m.TableAttachment.objects.filter(table=key,object_id=pk)
    rows=[{'name':a.original_name,'url':reverse('table_attachment_download',args=[a.pk]),'id':a.pk} for a in files]
    if key=='finance':
        from finance.models import FinanceAttachment
        rows.extend({'name':a.original_name,'url':reverse('finance_attachment_download',args=[a.pk]),'id':'legacy-'+str(a.pk)} for a in FinanceAttachment.objects.filter(entry_id=pk))
    return JsonResponse({'ok':True,'files':rows,'can_upload':can_write(request.user,table)})


@login_required
def attachment_download(request,pk):
    attachment=get_object_or_404(m.TableAttachment,pk=pk)
    table=config(attachment.table,request.user)
    if customer_document_attachment_restricted(request.user,attachment.table):
        raise PermissionDenied('客户单据凭证不向采购角色开放')
    get_object_or_404(base_queryset(attachment.table,table),pk=attachment.object_id)
    try:response=FileResponse(attachment.file.open('rb'),as_attachment=True,filename=attachment.original_name)
    except FileNotFoundError:raise Http404('附件文件不存在')
    response['X-Content-Type-Options']='nosniff'
    return response


def customer_document_attachment_restricted(user,key):
    return user.is_factory_purchase_only and key in ('orders','quotations','deliveries')


@login_required
def price_settings(request):
    if not request.user.is_admin_role:raise PermissionDenied('仅管理员可配置价格口径')
    instance=m.TablePreference.objects.first() or m.TablePreference()
    cls=modelform_factory(m.TablePreference,fields=('cost_policy','warning_percent'))
    form=cls(request.POST if request.method=='POST' else None,instance=instance)
    if request.method=='POST' and form.is_valid():
        with transaction.atomic():
            obj=form.save();audit(request.user,'settings','price_policy',[obj.pk],policy=obj.cost_policy,warning=str(obj.warning_percent))
        return JsonResponse({'ok':True,'message':'价格设置已保存；历史单据价格不变'})
    return JsonResponse(form_payload(request,'settings',None,form),status=400 if form.errors else 200)


def table_alias(key,original):
    """Keep existing URL names, and keep form redirects inside document dialogs."""
    @login_required
    def view(request,*args,**kwargs):
        if request.method!='GET' or not allowed(request.user,CATALOG[key].read):return original(request,*args,**kwargs)
        return table_page(request,key)
    view.__name__='table_'+key.replace('-','_')
    return view


def enrich_objects(key,objects,user):
    """Party/order summaries and running balances retain their own date scopes."""
    from django.db.models import F, ExpressionWrapper
    amount_expr=ExpressionWrapper(F('lines__quantity')*F('lines__unit_price'),output_field=DecimalField(max_digits=20,decimal_places=2))
    ids=[o.pk for o in objects]
    if key in ('suppliers','customers','orders'):
        source=m.InboundOrder if key=='suppliers' else m.OutboundOrder
        field='supplier_id' if key=='suppliers' else ('sales_order_no' if key=='orders' else 'customer_id')
        selected=[o.order_no for o in objects] if key=='orders' else ids
        qs=source.objects.filter(**{field+'__in':selected})
        if source is m.OutboundOrder:qs=qs.filter(outbound_type=m.OutboundKind.SALE)
        else:qs=qs.filter(purchase_movement__isnull=True)
        attrs=['pk',field,'paid_amount'] if source is m.InboundOrder else ['pk',field,'received_amount','discount']
        grouped=defaultdict(lambda:{'amount':Decimal('0'),'paid':Decimal('0'),'count':0})
        for row in qs.order_by().values(*attrs).annotate(total=Sum(amount_expr)):
            g=grouped[row[field]];g['amount']+=(row['total'] or 0)-row.get('discount',0);g['paid']+=row.get('paid_amount',row.get('received_amount',0)) or 0;g['count']+=1
        if key=='suppliers' and (user.can_view_purchase_price() or user.is_finance_role):
            from .purchase_services import orders_with_activity, summarize
            for order in orders_with_activity(m.PurchaseOrder.objects.filter(supplier_id__in=ids).exclude(status=m.PurchaseStatus.CANCELLED)):
                s=summarize(order)
                g=grouped[order.supplier_id]
                g['amount']+=s['fulfilled'];g['paid']+=s['paid'];g['count']+=1
                g['prepaid']=g.get('prepaid',Decimal('0'))+s['prepaid']
        for obj in objects:
            values=grouped[obj.order_no if key=='orders' else obj.pk]
            obj.business_amount=values['amount'];obj.business_paid=values['paid'];obj.business_unpaid=values['amount']-values['paid']+values.get('prepaid',0);obj.business_count=values['count']
    if key=='finance':
        balances=defaultdict(Decimal);running={}
        for row in FinanceEntry.objects.order_by('date','id').values('pk','account_id','amount','kind'):
            balances[row['account_id']]+=(-row['amount'] if row['kind']=='expense' else row['amount']);running[row['pk']]=balances[row['account_id']]
        for obj in objects:obj.running_balance=running[obj.pk]


@login_required
@require_safe
def audit_open(request, pk):
    config('audit', request.user)
    from .audit_navigation import destination
    event = get_object_or_404(m.TableOperationAudit, pk=pk)
    url, removed = destination(event)
    if removed:
        from django.contrib import messages
        messages.info(request, '原记录已删除，已打开对应列表。')
    return redirect(url)
