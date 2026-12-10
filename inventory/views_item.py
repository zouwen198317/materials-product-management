"""物料档案的删除 / 停用

物料被入库单、出库单、配方、台账引用时，外键是 PROTECT，直接删会报错。
但用户经常建错了物料想「删掉」。这里区别对待：

  · 完全没被任何单据用过 → 真删（连台账都没有，删了不影响任何账）
  · 已经被引用 → 不删，改为「停用」（从下拉、列表默认视图里消失，
    历史单据仍然完整可查）

删除权限只给管理员（User.can_delete()），编辑权限保持原有角色不变。
"""
from django.contrib import messages
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from .models import Item


def _item_usage(item):
    """统计这个物料被哪些单据引用过，返回一句人话说明（没有引用返回 ''）"""
    parts = []
    n = item.inbound_lines.count()
    if n:
        parts.append(f'{n} 条入库明细')
    n = item.outbound_lines.count()
    if n:
        parts.append(f'{n} 条出库/领料明细')
    n = item.bom_lines.count()
    if n:
        parts.append(f'{n} 条成品配方')
    n = item.used_in_boms.count()
    if n:
        parts.append(f'被 {n} 个配方使用')
    n = item.ledger.count()
    if n:
        parts.append(f'{n} 条库存流水')
    n = item.assembly_orders.count()
    if n:
        parts.append(f'{n} 张组装单')
    if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and item.completion_plans.exists():
        parts.append('已建立产品完成计划')
    return '、'.join(parts)


@login_required
@require_POST
def item_delete(request, pk):
    """删除物料 —— 只有管理员；被单据引用过则改为停用"""
    if not request.user.can_delete():
        messages.error(request, '只有管理员可以删除物料；'
                                '你需要停用的话请让管理员操作')
        return redirect(request.POST.get('next') or '/dashboard/')

    item = get_object_or_404(Item, pk=pk)
    next_url = request.POST.get('next') or '/dashboard/'
    label = f'「{item.code} {item.name}」'
    usage = _item_usage(item)

    if usage:
        # 有历史单据：不能删，改停用
        if item.is_active:
            with transaction.atomic():
                item.is_active = False
                item.save(update_fields=['is_active'])
            messages.warning(
                request,
                f'物料{label}已有 {usage}，为了单据和对账完整不能删除，'
                f'已改为「停用」：下拉框和列表里不再出现，历史单据照常可查。'
                f'需要恢复请到「编辑物料」勾选「启用」。')
        else:
            messages.info(request, f'物料{label}已经是停用状态')
        return redirect(next_url)

    # 完全没被引用：真删
    with transaction.atomic():
        item.delete()
    messages.success(request, f'物料{label}已删除')
    return redirect(next_url)
