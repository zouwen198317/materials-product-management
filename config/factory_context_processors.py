"""Context shared by the Factory department workspaces and navigation."""
from django.urls import reverse
from inventory.exchange_rates import CURRENCIES

from accounts.departments import (
    DEPARTMENT_LABELS,
    department_navigation,
    departments_for_user,
    normalize_department,
    workspace_departments_for_user,
)
from accounts.internal_messages import department_unread_counts, personal_message_counts


def department_navigation_context(request):
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}

    codes = workspace_departments_for_user(user)
    message_codes = departments_for_user(user)
    selected = request.session.get('active_department')
    if selected not in codes:
        selected = normalize_department(getattr(user, 'department', ''))
    if selected not in codes:
        selected = 'general_office' if user.is_admin_role else (codes[0] if codes else None)

    url_name = getattr(getattr(request, 'resolver_match', None), 'url_name', '')
    # Fixed business routes own their department; shared stock pages retain the
    # department from which they were opened. Menu context never grants writes.
    owning = None
    path = request.path
    if url_name in ('delivery_detail_report', 'supplier_delivery_fields'):
        owning = selected if selected in ('procurement', 'warehouse', 'finance') and selected in codes else next(
            (code for code in ('procurement', 'warehouse', 'finance') if code in codes), None)
        url_name = 'delivery_detail_report'
    elif url_name in ('delivery_reconcile_report', 'delivery_reconcile_detail', 'delivery_monthly_report', 'purchase_monthly_detail'):
        owning = selected if selected in ('procurement', 'finance') and selected in codes else next(
            (code for code in ('procurement', 'finance') if code in codes), None)
        url_name = {'purchase_monthly_detail': 'delivery_monthly_report',
                    'delivery_reconcile_detail': 'delivery_reconcile_report'}.get(url_name, url_name)
    elif path.startswith(('/procurement/','/payable/')): owning='procurement'
    elif path.startswith('/shipping/'):
        owning = selected if selected in ('business', 'shipping', 'warehouse', 'finance') else 'shipping'
    elif url_name == 'finished_sample_detail': url_name = 'finished_sample_list'
    elif path.startswith('/issue/'):
        if selected not in ('production', 'procurement', 'engineering'):
            owning = next((code for code in codes if code in ('production', 'procurement', 'engineering')), None)
        url_name = 'issue_list'
    elif path.startswith('/sales/'): owning='business'
    elif path.startswith('/engineering/labels/'):
        owning = 'engineering'
        url_name = 'engineering_label_list'
    elif url_name in ('product_test_list', 'engineering_test_requests'): owning='engineering'
    elif url_name in ('product_create', 'product_edit', 'product_category_list'):
        if selected == 'engineering' or (url_name == 'product_category_list' and selected == 'finance'):
            owning = selected
        else:
            owning = 'business'
    elif url_name == 'stock_report':
        scope = request.GET.get('kind', '').strip()
        url_name = 'stock_report:' + (scope or 'purchased')
    elif path.startswith('/production/products/') and selected in codes: pass
    elif path.startswith(('/production/schedules/', '/production/finished-stock/')) and selected in codes and selected != 'general_office': pass
    elif path.startswith('/production/'): owning='production'
    elif path.startswith('/projects/'): owning='engineering'
    elif path.startswith('/finance/'): owning='finance'
    elif path.startswith('/tables/'):
        from inventory.table_registry import CATALOG
        key=getattr(getattr(request,'resolver_match',None),'kwargs',{}).get('key')
        table=CATALOG.get(key)
        if table: owning=table.department
        if key == 'issues' and selected in ('production', 'procurement', 'engineering'):
            owning = selected
            url_name = 'issue_list'
        if selected == 'engineering' and key in ('products', 'product-categories'):
            owning = 'engineering'
        if selected == 'finance' and key in ('items', 'categories', 'product-categories', 'stock', 'ledger',
                'projects', 'products', 'inbound', 'issues', 'assemblies', 'deliveries'):
            owning = 'finance'
            url_name = f'table:{key}' if key == 'ledger' else url_name
    if selected == 'finance' and url_name in ('project_list', 'project_detail',
            'purchase_list', 'purchase_detail', 'inbound_list', 'inbound_detail',
            'assembly_list', 'assembly_detail', 'delivery_list', 'delivery_detail', 'receipt_create'):
        owning = 'finance'
    if owning:
        selected=owning
        request.session['active_department']=selected
    if url_name in ('all_modules','workspace_home'):

        all_groups = []
        sample_url = reverse('finished_sample_list')
        sample_shown = False
        for code in codes:
            for group in department_navigation(user, code, url_name):
                links = [link for link in group['links'] if not (sample_shown and link['url'] == sample_url)]
                if not links:
                    continue
                sample_shown |= any(link['url'] == sample_url for link in links)
                all_groups.append({
                    **group,
                    'links': links,
                    'title': f"{DEPARTMENT_LABELS[code]} / {group['title']}",
                })
        department_groups = all_groups
    else:
        department_groups = department_navigation(user, selected, url_name, allow_shared=True) if selected else []

    department_counts = department_unread_counts(user)
    boards = [{'code': code, 'label': DEPARTMENT_LABELS[code], 'unread': department_counts.get(code, 0),
               'url': reverse('department_messages', args=[code])} for code in message_codes]
    return {
        'internal_counts': personal_message_counts(user),
        'internal_boards': boards,
        'internal_active_board': next((board for board in boards if board['code'] == selected), boards[0] if boards else None),
        'available_departments': [
            {
                'code': code,
                'name': DEPARTMENT_LABELS[code],
                'url': reverse('department_workspace', args=[code]),
                'active': code == selected,
            }
            for code in codes
        ],
        'active_department_name': DEPARTMENT_LABELS.get(selected, ''),
        'department_groups': department_groups,
        'exchange_currencies': CURRENCIES,
    }
