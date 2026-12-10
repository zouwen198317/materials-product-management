from dataclasses import dataclass
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db.models import Case, Exists, OuterRef, Q, Subquery, Value, When
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from accounts.departments import (DEPARTMENT_LABELS, can_access_finished_samples, can_create_products,
                                  can_issue_raw, department_navigation, departments_for_user, workspace_departments_for_user)
from accounts.internal_messages import department_deliveries, personal_messages
from accounts.models import InternalDecision, InternalMessage, InternalMessageKind
from . import models as m
from .issue_purchasing import visible_requests
from .purchase_services import purchase_read, purchase_write
from .table_registry import CATALOG, can_write
from .views_engineering_tests import visible_test_requests
from .views_finished_samples import visible_samples


ALIASES = {
    '成品样品领用': '成品领料单 样品申请 样品出库', '采购单列表': '采购订单 采购合同 物料采购列表',
    '领料单': '原料领用 领料出库', '领料记录': '原料领用 领料出库', '发货单列表': '送货单 客户送样',
    '原料列表': '物料列表 原料档案', '原料分类': '物料分类', '产品列表': '成品列表 产品档案',
    '客户订单': '销售订单 打样 送样', '客户管理': '客户资料 客户列表', '收支明细': '财务登记 工资 水电 报销',
    '公司经营收支': '进账 支出 收入 流水', '工程送检待办': '工程测试 测试报告',
    '个人信息平台': '个人信息箱 内部消息 通知', '部门信息平台': '部门信息面板 部门通知',
}


def page_link(route, params=None, args=()):
    return reverse(route, args=args) + (f'?{urlencode(params)}' if params else '')


def entry_results(user, q, limit):
    found = {}

    def add(label, url, group='', aliases='', kind='入口'):
        title = label.casefold()
        words = (title, aliases.casefold(), group.casefold())
        if not all(any(part in word for word in words) for part in q.casefold().split()):
            return
        rank = 0 if title == q.casefold() else 1 if title.startswith(q.casefold()) else 2 if q.casefold() in title else 3
        rank += 1 if kind == '新建表单' else 0
        result = {'title': label, 'type': kind, 'detail': group, 'url': url}
        if url not in found or rank < found[url][0]:
            found[url] = (rank, result)

    for code in workspace_departments_for_user(user):
        label = DEPARTMENT_LABELS[code]
        add(label, page_link('department_workspace', args=[code]), '部门工作台')
        for group in department_navigation(user, code):
            for link in group['links']:
                name = link['label']
                add(name, link['url'], label, ALIASES.get(name, ''))
    for label, route in (('工作台', 'workspace_home'), ('所有模块', 'all_modules'), ('改善建议', 'suggestions'),
                         ('个人信息平台', 'internal_inbox'), ('产品列表', 'product_list'), ('原料列表', 'dashboard')):
        add(label, page_link(route), aliases=ALIASES.get(label, ''))
    if departments_for_user(user):
        add('部门信息平台', page_link('department_messages_home'), aliases=ALIASES['部门信息平台'])
    add('我的待签核', page_link('internal_inbox', {'tab': 'sign'}), '个人信息平台', '签核待办 待我签核')
    for scope, label, aliases in (('purchased', '原料库存', '物料库存 原材料仓库 库存总览 库存纵览'),
                                  ('finished', '产品库存', '成品仓库 成品库存 库存总览 库存纵览')):
        add(label, page_link('stock_report', {'kind': scope}), aliases=aliases)

    if purchase_read(user):
        add('采购单列表', page_link('purchase_list'), '采购部', ALIASES['采购单列表'])
    if can_issue_raw(user) or purchase_write(user):
        add('缺料采购需求', page_link('issue_purchase_list'), '领料与采购', '原料缺货 缺料转采购')
    if can_access_finished_samples(user):
        add('成品样品领用', page_link('finished_sample_list'), aliases=ALIASES['成品样品领用'])
        add('新建成品样品领用申请', page_link('finished_sample_list', {'new': 1}) + '#sample-application',
            '成品样品领用', '成品领料单', '新建表单')
    for label, route, permitted, group, aliases in (
        ('新建采购单', 'purchase_create', purchase_write(user), '采购部', '新增物料采购 采购合同'),
        ('新增领料单', 'issue_create', can_issue_raw(user), '原料领料', '新建领料单 领料出库'),
        ('新增入库单', 'inbound_create', can_write(user, CATALOG['inbound']), '原料库存', '新建入库单'),
        ('新建客户订单', 'customer_order_create', user.is_sales, '业务部', '销售订单'),
        ('新建报价单', 'quotation_create', user.is_sales, '业务部', '客户报价'),
        ('新建发货单', 'delivery_create', can_write(user, CATALOG['deliveries']), '业务部', '新建送货单'),
        ('新建产品', 'product_create', can_create_products(user), '产品档案', '新增产品'),
    ):
        if permitted:
            add(label, page_link(route), group, aliases, '新建表单')

    return [result for _, result in sorted(found.values(), key=lambda item: (item[0], len(item[1]['title'])))][:limit]


@dataclass
class RecordSource:
    label: str
    rows: object
    route: str
    titles: tuple
    details: tuple = ()
    extra: tuple = ()
    prefix: str = ''
    pad: int = 0
    query_param: str = ''

    def match(self, q, limit):
        lookup = Q()
        exact = Q()
        if self.prefix:
            number = q.upper().removeprefix(self.prefix)
            if number.isascii() and number.isdecimal() and len(number) < 19:
                lookup |= Q(pk=int(number))
                exact |= Q(pk=int(number))
        for field in (*self.titles, *self.details, *self.extra):
            lookup |= Q(**{field + '__icontains': q})
        for field in self.titles:
            exact |= Q(**{field + '__iexact': q})
        fields = tuple(dict.fromkeys(('pk', *self.titles, *self.details)))
        rank = Case(When(exact, then=Value(0)), default=Value(1)) if exact else Value(1)
        return self.rows.filter(lookup).annotate(search_rank=rank).order_by('search_rank', '-pk').values(
            'search_rank', *fields)[:limit]

    def result(self, row):
        pk = row['pk']
        title = next((row[f] for f in self.titles if row[f]), '')
        if self.prefix:
            title = self.prefix + str(pk).zfill(self.pad)
        url = (page_link(self.route, {self.query_param: title}) if self.query_param else
               page_link(self.route, args=[pk]))
        return {'title': title, 'type': self.label, 'url': url,
                'detail': ' · '.join(str(row[f]) for f in self.details if row[f])}


def record_sources(user):
    orders, outbound, items = m.CustomerOrder.objects, m.OutboundOrder.objects, m.Item.objects
    yield RecordSource('客户订单', orders.exclude(status=m.CustomerOrderStatus.QUOTATION),
                       'customer_order_detail', ('order_no',), ('customer__name',))
    yield RecordSource('报价单', orders.filter(status=m.CustomerOrderStatus.QUOTATION),
                       'customer_order_detail', ('order_no',), ('customer__name',))
    if purchase_read(user):
        yield RecordSource('采购单', m.PurchaseOrder.objects.all(),
                           'purchase_detail', ('order_no',), ('supplier__name',))
    delivery = outbound.filter(outbound_type=m.OutboundKind.SALE)
    if not purchase_read(user) and not user.can_view_sales_amount():
        delivery = delivery.filter(purchase_movement__isnull=True)
    yield RecordSource('发货单', delivery, 'delivery_detail', ('delivery_no', 'order_no'), ('customer__name',), ('sales_order_no',))
    yield RecordSource('原料领料单', outbound.filter(outbound_type=m.OutboundKind.PROJECT),
                       'issue_detail', ('order_no',), ('customer__name',), ('usage_note',))
    yield RecordSource('入库单', m.InboundOrder.objects.all(), 'inbound_detail', ('order_no',), ('supplier__name',))
    yield RecordSource('生产排单', m.ProductionSchedule.objects.all(), 'production_schedule_detail',
                       ('order_no',), ('product__name',), ('customer_order__order_no',))
    catalog_details = ('name', 'model_no', 'size_spec', 'thermal_conductivity', 'manufacturer', 'spec')
    yield RecordSource('成品', items.filter(kind=m.ItemKind.FINISHED), 'product_detail', ('code',), catalog_details)
    yield RecordSource('原料', items.filter(kind=m.ItemKind.PURCHASED), 'dashboard',
                       ('code',), catalog_details, query_param='code')
    if can_access_finished_samples(user):
        yield RecordSource('成品样品领用单', visible_samples(user), 'finished_sample_detail', (),
                           ('product_label',), ('purpose',), prefix='YP-')
    if can_issue_raw(user) or purchase_write(user):
        yield RecordSource('缺料采购需求', visible_requests(user), 'issue_purchase_detail', (),
                           extra=('payload__header__usage_note',), prefix='LLCG-')
    yield RecordSource('送检申请', visible_test_requests(user), 'engineering_test_detail', (),
                       ('item_name', 'item_code'), ('batch',), prefix='TST-', pad=6)


def message_results(user, q, limit):
    direct = Q(pk__in=personal_messages(user).values('pk'))
    departments = department_deliveries(user).filter(message_id=OuterRef('pk')).order_by('department')
    rows = InternalMessage.objects.filter(direct | Exists(departments))
    for term in q.split():
        matches = Q(title__icontains=term) | Q(sender_name__icontains=term) | Q(body__icontains=term)
        kind_codes = [code for code, label in InternalMessageKind.choices if term in label]
        if term == '签核':
            kind_codes.append(InternalMessageKind.WORKFLOW)
        decision_codes = [code for code, label in InternalDecision.choices if term in label]
        rows = rows.filter(matches | Q(kind__in=kind_codes) | Q(decision__in=decision_codes))
    rows = rows.annotate(
        search_rank=Case(When(title__iexact=q, then=Value(0)), default=Value(1)),
        department_code=Case(When(direct, then=Value('')), default=Subquery(departments.values('department')[:1])),
    ).order_by('search_rank', '-pk').values('pk', 'title', 'sender_name', 'kind', 'decision', 'department_code')[:limit]

    results = []
    for row in rows:
        code = row['department_code']
        scope = f'{DEPARTMENT_LABELS[code]}信息面板' if code else '个人信息平台'
        decision_label = InternalDecision(row['decision']).label if row['decision'] in InternalDecision.values else ''
        results.append({
            'title': row['title'], 'type': dict(InternalMessageKind.choices).get(row['kind'], '内部消息'),
            'detail': ' · '.join(filter(None, (scope, row['sender_name'], decision_label))),
            'url': (page_link('department_message_detail', args=[code, row['pk']]) if code else
                    page_link('internal_detail', args=[row['pk']])),
            'pending': row['decision'] == InternalDecision.PENDING,
        })
    return results


def search(user, q, *, compact=False):
    entries = entry_results(user, q, 6 if compact else 30) if q else []
    records = []
    if len(q) >= 2:
        per_source = 3 if compact else 6
        for source in record_sources(user):
            for row in source.match(q, per_source):
                records.append((row['search_rank'], source.result(row)))
        records.sort(key=lambda pair: pair[0])
    return {'entries': entries, 'records': [data for _, data in records[:(6 if compact else 36)]],
            'notices': message_results(user, q, 6 if compact else 36) if len(q) >= 2 else []}


@login_required
@require_safe
@never_cache
def search_page(request):
    q = request.GET.get('q', '').strip()[:80]
    return render(request, 'inventory/global_search/results.html', {'search_query': q, **search(request.user, q)})


@login_required
@require_safe
@never_cache
def search_suggestions(request):
    q = request.GET.get('q', '').strip()[:80]
    return JsonResponse(search(request.user, q, compact=True))
