"""全站公共模板变量

网站名称、简称集中在这里，改一处全站生效（页面标题、左上角 Logo、页脚、
送货单打印抬头）。如需按环境区分，可在 settings.py 里覆盖 SITE_NAME 等值。
"""
from django.conf import settings


def site_info(request):
    site_name = getattr(settings, 'SITE_NAME', '物料和产品管理系统')
    return {
        # 注意：不要用 site_name 这个名字 —— Django 的 LoginView 会用它
        # 覆盖成主机名，导致登录页标题错乱。
        'brand_name': site_name,
        # 左上角 Logo 拆成两段显示（后半段高亮）
        'brand_head': getattr(settings, 'SITE_NAME_HEAD', site_name[:2]),
        'brand_tail': getattr(settings, 'SITE_NAME_TAIL', site_name[2:]),
        # 系统说明，用于标题后缀
        'brand_subtitle': getattr(settings, 'SITE_SUBTITLE', '物料出入库管理系统'),
        # 送货单等打印件抬头的公司名
        'company_name': getattr(settings, 'COMPANY_NAME', site_name),
    }
