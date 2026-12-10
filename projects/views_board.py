"""项目看板（Kanban）与甘特图（Gantt）

· 看板：按状态分列，卡片可拖动改变状态（拖动后 AJAX 保存）
· 甘特图：按时间轴画工期条，支持按月/按周缩放、里程碑、今天线

纯 CSS + 原生 JS 实现，不依赖任何前端库（这个项目没有构建步骤）。
"""
import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import BOARD_STATUSES, Project, ProjectKind, ProjectStatus


def _display_name(user):
    if not user:
        return '-'
    return user.get_full_name() or user.username


def _card(project, user):
    """卡片上要展示的信息，顺便算金额可见性"""
    show_amt = user.can_view_project_amount(project)
    return {
        'project': project,
        'manager_name': _display_name(project.manager),
        'show_amount': show_amt,
        'unpaid': project.unpaid_amount if show_amt else None,
    }


# ======================================================================
# 看板
# ======================================================================
@login_required
def project_board(request):
    """按状态分列的看板；卡片可拖到别的列改状态"""
    kind = request.GET.get('kind', '').strip()
    keyword = request.GET.get('q', '').strip()
    show_archived = request.GET.get('archived') == '1'

    qs = Project.objects.select_related('customer', 'manager')
    if kind:
        qs = qs.filter(kind=kind)
    if keyword:
        qs = qs.filter(Q(code__icontains=keyword) |
                       Q(name__icontains=keyword) |
                       Q(customer__name__icontains=keyword))
    if not show_archived:
        qs = qs.exclude(status=ProjectStatus.ARCHIVED)

    by_status = {s: [] for s in BOARD_STATUSES}
    archived = []
    for p in qs.order_by('-created_at'):
        if p.status == ProjectStatus.ARCHIVED:
            archived.append(_card(p, request.user))
        else:
            by_status.setdefault(p.status, []).append(_card(p, request.user))

    columns = []
    for status in BOARD_STATUSES:
        cards = by_status.get(status, [])
        columns.append({
            'status': status.value,
            'label': status.label,
            'cards': cards,
            'count': len(cards),
        })

    return render(request, 'inventory/projects/board.html', {
        'columns': columns,
        'archived': archived,
        'kind_options': [(k, label) for k, label in ProjectKind.choices],
        'selected_kind': kind,
        'keyword': keyword,
        'show_archived': show_archived,
        'can_move': request.user.can_manage_projects(),
        'total': sum(c['count'] for c in columns) + len(archived),
    })


@login_required
@require_POST
def project_status_update(request, pk):
    """卡片拖动后改状态（看板用 AJAX 调用，返回 JSON）"""
    if not request.user.can_manage_projects():
        return JsonResponse({'ok': False, 'error': '没有修改项目的权限'},
                            status=403)
    project = get_object_or_404(Project, pk=pk)
    new_status = request.POST.get('status', '')
    valid = {s.value for s in ProjectStatus}
    if new_status not in valid:
        return JsonResponse({'ok': False, 'error': '状态值不合法'}, status=400)

    old = project.get_status_display()
    project.status = new_status
    project.save(update_fields=['status'])
    return JsonResponse({
        'ok': True,
        'status': new_status,
        'label': project.get_status_display(),
        'message': f'{project.name}：{old} → {project.get_status_display()}',
    })


# ======================================================================
# 甘特图
# ======================================================================
def _month_starts(start, end):
    """把 [start, end] 切成按月的时间段，返回 [(起点, 天数, 标签)]"""
    segs = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        last_day = calendar.monthrange(cur.year, cur.month)[1]
        month_end = date(cur.year, cur.month, last_day)
        seg_start = max(cur, start)
        seg_end = min(month_end, end)
        days = (seg_end - seg_start).days + 1
        segs.append((seg_start, days, f'{cur.month}月'))
        # 下个月
        cur = (date(cur.year + 1, 1, 1) if cur.month == 12
               else date(cur.year, cur.month + 1, 1))
    return segs


def _week_starts(start, end):
    """按周切段，返回 [(起点, 天数, 标签)]"""
    segs = []
    cur = start
    while cur <= end:
        seg_end = min(cur + timedelta(days=6), end)
        segs.append((cur, (seg_end - cur).days + 1, f'{cur.month}/{cur.day}'))
        cur = seg_end + timedelta(days=1)
    return segs


@login_required
def project_gantt(request):
    """甘特图：时间轴上画每个档案的工期条"""
    kind = request.GET.get('kind', '').strip()
    scale = request.GET.get('scale', 'month')     # month / week
    if scale not in ('month', 'week'):
        scale = 'month'

    qs = Project.objects.select_related('customer', 'manager')
    if kind:
        qs = qs.filter(kind=kind)
    # 归档的默认不显示
    if request.GET.get('archived') != '1':
        qs = qs.exclude(status=ProjectStatus.ARCHIVED)

    projects = list(qs.order_by('start_date', '-created_at'))

    # ---- 计算时间范围 ----
    today = date.today()
    dated = [p for p in projects if p.start_date]
    if dated:
        starts = [p.start_date for p in projects if p.start_date]
        ends = [(p.end_date or p.start_date) for p in projects if p.start_date]
        t_start = min(starts + [today]) - timedelta(days=3)
        t_end = max(ends + [today]) + timedelta(days=7)
    else:
        # 一个都没有日期：显示当前月前后
        t_start = date(today.year, today.month, 1) - timedelta(days=7)
        t_end = t_start + timedelta(days=60)

    total_days = (t_end - t_start).days + 1
    if total_days < 1:
        total_days = 1

    # ---- 时间轴分段 ----
    segments = (_week_starts(t_start, t_end) if scale == 'week'
                else _month_starts(t_start, t_end))

    bars = []
    for p in projects:
        card = _card(p, request.user)
        if not p.start_date:
            bars.append({**card, 'no_date': True})
            continue
        start = p.start_date
        end = p.end_date or p.start_date
        if end < start:
            start, end = end, start
        # 超出范围的裁剪到边界
        vis_start = max(start, t_start)
        vis_end = min(end, t_end)
        if vis_end < t_start or vis_start > t_end:
            bars.append({**card, 'no_date': False, 'outside': True})
            continue
        left = (vis_start - t_start).days / total_days * 100
        width = max(((vis_end - vis_start).days + 1) / total_days * 100, 0.8)
        bars.append({
            **card,
            'no_date': False,
            'outside': False,
            'left': round(left, 4),
            'width': round(width, 4),
            'start': start,
            'end': end,
            'days': (end - start).days + 1,
            'late': (end < today and p.status != ProjectStatus.DONE),
        })

    # 今天线位置
    today_left = ((today - t_start).days / total_days * 100)
    today_visible = 0 <= today_left <= 100

    return render(request, 'inventory/projects/gantt.html', {
        'bars': bars,
        'segments': segments,
        'scale': scale,
        't_start': t_start,
        't_end': t_end,
        'total_days': total_days,
        'today': today,
        'today_left': round(today_left, 4),
        'today_visible': today_visible,
        'kind_options': [(k, label) for k, label in ProjectKind.choices],
        'selected_kind': kind,
        'show_archived': request.GET.get('archived') == '1',
        'count': len(bars),
    })
