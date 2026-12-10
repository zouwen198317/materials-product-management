"""Department workspaces; each department owns its own action list."""
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse

from accounts.departments import (
    DEPARTMENT_LABELS,
    can_create_products,
    department_navigation,
    workspace_departments_for_user,
)


REFERENCE_TILES = (
    ('物料到货', 'inbound_list'), ('来料清点', 'incoming_count_report'),
    ('供应商退货', 'table:supplier-returns'), ('送货单报表', 'delivery_detail_report'),
    ('环保资料展示', 'table:environmental-documents'), ('送货单对账', 'delivery_reconcile_report'),
    ('报价单', 'quotation_list'), ('月度对账单', 'delivery_monthly_report'),
    ('客户订单', 'customer_order_list'), ('客户采购计划', 'table:customer-purchase-plans'),
    ('送货单管理', 'delivery_list'), ('箱条码标签', 'delivery_carton_labels'),
    ('延期未交报表', 'overdue_delivery_report'),
)


def reference_tiles(sections):
    visible = {link['url'] for section in sections for group in section['groups'] for link in group['links']}
    result = []
    for label, route in REFERENCE_TILES:
        url = reverse('table_page', args=[route.removeprefix('table:')]) if route.startswith('table:') else reverse(route)
        if url in visible:
            result.append({'label': label, 'url': url})
    return result


@login_required
def workspace_home(request):
    available = workspace_departments_for_user(request.user)
    if not available:
        available = []
    request.session.pop('active_department', None)
    sections = [
        {'code': code, 'name': DEPARTMENT_LABELS[code],
         'groups': department_navigation(request.user, code)}
        for code in available
    ]
    # The all-departments workspace is one entrance area. Keep each page once
    # even when multiple departments can access it.
    seen_urls = set()
    for section in sections:
        unique_groups = []
        for group in section['groups']:
            links = [link for link in group['links']
                     if link['url'] not in seen_urls]
            seen_urls.update(link['url'] for link in links)
            if links:
                unique_groups.append({**group, 'links': links})
        section['groups'] = unique_groups
    sections = [section for section in sections if section['groups']]
    portal = getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and request.resolver_match.url_name == 'workspace_home'
    tiles = reference_tiles(sections) if portal else []
    tile_urls = {link['url'] for link in tiles}
    other_sections = []
    if portal:
        for section in sections:
            groups = []
            for group in section['groups']:
                links = [link for link in group['links'] if link['url'] not in tile_urls]
                if links:
                    groups.append({**group, 'links': links})
            if groups:
                other_sections.append({**section, 'groups': groups})
    return render(request, 'inventory/workspace_portal.html' if portal else 'inventory/workspace.html', {
        'is_all_departments': True,
        'department_sections': sections,
        'reference_tiles': tiles,
        'other_sections': other_sections,
        'available_departments': [
            {'code': code, 'name': DEPARTMENT_LABELS[code],
             'url': reverse('department_workspace', args=[code]),
             'active': False}
            for code in available
        ],
    })


@login_required
def department_workspace(request, department_code):
    available = workspace_departments_for_user(request.user)
    if department_code not in available:
        return HttpResponseForbidden('无权访问该部门工作台')

    request.session['active_department'] = department_code
    return render(request, 'inventory/workspace.html', {
        'is_all_departments': False,
        'department_code': department_code,
        'department_name': DEPARTMENT_LABELS[department_code],
        'can_create_workspace_product': can_create_products(request.user) and (
            department_code == 'business' or (department_code == 'engineering' and
                getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory')),
        'department_groups': department_navigation(request.user,
                                                   department_code),
        'available_departments': [
            {'code': code, 'name': DEPARTMENT_LABELS[code],
             'url': reverse('department_workspace', args=[code]),
             'active': code == department_code}
            for code in available
        ],
    })
