"""项目管理"""
from decimal import Decimal
from datetime import date

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class ProjectStatus(models.TextChoices):
    """
    档案状态 —— 看板按这个分列。

    顺序就是看板从左到右的顺序：等待做 → 进行中 → 异常 → 暂停 → 已完成 → 已归档
    """
    TODO = 'todo', '等待做'
    ACTIVE = 'active', '进行中'
    ABNORMAL = 'abnormal', '异常'
    PAUSED = 'paused', '暂停'
    DONE = 'done', '已完成'
    ARCHIVED = 'archived', '已归档'


#: 看板列的显示顺序（不含已归档 —— 归档的默认不在看板上）
BOARD_STATUSES = (
    ProjectStatus.TODO,
    ProjectStatus.ACTIVE,
    ProjectStatus.ABNORMAL,
    ProjectStatus.PAUSED,
    ProjectStatus.DONE,
)


class ProjectKind(models.TextChoices):
    """
    档案类型 —— 项目档案不只装「工程类项目」，也可以是软件、设备、产品。

    不同类型的成本归集方式一样（领料 + 组装），只是分类统计时分开看。
    """
    PROJECT = 'project', '项目'
    SOFTWARE = 'software', '软件开发'
    EQUIPMENT = 'equipment', '设备开发'
    PRODUCT = 'product', '产品'
    RESEARCH = 'research', '预研 / 研发'
    OTHER = 'other', '其他'


class Project(models.Model):
    """项目档案 —— 项目 / 软件开发 / 设备开发 / 产品 等"""
    kind = models.CharField(
        '档案类型', max_length=20, choices=ProjectKind.choices,
        default=ProjectKind.PROJECT,
        help_text='这个档案属于哪一类：项目、软件开发、设备开发、产品…'
    )
    code = models.CharField('项目编号', max_length=64, unique=True)
    name = models.CharField('项目名称', max_length=200)
    description = models.TextField('项目说明', blank=True, default='')
    customer = models.ForeignKey(
        'inventory.Customer', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='projects', verbose_name='客户',
        help_text='这个项目是给哪个客户做的，选填'
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='managed_projects',
        verbose_name='项目经理'
    )
    members = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True,
        related_name='joined_projects', verbose_name='项目成员'
    )
    status = models.CharField(
        '状态', max_length=20, choices=ProjectStatus.choices,
        default=ProjectStatus.ACTIVE
    )
    start_date = models.DateField('开始日期', null=True, blank=True)
    end_date = models.DateField('结束日期', null=True, blank=True)
    progress = models.IntegerField(
        '完成进度', default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text='0–100 的百分比，看板和甘特图上显示'
    )
    is_milestone = models.BooleanField(
        '里程碑', default=False,
        help_text='勾选后在甘特图上显示为菱形里程碑，不是一条工期'
    )

    # ---------- 合同与回款（金额敏感，仅授权人员可见） ----------
    contract_amount = models.DecimalField(
        '合同金额', max_digits=14, decimal_places=2,
        null=True, blank=True, default=None,
        help_text='和客户签的合同总价，选填；填了才能算收款进度'
    )
    invoiced_amount = models.DecimalField(
        '已开票金额', max_digits=14, decimal_places=2,
        default=Decimal('0.00'),
        help_text='已经给客户开了多少金额的发票'
    )
    paid_amount = models.DecimalField(
        '已收金额', max_digits=14, decimal_places=2,
        default=Decimal('0.00'),
        help_text='客户已经付了多少（可由收款记录自动汇总）'
    )
    note = models.TextField('备注', blank=True, default='')

    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '项目'
        verbose_name_plural = '项目'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.code} {self.name}'

    # ---------- 金额派生 ----------
    @property
    def unpaid_amount(self):
        """还欠多少（合同价 − 已收）"""
        if self.contract_amount is None:
            return None
        return max(
            self.contract_amount - (self.paid_amount or 0), Decimal('0.00')
        ).quantize(Decimal('0.01'))

    @property
    def overpaid_amount(self):
        """Collected amount above the current contract value, if any."""
        if self.contract_amount is None:
            return Decimal('0.00')
        return max(
            (self.paid_amount or 0) - self.contract_amount, Decimal('0.00')
        ).quantize(Decimal('0.01'))

    @property
    def uninvoiced_amount(self):
        """还没开票的金额（合同价 − 已开票）"""
        if self.contract_amount is None:
            return None
        return max(
            self.contract_amount - (self.invoiced_amount or 0), Decimal('0.00')
        ).quantize(Decimal('0.01'))

    @property
    def overinvoiced_amount(self):
        """Invoiced amount above the current contract value, if any."""
        if self.contract_amount is None:
            return Decimal('0.00')
        return max(
            (self.invoiced_amount or 0) - self.contract_amount, Decimal('0.00')
        ).quantize(Decimal('0.01'))

    @property
    def payment_progress(self):
        """收款进度百分比（0-100），没填合同价返回 None"""
        if not self.contract_amount or self.contract_amount <= 0:
            return None
        pct = (self.paid_amount or 0) / self.contract_amount * 100
        return min(round(float(pct), 1), 100.0)

    @property
    def invoice_progress(self):
        """开票进度百分比"""
        if not self.contract_amount or self.contract_amount <= 0:
            return None
        pct = (self.invoiced_amount or 0) / self.contract_amount * 100
        return min(round(float(pct), 1), 100.0)


class ProjectReceipt(models.Model):
    """逐笔项目回款记录；Project.paid_amount 是这些记录的汇总缓存。"""
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE,
        related_name='receipts', verbose_name='项目')
    receipt_date = models.DateField('收款日期', default=date.today)
    amount = models.DecimalField(
        '收款金额', max_digits=14, decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))])
    method = models.CharField('收款方式', max_length=32, blank=True, default='')
    note = models.CharField('备注', max_length=200, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, verbose_name='登记人')
    created_at = models.DateTimeField('登记时间', auto_now_add=True)

    class Meta:
        ordering = ['-receipt_date', '-id']
        verbose_name = '项目收款记录'
        verbose_name_plural = '项目收款记录'

    def __str__(self):
        return f'{self.project.code} 收款 {self.amount}'


class ProjectInvoice(models.Model):
    """
    项目开票记录 —— 一个项目可以分多次开票。

    Project.invoiced_amount 由这里汇总回写。
    """
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE,
        related_name='invoices', verbose_name='项目'
    )
    invoice_no = models.CharField(
        '发票号', max_length=64, blank=True, default='',
        help_text='发票号码，选填'
    )
    invoice_date = models.DateField('开票日期')
    amount = models.DecimalField(
        '开票金额', max_digits=14, decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))]
    )
    invoice_type = models.CharField(
        '发票类型', max_length=32, blank=True, default='',
        help_text='增值税专用发票 / 普通发票 ...'
    )
    note = models.CharField('备注', max_length=200, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, verbose_name='登记人'
    )
    created_at = models.DateTimeField('登记时间', auto_now_add=True)

    class Meta:
        verbose_name = '项目开票'
        verbose_name_plural = '项目开票'
        ordering = ['-invoice_date', '-id']

    def __str__(self):
        return f'{self.project.code} 开票 {self.amount}'


class ProjectDevice(models.Model):
    """项目下的设备 —— 物料出库时指定用在哪台设备上"""
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE,
        related_name='devices', verbose_name='所属项目'
    )
    code = models.CharField('设备编号', max_length=64)
    name = models.CharField('设备名称', max_length=200)
    model = models.CharField('设备型号', max_length=128, blank=True, default='')
    location = models.CharField('安装位置', max_length=200, blank=True, default='')
    note = models.TextField('备注', blank=True, default='')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    class Meta:
        verbose_name = '项目设备'
        verbose_name_plural = '项目设备'
        ordering = ['project', 'code']
        # 同一项目下设备编号唯一
        unique_together = [('project', 'code')]

    def __str__(self):
        return f'{self.project.code}/{self.code} {self.name}'


# ======================================================================
# 项目文档 —— 从客户需求到研发、测试、检验、出货、签收的全流程资料
# ======================================================================
class DocStage(models.TextChoices):
    """文档阶段 —— 按业务推进顺序排列"""
    REQUIREMENT = 'requirement', '① 客户需求'
    KICKOFF = 'kickoff', '② 研发立项'
    DESIGN = 'design', '③ 研发过程'
    TEST = 'test', '④ 测试验证'
    INSPECTION = 'inspection', '⑤ 检验'
    SHIPMENT = 'shipment', '⑥ 出货发货'
    ACCEPTANCE = 'acceptance', '⑦ 客户签收'
    OTHER = 'other', '其他'


class DocType(models.TextChoices):
    """
    文档类型 —— 每类都归属一个阶段（见 DOC_TYPE_STAGE）。

    这些是制造业/设备集成行业通常要归档的资料，新建档案时页面会
    按阶段列出「已上传 / 还缺」，提示补哪些。
    """
    # ① 客户需求
    CUSTOMER_REQ = 'customer_req', '客户需求说明'
    TECH_AGREEMENT = 'tech_agreement', '技术协议'
    SALES_CONTRACT = 'sales_contract', '销售合同 / 订单'
    # ② 研发立项
    KICKOFF_APPLY = 'kickoff_apply', '研发立项申请'
    RD_PLAN = 'rd_plan', '研发计划'
    REQ_SPEC = 'req_spec', '需求规格说明书'
    # ③ 研发过程
    DESIGN_DOC = 'design_doc', '设计文档 / 图纸'
    SOFTWARE_DESIGN = 'software_design', '软件架构 / 详细设计'
    BOM_LIST = 'bom_list', 'BOM 清单'
    REVIEW_RECORD = 'review_record', '评审记录'
    # ④ 测试验证
    TEST_PLAN = 'test_plan', '测试计划'
    TEST_CASE = 'test_case', '测试用例'
    TEST_REPORT = 'test_report', '测试报告'
    # ⑤ 检验
    INSPECTION_REPORT = 'inspection_report', '检验报告 / 质检单'
    CERTIFICATE = 'certificate', '合格证'
    # ⑥ 出货
    DELIVERY_NOTE = 'delivery_note', '发货单'
    PACKING_LIST = 'packing_list', '装箱单'
    # ⑦ 客户签收
    SIGNED_RECEIPT = 'signed_receipt', '客户签收单'
    ACCEPTANCE_REPORT = 'acceptance_report', '验收报告'
    # 其他
    OTHER = 'other', '其他文档'


#: 文档类型 → 所属阶段
DOC_TYPE_STAGE = {
    DocType.CUSTOMER_REQ: DocStage.REQUIREMENT,
    DocType.TECH_AGREEMENT: DocStage.REQUIREMENT,
    DocType.SALES_CONTRACT: DocStage.REQUIREMENT,
    DocType.KICKOFF_APPLY: DocStage.KICKOFF,
    DocType.RD_PLAN: DocStage.KICKOFF,
    DocType.REQ_SPEC: DocStage.KICKOFF,
    DocType.DESIGN_DOC: DocStage.DESIGN,
    DocType.SOFTWARE_DESIGN: DocStage.DESIGN,
    DocType.BOM_LIST: DocStage.DESIGN,
    DocType.REVIEW_RECORD: DocStage.DESIGN,
    DocType.TEST_PLAN: DocStage.TEST,
    DocType.TEST_CASE: DocStage.TEST,
    DocType.TEST_REPORT: DocStage.TEST,
    DocType.INSPECTION_REPORT: DocStage.INSPECTION,
    DocType.CERTIFICATE: DocStage.INSPECTION,
    DocType.DELIVERY_NOTE: DocStage.SHIPMENT,
    DocType.PACKING_LIST: DocStage.SHIPMENT,
    DocType.SIGNED_RECEIPT: DocStage.ACCEPTANCE,
    DocType.ACCEPTANCE_REPORT: DocStage.ACCEPTANCE,
    DocType.OTHER: DocStage.OTHER,
}


def project_doc_path(instance, filename):
    """上传路径：media/projects/<项目编号>/<文件名>"""
    import os
    code = (instance.project.code or f'p{instance.project_id}').replace('/', '_')
    base = os.path.basename(filename)
    return f'projects/{code}/{base}'


class ProjectDocument(models.Model):
    """
    项目文档 —— 一份档案从需求到签收的全部资料。

    文件本身存在 media/projects/<项目编号>/ 下，数据库只记元信息。
    """
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE,
        related_name='documents', verbose_name='所属档案'
    )
    doc_type = models.CharField(
        '文档类型', max_length=32, choices=DocType.choices,
        default=DocType.OTHER
    )
    title = models.CharField(
        '文档标题', max_length=200, blank=True, default='',
        help_text='留空则用文件名'
    )
    file = models.FileField('文件', upload_to=project_doc_path)
    version = models.CharField('版本', max_length=32, blank=True, default='V1.0')
    note = models.CharField('说明', max_length=300, blank=True, default='')
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='uploaded_documents',
        verbose_name='上传人'
    )
    uploaded_at = models.DateTimeField('上传时间', auto_now_add=True)

    class Meta:
        verbose_name = '项目文档'
        verbose_name_plural = '项目文档'
        ordering = ['doc_type', '-uploaded_at']

    def __str__(self):
        return f'{self.project.code} {self.get_doc_type_display()}'

    @property
    def stage(self):
        return DOC_TYPE_STAGE.get(self.doc_type, DocStage.OTHER)

    @property
    def display_title(self):
        return self.title or (self.file.name.rsplit('/', 1)[-1] if self.file else '')

    @property
    def ext(self):
        """文件后缀，模板里用来配图标"""
        name = self.file.name if self.file else ''
        return name.rsplit('.', 1)[-1].lower() if '.' in name else ''

    @property
    def size_kb(self):
        try:
            return round(self.file.size / 1024, 1)
        except (OSError, ValueError):
            return 0
