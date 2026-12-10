"""用户与角色模型"""
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.db import models, transaction
from django.db.models.functions import Lower
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .suggestion_storage import SuggestionPrivateStorage
from .message_storage import MessagePrivateStorage, internal_attachment_path


class Role(models.TextChoices):
    """系统角色 —— 决定能做什么（录入、编辑、删除）"""
    ADMIN = 'admin', '管理员'
    PURCHASER = 'purchaser', '采购'
    SALES = 'sales', '销售'
    ENGINEER = 'engineer', '工程师'
    PROJECT_MANAGER = 'pm', '项目经理'
    FINANCE = 'finance', '财务'
    VIEWER = 'viewer', '只读访客'


class Position(models.TextChoices):
    """
    职务 —— 决定能看到多少钱（和「角色」「部门」分开）。

    职务是人的层级，部门是人的归属。金额可见性先看职务、再看部门：
    研发部的人一律看不到金额，但研发部的总经理因为职务够高，可以看。
    """
    CHAIRMAN = 'chairman', '董事长'
    GM = 'gm', '总经理'
    VGM = 'vgm', '副总经理'
    DIRECTOR = 'director', '总监'
    MANAGER = 'manager', '经理'
    SUPERVISOR = 'supervisor', '主管'
    STAFF = 'staff', '员工'


#: 高管职务 —— 这些职务的人看得到全部金额，不受部门限制
HIGH_POSITIONS = (
    Position.CHAIRMAN, Position.GM, Position.VGM, Position.DIRECTOR,
)


class RegistrationStatus(models.TextChoices):
    PENDING = 'pending', '待审核'
    APPROVED = 'approved', '已通过'
    REJECTED = 'rejected', '已拒绝'


class PermissionGrant(models.TextChoices):
    PURCHASE = 'grant_purchase', '采购、入库与采购金额'
    SALES = 'grant_sales', '销售、产品与销售金额'
    PRODUCTION = 'grant_production', '生产排产与领料'
    ENGINEERING = 'grant_engineering', '工程、产品与领料'
    FINANCE = 'grant_finance', '财务与经营报表'
    ADMIN = 'grant_admin', '顶级管理员（全站权限）'


class User(AbstractUser):
    """自定义用户，带角色、职务、部门"""
    role = models.CharField(
        '角色', max_length=20, choices=Role.choices, default=Role.ENGINEER
    )
    position = models.CharField(
        '职务', max_length=20, choices=Position.choices, default=Position.STAFF,
        help_text='决定能看到多少钱。董事长/总经理/副总/总监不受部门限制；'
                  '研发部的人即使不设职务也看不到任何金额'
    )
    department = models.CharField('部门', max_length=64, blank=True, default='')
    login_name = models.CharField('用户名', max_length=150, blank=True, default='',
                                  validators=[UnicodeUsernameValidator()])
    registration_status = models.CharField('注册审核状态', max_length=12, choices=RegistrationStatus.choices,
                                           blank=True, default='', editable=False)
    grant_purchase = models.BooleanField(default=False, editable=False)
    grant_sales = models.BooleanField(default=False, editable=False)
    grant_production = models.BooleanField(default=False, editable=False)
    grant_engineering = models.BooleanField(default=False, editable=False)
    grant_finance = models.BooleanField(default=False, editable=False)
    grant_admin = models.BooleanField(default=False, editable=False)
    phone = models.CharField('联系电话', max_length=32, blank=True, default='')
    national_id_hash = models.CharField(
        '身份证校验值', max_length=64, blank=True, default='', editable=False)

    class Meta:
        verbose_name = '用户'
        verbose_name_plural = '用户'
        ordering = ['username']
        constraints = [
            models.UniqueConstraint(Lower('login_name'), condition=~models.Q(login_name=''),
                                    name='jbr_user_unique_login_name'),
            models.CheckConstraint(check=models.Q(is_active=False) | ~models.Q(
                registration_status__in=[RegistrationStatus.PENDING, RegistrationStatus.REJECTED]),
                name='jbr_user_review_requires_inactive'),
        ]

    def __str__(self):
        return f'{self.get_full_name() or self.username}({self.get_role_display()})'

    # ---------- 角色便捷判断 ----------
    def has_grant(self, grant):
        return (getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory'
                and self.is_active and bool(getattr(self, grant)))

    @property
    def permission_grants(self):
        return [code for code in PermissionGrant.values if getattr(self, code)]

    @property
    def permission_grant_labels(self):
        return [PermissionGrant(code).label for code in self.permission_grants]

    @classmethod
    def active_administrators(cls):
        authority = models.Q(is_superuser=True) | models.Q(role=Role.ADMIN)
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            authority |= models.Q(grant_admin=True)
        return cls.objects.filter(authority, is_active=True)

    @property
    def is_admin_role(self):
        return self.is_superuser or self.role == Role.ADMIN or self.has_grant(PermissionGrant.ADMIN)

    @property
    def can_access_backoffice(self):
        return self.is_active and self.is_admin_role and (self.is_staff or self.has_grant(PermissionGrant.ADMIN))

    def has_perm(self, perm, obj=None):
        return self.has_grant(PermissionGrant.ADMIN) or super().has_perm(perm, obj)

    def has_module_perms(self, app_label):
        return self.has_grant(PermissionGrant.ADMIN) or super().has_module_perms(app_label)

    @property
    def is_purchaser(self):
        return self.is_admin_role or self.role == Role.PURCHASER or self.has_grant(PermissionGrant.PURCHASE)

    @property
    def is_sales(self):
        return self.is_admin_role or self.role == Role.SALES or self.has_grant(PermissionGrant.SALES)

    @property
    def is_engineer(self):
        return self.is_admin_role or self.role == Role.ENGINEER or self.has_grant(PermissionGrant.ENGINEERING)

    @property
    def is_project_manager(self):
        return self.is_admin_role or self.role == Role.PROJECT_MANAGER or self.has_grant(PermissionGrant.ENGINEERING)

    @property
    def is_finance_role(self):
        return self.is_admin_role or self.role == Role.FINANCE or self.has_grant(PermissionGrant.FINANCE)

    # ---------- 职务 / 部门判断 ----------
    @property
    def is_high_position(self):
        """是不是高管（董事长/总经理/副总/总监）—— 不受部门限制"""
        return self.is_admin_role or self.position in HIGH_POSITIONS

    @property
    def in_rd_department(self):
        """
        是否属于研发部门 —— 研发一律看不到金额。

        部门字段是自由文本，按关键词判断，兼容「研发部」「研发中心」
        「R&D」「技术研发」等写法。

        注意：**「工程部」「生产部」不算研发**，那里的工程师是现场
        实施/产线人员，本来就需要看物料和成本；只有明确写了「研发」
        或「R&D」的才算。
        """
        dept = (self.department or '').lower()
        if not dept:
            return False
        return '研发' in dept or 'r&d' in dept or 'r＆d' in dept

    # 权限判定：谁能做什么
    def can_manage_items(self):
        """维护物料档案：管理员、采购"""
        return self.is_purchaser

    def can_inbound(self):
        """入库登记：管理员、采购"""
        return self.is_purchaser

    def can_outbound(self):
        """出库登记：管理员、工程师、项目经理"""
        return self.is_engineer or self.is_project_manager or self.has_grant(PermissionGrant.PRODUCTION)

    def can_run_production(self):
        return (self.is_admin_role or self.role in (Role.ENGINEER, Role.PROJECT_MANAGER)
                or self.has_grant(PermissionGrant.PRODUCTION))

    def can_manage_projects(self):
        """维护项目：管理员、项目经理"""
        return self.is_project_manager

    def can_manage_users(self):
        """用户管理：仅管理员"""
        return self.is_admin_role

    def can_view_all(self):
        """是否可查看全部数据"""
        return self.is_purchaser or self.is_project_manager

    def can_delete(self):
        """
        删除数据：**只有管理员**。

        其他人可以编辑（改错、改价格、改数量），但删除是不可逆的，
        统一收口给管理员，避免误删掉台账和单据。
        """
        return self.is_admin_role

    # ------------------------------------------------------------------
    # 金额可见性 —— 这是最敏感的一块，分采购和销售两个方向判断
    # ------------------------------------------------------------------
    def can_view_price(self):
        """金额总开关：高管可见，纯研发不可见，授权业务角色可见。"""
        if self.is_high_position:
            return True
        if self.in_rd_department:
            return False
        return self.is_admin_role or self.role in (
            Role.PURCHASER, Role.SALES, Role.PROJECT_MANAGER)

    def can_view_purchase_price(self):
        if self.has_grant(PermissionGrant.PURCHASE):
            return True
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and not self.is_admin_role:
            from .departments import is_engineering_account, normalize_department
            if is_engineering_account(self) or normalize_department(self.department) == 'production':
                return False
        if not self.can_view_price():
            return False
        return self.is_high_position or self.role == Role.PURCHASER

    def can_view_material_cost(self):
        """Read-only material, stock and procurement cost visibility."""
        from .departments import is_engineering_account
        return (self.can_view_purchase_price() or
                (getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and self.is_finance_role
                 and (not is_engineering_account(self) or self.has_grant(PermissionGrant.FINANCE))))

    def can_view_sales_amount(self):
        if self.has_grant(PermissionGrant.SALES):
            return True
        from .departments import is_engineering_account
        if self.is_factory_purchase_only or is_engineering_account(self):
            return False
        if not self.can_view_price():
            return False
        return self.is_high_position or self.role in (
            Role.SALES, Role.PROJECT_MANAGER)

    def can_view_project_amount(self, project):
        if self.has_grant(PermissionGrant.SALES):
            return True
        from .departments import is_engineering_account
        if self.is_factory_purchase_only or is_engineering_account(self):
            return False
        if not self.can_view_price():
            return False
        if self.is_high_position or self.role == Role.SALES:
            return True
        if self.role == Role.PROJECT_MANAGER:
            return project is not None and project.manager_id == self.pk
        return False

    @property
    def is_factory_purchase_only(self):
        if (getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory'
                or self.is_admin_role or self.has_grant(PermissionGrant.SALES)):
            return False
        if self.role == Role.PURCHASER:
            return True
        # A purchase grant must not revoke pre-existing sales access or grant it by itself.
        return (self.has_grant(PermissionGrant.PURCHASE) and not self.is_finance_role
                and self.role not in (Role.SALES, Role.PROJECT_MANAGER) and not self.is_high_position)


class SystemResetAudit(models.Model):
    """业务数据清理留痕，不关联用户，避免用户资料清理影响审计记录。"""
    created_at = models.DateTimeField('清理时间', auto_now_add=True)
    actor_username = models.CharField('操作账号', max_length=150)
    actor_name = models.CharField('操作人', max_length=150)
    actor_phone = models.CharField('联系电话', max_length=32)
    national_id_last4 = models.CharField(
        '身份证后四位', max_length=4, blank=True, default='')
    source_ip = models.GenericIPAddressField('来源地址', null=True, blank=True)
    deleted_counts = models.JSONField('清理数量', default=dict)
    operation = models.CharField('操作类型', max_length=24, default='full_reset')
    target_model = models.CharField('目标数据表', max_length=100, blank=True, default='')
    target_field = models.CharField('目标字段', max_length=100, blank=True, default='')
    affected_rows = models.PositiveIntegerField('影响行数', default=0)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = '系统清理记录'
        verbose_name_plural = '系统清理记录'


class ImprovementSuggestion(models.Model):
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                               related_name='improvement_suggestions')
    author_name = models.CharField('提交账号', max_length=150)
    content = models.TextField('问题留言', max_length=50000)
    created_at = models.DateTimeField('提交时间', auto_now_add=True)
    handled_at = models.DateTimeField('处理时间', null=True, blank=True)
    handler_name = models.CharField('处理账号', max_length=150, blank=True)
    resolution = models.TextField('处理说明', max_length=1000, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = '改善建议'
        verbose_name_plural = '改善建议'

    def __str__(self):
        return f'改善建议 #{self.pk}'


class ImprovementSuggestionReply(models.Model):
    suggestion = models.ForeignKey(ImprovementSuggestion, on_delete=models.CASCADE, related_name='replies')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                               related_name='improvement_suggestion_replies')
    author_name = models.CharField('回复人', max_length=150)
    content = models.TextField('回复内容', max_length=50000)
    created_at = models.DateTimeField('回复时间', auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']
        verbose_name = '改善建议回复'
        verbose_name_plural = '改善建议回复'

    def __str__(self):
        return f'改善建议 #{self.suggestion_id} 回复'


def suggestion_attachment_path(instance, filename):
    return f'{instance.suggestion_id}/{uuid4().hex}'


class SuggestionAttachment(models.Model):
    suggestion = models.ForeignKey(ImprovementSuggestion, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField('附件', upload_to=suggestion_attachment_path, storage=SuggestionPrivateStorage())
    original_name = models.CharField('原文件名', max_length=255)
    size = models.PositiveIntegerField('文件大小')

    class Meta:
        ordering = ['pk']
        verbose_name = '改善建议附件'
        verbose_name_plural = '改善建议附件'

    def __str__(self):
        return self.original_name


@receiver(post_delete, sender=SuggestionAttachment)
def delete_suggestion_file(sender, instance, using, **kwargs):
    if instance.file:
        storage, name = instance.file.storage, instance.file.name
        transaction.on_commit(lambda: storage.delete(name), using=using, robust=True)


class InternalMessageKind(models.TextChoices):
    NOTICE = 'notice', '通知'
    REQUEST = 'request', '签核请求'
    RESULT = 'result', '签核结果'
    WORKFLOW = 'workflow', '单据待办'


class InternalDecision(models.TextChoices):
    PENDING = 'pending', '待签核'
    APPROVED = 'approved', '已批准'
    RETURNED = 'returned', '已退回'
    CANCELLED = 'cancelled', '已撤回'


class InternalMessage(models.Model):
    title = models.CharField('主题', max_length=160)
    body = models.TextField('正文', max_length=5000, blank=True)
    kind = models.CharField(max_length=12, choices=InternalMessageKind.choices, default=InternalMessageKind.NOTICE)
    important = models.BooleanField('重要提醒', default=False)
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='sent_messages')
    sender_name = models.CharField(max_length=150)
    signer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    signer_name = models.CharField(max_length=150, blank=True)
    decision = models.CharField(max_length=12, choices=InternalDecision.choices, blank=True)
    opinion = models.TextField(max_length=2000, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    source_kind = models.CharField(max_length=24, blank=True)
    source_id = models.PositiveBigIntegerField(null=True, blank=True)
    reference = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='responses')
    event_key = models.CharField(max_length=128, unique=True)

    class Meta:
        verbose_name = '内部消息'
        ordering = ['-pk']
        indexes = [models.Index(fields=['sender', '-id'], name='jbr_msg_sent_idx')]

    def __str__(self):
        return self.title


class InternalDelivery(models.Model):
    message = models.ForeignKey(InternalMessage, on_delete=models.CASCADE, related_name='deliveries')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True,
                                  related_name='internal_inbox')
    department = models.CharField(max_length=24, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    handled = models.BooleanField(default=False)
    handled_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    handled_name = models.CharField(max_length=150, blank=True)

    class Meta:
        verbose_name = '内部消息投递'
        ordering = ['-message_id']
        constraints = [
            models.CheckConstraint(check=(models.Q(recipient__isnull=False, department='') |
                                          (models.Q(recipient__isnull=True) & ~models.Q(department=''))),
                                   name='jbr_delivery_one_target'),
            models.UniqueConstraint(fields=['message', 'recipient'], name='jbr_delivery_unique_user'),
            models.UniqueConstraint(fields=['message', 'department'], condition=~models.Q(department=''),
                                    name='jbr_delivery_unique_dept'),
        ]
        indexes = [models.Index(fields=['recipient', 'read_at', '-message'], name='jbr_inbox_unread_idx'),
                   models.Index(fields=['department', 'handled', '-message'], name='jbr_dept_pending_idx')]


class InternalDepartmentRead(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    delivery = models.ForeignKey(InternalDelivery, on_delete=models.CASCADE)
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'delivery'], name='jbr_dept_read_once_per_user')]


class InternalAlertPopup(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    message = models.ForeignKey(InternalMessage, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'message'], name='jbr_alert_once_per_user')]


class InternalAttachment(models.Model):
    message = models.ForeignKey(InternalMessage, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField('附件', upload_to=internal_attachment_path, storage=MessagePrivateStorage())
    original_name = models.CharField(max_length=255)
    size = models.PositiveBigIntegerField()

    class Meta:
        ordering = ['pk']


@receiver(post_delete, sender=InternalAttachment)
def delete_internal_attachment_file(sender, instance, using, **kwargs):
    if instance.file:
        storage, name = instance.file.storage, instance.file.name
        transaction.on_commit(lambda: storage.delete(name), using=using, robust=True)
