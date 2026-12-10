"""物料、入库、出库、库存台账"""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.db.models.signals import post_delete, pre_save
from django.utils import timezone
from django.dispatch import receiver
from finance.storage import FinancePrivateStorage
from .product_plan_storage import ProductPlanStorage


def _line_amount_sum():
    """数据库侧汇总「数量 × 单价」，替代 Python 属性 amount"""
    return Sum(ExpressionWrapper(
        F('quantity') * F('unit_price'),
        output_field=DecimalField(max_digits=16, decimal_places=2),
    ))


class EngineeringLabel(models.Model):
    customer = models.CharField('客户', max_length=80)
    supplier = models.CharField('供应商', max_length=80)
    product_name = models.CharField('产品名称', max_length=80)
    part_number = models.CharField('料号', max_length=80)
    specification = models.CharField('产品规格', max_length=100)
    conductivity = models.CharField('导热系数', max_length=48, blank=True)
    quantity = models.DecimalField('数量', max_digits=12, decimal_places=3,
                                   validators=[MinValueValidator(Decimal('0.001'))])
    unit = models.CharField('数量单位', max_length=12, default='PCS')
    production_date = models.DateField('生产日期')
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name='+', verbose_name='修改人')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('修改时间', auto_now=True)

    class Meta:
        verbose_name = '工程产品标签'
        ordering = ['-updated_at', '-pk']

    def __str__(self):
        return f'{self.part_number} {self.product_name}'


class EngineeringLabelPrint(models.Model):
    label = models.ForeignKey(EngineeringLabel, null=True, blank=True, on_delete=models.SET_NULL, related_name='prints')
    snapshot = models.JSONField('打印内容')
    image = models.BinaryField('标签快照')
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                 related_name='+', verbose_name='发起人')
    operator_name = models.CharField('发起人姓名', max_length=150)
    created_at = models.DateTimeField('生成打印件时间', auto_now_add=True)
    confirmed_at = models.DateTimeField('确认打印时间', null=True, blank=True)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='+', verbose_name='确认人')
    correction = models.JSONField('更正内容', default=dict, blank=True)
    correction_reason = models.CharField('更正原因', max_length=200, blank=True)
    corrected_at = models.DateTimeField('更正时间', null=True, blank=True)
    corrected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='+', verbose_name='更正人')

    class Meta:
        verbose_name = '工程标签打印记录'
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'工程标签打印 #{self.pk}'


def last_purchase_price(item_id, as_of_date=None):
    """某个物料截至指定日期最近一次入库的单价；没有则返回 None"""
    line = (InboundLine.objects
            .filter(item_id=item_id, unit_price__isnull=False)
            .order_by('-order__inbound_date', '-id'))
    if as_of_date:
        line = line.filter(order__inbound_date__lte=as_of_date)
    line = line.first()
    return line.unit_price if line else None


def latest_purchase_reference(item_id, as_of_date=None):
    """Latest effective inbound/manual reference price, not an inventory average."""
    history = ItemPriceHistory.objects.filter(item_id=item_id, active=True)
    if as_of_date:
        history = history.filter(effective_date__lte=as_of_date)
    event = history.order_by('-effective_date', '-id').values_list(
        'unit_price', flat=True).first()
    if event is not None:
        return event
    return last_purchase_price(item_id, as_of_date)


def refresh_item_purchase_price(item_id):
    """Synchronize the dated latest inbound price onto the item master."""
    latest = (ItemPriceHistory.objects.filter(item_id=item_id, active=True)
              .order_by('-effective_date', '-id')
              .values('unit_price', 'effective_date').first())
    if latest:
        Item.objects.filter(pk=item_id).update(
            purchase_price=latest['unit_price'],
            purchase_price_date=latest['effective_date'],
        )
        return
    latest = (InboundLine.objects
              .filter(item_id=item_id, unit_price__isnull=False)
              .order_by('-order__inbound_date', '-id')
              .values('unit_price', 'order__inbound_date').first())
    if latest:
        Item.objects.filter(pk=item_id).update(
            purchase_price=latest['unit_price'],
            purchase_price_date=latest['order__inbound_date'],
        )
    else:
        Item.objects.filter(pk=item_id).update(
            purchase_price=None,
            purchase_price_date=None,
        )


def weighted_purchase_price(item_id, as_of_date=None):
    """Quantity-weighted average of dated inbound prices, optionally as of a date."""
    lines = InboundLine.objects.filter(item_id=item_id, unit_price__isnull=False)
    if as_of_date:
        lines = lines.filter(order__inbound_date__lte=as_of_date)
    totals = lines.aggregate(
        total_quantity=Sum('quantity'),
        amount=Sum(ExpressionWrapper(
            F('quantity') * F('unit_price'),
            output_field=DecimalField(max_digits=20, decimal_places=2),
        )),
    )
    if not totals['total_quantity']:
        return None
    return (totals['amount'] / totals['total_quantity']).quantize(Decimal('0.01'))


class ItemKind(models.TextChoices):
    """物料类型：采购件（外购物料） / 成品（自己生产的产品）"""
    PURCHASED = 'purchased', '采购件'
    FINISHED = 'finished', '成品'


class PaymentStatus(models.TextChoices):
    """
    收付款状态 —— 采购入库（付给供应商）和销售送货（客户付给我们）共用。

    label 用中性说法，页面上按语境显示「未付款 / 未收款」。
    """
    UNPAID = 'unpaid', '未付款'
    PARTIAL = 'partial', '部分付款'
    PAID = 'paid', '已付清'


class Category(models.Model):
    """Separate category trees for purchased materials and finished products."""
    kind = models.CharField('分类归属', max_length=16, choices=ItemKind.choices, default=ItemKind.PURCHASED)
    name = models.CharField('分类名称', max_length=64)
    parent = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='children', verbose_name='上级分类'
    )
    sort_order = models.IntegerField('排序', default=0)
    note = models.CharField('备注', max_length=200, blank=True, default='')

    class Meta:
        verbose_name = '原料及产品分类'
        verbose_name_plural = '原料及产品分类'
        ordering = ['sort_order', 'name']
        constraints = [
            models.UniqueConstraint(fields=('kind', 'name'), name='inventory_category_kind_name_unique'),
            models.CheckConstraint(check=models.Q(kind__in=ItemKind.values), name='inventory_category_valid_kind'),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.pk and Category.objects.filter(pk=self.pk).exclude(kind=self.kind).exists():
            raise ValidationError({'kind': '已有分类不可切换归属，请在对应分类库新建。'})
        parent = self.parent if self.parent_id else None
        visited = {self.pk} if self.pk else set()
        while parent is not None:
            if parent.kind != self.kind:
                raise ValidationError({'parent': '上级分类必须与当前分类同属原料或同属产品。'})
            if parent.pk in visited:
                raise ValidationError({'parent': '不能把当前分类或其下级设为上级分类。'})
            visited.add(parent.pk)
            parent = parent.parent if parent.parent_id else None


class Supplier(models.Model):
    """供应商档案 —— 含联系人信息"""
    code = models.CharField('供应商编号', max_length=64, unique=True,
                            blank=True, default='')
    name = models.CharField('供应商名称', max_length=200, unique=True)
    short_name = models.CharField('简称', max_length=64, blank=True, default='')
    contact_person = models.CharField('联系人', max_length=64, blank=True, default='')
    phone = models.CharField('联系电话', max_length=64, blank=True, default='')
    mobile = models.CharField('手机', max_length=64, blank=True, default='')
    email = models.EmailField('邮箱', blank=True, default='')
    address = models.CharField('地址', max_length=300, blank=True, default='')
    website = models.CharField('网址', max_length=200, blank=True, default='')
    bank_info = models.CharField('开户行及账号', max_length=200, blank=True, default='')
    tax_no = models.CharField('税号', max_length=64, blank=True, default='')
    note = models.TextField('备注', blank=True, default='')
    is_active = models.BooleanField('启用', default=True)

    # ---------- 采购专用 ----------
    payment_terms = models.CharField(
        '付款条件', max_length=200, blank=True, default='',
        help_text='如「月结30天」「货到付款」'
    )
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '供应商'
        verbose_name_plural = '供应商'
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def contact_summary(self):
        parts = [part for part in (self.contact_person, self.phone) if part]
        return ' / '.join(parts) if parts else '-'


class SupplierInvoice(models.Model):
    """Supplier-side invoice record; recording it never posts stock/payables."""
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT,
                                 related_name='invoices', verbose_name='供应商')
    inbound_order = models.ForeignKey(
        'InboundOrder', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='invoices', verbose_name='关联入库单')
    purchase_order = models.ForeignKey(
        'PurchaseOrder', on_delete=models.PROTECT, null=True, blank=True,
        related_name='invoices', verbose_name='关联采购单')
    invoice_no = models.CharField('发票号码', max_length=64, blank=True, default='')
    invoice_date = models.DateField('开票日期', default=date.today)
    invoice_type = models.CharField('发票类型', max_length=32, blank=True, default='')
    amount = models.DecimalField('价税合计', max_digits=14, decimal_places=2,
                                 validators=[MinValueValidator(Decimal('0.00'))])
    tax_amount = models.DecimalField('税额', max_digits=14, decimal_places=2,
                                     null=True, blank=True)
    note = models.CharField('备注', max_length=240, blank=True, default='')
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                 null=True, blank=True, verbose_name='登记人')
    created_at = models.DateTimeField('登记时间', auto_now_add=True)

    class Meta:
        ordering = ['-invoice_date', '-id']
        verbose_name = '供应商进项发票'
        verbose_name_plural = '供应商进项发票'

    def __str__(self):
        return self.invoice_no or f'{self.supplier} {self.invoice_date} {self.amount}'

class Customer(models.Model):
    """客户档案 —— 销售送货单用"""
    code = models.CharField('客户编号', max_length=64, unique=True,
                            blank=True, default='')
    name = models.CharField('客户名称', max_length=200, unique=True)
    short_name = models.CharField('简称', max_length=64, blank=True, default='')
    contact_person = models.CharField('联系人', max_length=64, blank=True, default='')
    phone = models.CharField('联系电话', max_length=64, blank=True, default='')
    mobile = models.CharField('手机', max_length=64, blank=True, default='')
    email = models.EmailField('邮箱', blank=True, default='')
    address = models.CharField('地址', max_length=300, blank=True, default='')
    delivery_address = models.CharField(
        '默认收货地址', max_length=300, blank=True, default='',
        help_text='送货单默认带出，可单张单据修改'
    )
    bank_info = models.CharField('开户行及账号', max_length=200, blank=True, default='')
    tax_no = models.CharField('税号', max_length=64, blank=True, default='')
    payment_terms = models.CharField(
        '结算方式', max_length=200, blank=True, default='',
        help_text='如「月结30天」'
    )
    note = models.TextField('备注', blank=True, default='')
    is_active = models.BooleanField('启用', default=True)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '客户'
        verbose_name_plural = '客户'
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def contact_summary(self):
        parts = [p for p in [self.contact_person, self.phone] if p]
        return ' / '.join(parts) if parts else '-'


class CustomerOrderStatus(models.TextChoices):
    QUOTATION = 'quotation', '报价中'
    TO_SAMPLE = 'to_sample', '待打样'
    SAMPLING = 'sampling', '打样中'
    SAMPLE_READY = 'sample_ready', '已打样待送样'
    SAMPLE_SENT = 'sample_sent', '已送样待确认'
    SAMPLE_CONFIRMED = 'sample_confirmed', '样品已确认'
    FORMAL = 'formal', '正式订单'
    IN_PRODUCTION = 'in_production', '生产中'
    TO_DELIVER = 'to_deliver', '待送货'
    DELIVERED = 'delivered', '已送货'
    RECEIVED = 'received', '已签收'
    CANCELLED = 'cancelled', '已取消'


class CustomerOrder(models.Model):
    """Commercial order lifecycle, separate from stock-posting delivery docs."""
    class DocumentType(models.TextChoices):
        STANDARD = 'standard', '标准订单'
        SUPPLEMENT = 'supplement', '补充订单'
        CHANGE = 'change', '变更订单'

    order_no = models.CharField('客户订单号', max_length=64, unique=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT,
                                 related_name='customer_orders', verbose_name='客户')
    status = models.CharField('订单阶段', max_length=20,
                              choices=CustomerOrderStatus.choices,
                              default=CustomerOrderStatus.TO_SAMPLE)
    order_date = models.DateField('订单日期', default=date.today)
    delivery_due_date = models.DateField('约定交货日期', null=True, blank=True)
    customer_po_no = models.CharField('客户采购单号', max_length=80, blank=True, db_index=True)
    source_no = models.CharField('源单编号', max_length=80, blank=True)
    document_type = models.CharField('单据类型', max_length=16, choices=DocumentType.choices,
                                     default=DocumentType.STANDARD)
    customer_po_date = models.DateField('PO 创建日期', null=True, blank=True)
    seller_name = models.CharField('供应商名称（我方）', max_length=200, blank=True)
    note = models.TextField('备注', blank=True, default='')
    operator = models.ForeignKey(settings.AUTH_USER_MODEL,
                                 on_delete=models.PROTECT,
                                 related_name='customer_orders',
                                 verbose_name='经办人')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    operator_name = models.CharField('经办人（手填）', max_length=100, blank=True, default='')

    class Meta:
        ordering = ['-order_date', '-id']
        verbose_name = '客户订单'
        verbose_name_plural = '客户订单'

    def __str__(self):
        return self.order_no


class CustomerPurchasePlan(models.Model):
    class Status(models.TextChoices):
        FORECAST = 'forecast', '客户预告'
        CONFIRMED = 'confirmed', '已确认计划'
        CLOSED = 'closed', '已关闭'

    reference = models.CharField('客户计划号', max_length=64, db_index=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, verbose_name='客户')
    product = models.ForeignKey('Item', on_delete=models.PROTECT, verbose_name='产品',
                                limit_choices_to={'kind': ItemKind.FINISHED})
    customer_code = models.CharField('客户产品编码', max_length=80, blank=True, null=True)
    legacy_code = models.CharField('旧产品编码', max_length=80, blank=True, null=True)
    specification = models.CharField('客户产品规格', max_length=200, blank=True, null=True)
    expected_date = models.DateField('预计交货日')
    quantity = models.DecimalField('计划数量', max_digits=12, decimal_places=3,
                                   validators=[MinValueValidator(Decimal('0.001'))])
    status = models.CharField('状态', choices=Status.choices, default=Status.FORECAST, max_length=16)
    note = models.CharField('备注', max_length=240, blank=True)
    created_at = models.DateTimeField('创建时间', default=timezone.now, null=True, editable=False)
    viewed_at = models.DateTimeField('已查看时间', null=True, editable=False)
    viewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, editable=False,
                                  on_delete=models.SET_NULL, related_name='+')

    def validate_order_identity(self, previous):
        from django.core.exceptions import ValidationError
        if previous.order_lines.exists() and (self.customer_id, self.product_id) != (previous.customer_id, previous.product_id):
            raise ValidationError('已有来源订单，不能更换计划的客户或产品。')

    def __str__(self):
        return self.reference


class EnvironmentalDocument(models.Model):
    title = models.CharField('资料名称', max_length=160)
    reference = models.CharField('报告/证书编号', max_length=100, blank=True)
    item = models.ForeignKey('Item', on_delete=models.PROTECT, null=True, blank=True, verbose_name='关联原料或成品')
    issued_date = models.DateField('签发日期', null=True, blank=True)
    valid_until = models.DateField('有效期至', null=True, blank=True)
    note = models.CharField('说明', max_length=240, blank=True)

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.issued_date and self.valid_until and self.valid_until < self.issued_date:
            raise ValidationError({'valid_until': '有效期不能早于签发日期。'})


class SupplierReturnRecord(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', '待处理'
        AGREED = 'agreed', '供应商已确认'
        READY = 'ready', '待退货'
        PARTIAL = 'partial', '部分已退'
        SENT = 'sent', '已退回供应商'
        CLOSED = 'closed', '已结案'
        CANCELLED = 'cancelled', '已取消'

    class Review(models.TextChoices):
        DRAFT = 'draft', '未申请'
        PENDING = 'pending', '待审核'
        APPROVED = 'approved', '审核通过'
        REJECTED = 'rejected', '已退回'

    reference = models.CharField('退货单号', max_length=64, unique=True)
    receipt_line = models.ForeignKey('InboundLine', on_delete=models.PROTECT, verbose_name='原入库明细')
    return_date = models.DateField('登记日期', default=date.today)
    quantity = models.DecimalField('登记数量', max_digits=12, decimal_places=3,
                                   validators=[MinValueValidator(Decimal('0.001'))])
    status = models.CharField('状态', choices=Status.choices, default=Status.PENDING, max_length=16)
    reason = models.CharField('退货原因', max_length=240)
    note = models.CharField('物流/结算处理记录', max_length=240, blank=True)
    created_at = models.DateTimeField('创建时间', null=True, blank=True, editable=False)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    applied_at = models.DateTimeField('申请时间', null=True, blank=True)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    review_status = models.CharField('审核状态', max_length=16, choices=Review.choices, blank=True)
    reviewed_at = models.DateTimeField('审核时间', null=True, blank=True)
    review_note = models.CharField('审核意见', max_length=240, blank=True)
    returned_quantity = models.DecimalField('已退', max_digits=12, decimal_places=3, null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.CheckConstraint(
            check=models.Q(returned_quantity__isnull=True) | models.Q(returned_quantity__gte=0, returned_quantity__lte=F('quantity')),
            name='supplier_return_confirmed_within_request')]

    @property
    def supplier_name(self):
        return self.receipt_line.order.supplier or ''

    @property
    def origin(self):
        return f'{self.receipt_line.order.order_no} · {self.receipt_line.item.code} {self.receipt_line.item.name}'

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.receipt_line_id and not self.receipt_line.order.supplier_id:
            raise ValidationError({'receipt_line': '只能登记有供应商的入库明细。'})
        if self.receipt_line_id and self.receipt_line.item.kind != ItemKind.PURCHASED:
            raise ValidationError({'receipt_line': '只能关联采购原料的入库明细。'})
        if self.receipt_line_id and self.return_date and self.return_date < self.receipt_line.order.inbound_date:
            raise ValidationError({'return_date': '退料日期不能早于原入库日期。'})
        if self.receipt_line_id and self.quantity is not None and self.quantity > self.receipt_line.quantity:
            raise ValidationError({'quantity': '不能超过该入库明细的收货数量。'})

    def __str__(self):
        return self.reference


class SupplierReturnShipment(models.Model):
    return_record = models.ForeignKey(SupplierReturnRecord, on_delete=models.PROTECT, related_name='shipments')
    date = models.DateField('实际登记退回日', db_index=True)
    quantity = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        constraints = [models.CheckConstraint(check=models.Q(quantity__gt=0), name='supplier_return_shipped_positive')]


class CustomerOrderLine(models.Model):
    class POState(models.TextChoices):
        OPEN = 'open', '有效'
        CLOSED = 'closed', '已关闭'
        CANCELLED = 'cancelled', '已取消'

    order = models.ForeignKey(CustomerOrder, on_delete=models.CASCADE,
                              related_name='lines', verbose_name='客户订单')
    product = models.ForeignKey('Item', on_delete=models.PROTECT,
                                related_name='customer_order_lines',
                                limit_choices_to={'kind': ItemKind.FINISHED},
                                verbose_name='产品')
    quantity = models.DecimalField('数量', max_digits=12, decimal_places=3,
                                   validators=[MinValueValidator(Decimal('0.001'))])
    unit_price = models.DecimalField('订单单价', max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal('0.00'))])
    remark = models.CharField('要求/备注', max_length=200, blank=True, default='')
    customer_line_no = models.CharField('客户行号', max_length=32, blank=True)
    customer_item_code = models.CharField('客户产品编码', max_length=80, blank=True)
    legacy_item_code = models.CharField('旧产品编码', max_length=80, blank=True)
    customer_item_spec = models.CharField('客户产品规格', max_length=200, blank=True)
    purchase_plan = models.ForeignKey(CustomerPurchasePlan, null=True, editable=False, on_delete=models.PROTECT,
                                      related_name='order_lines', verbose_name='来源客户采购计划')
    customer_model = models.CharField('客户机型', max_length=120, blank=True)
    requested_arrival = models.DateField('要求到货日期', null=True, blank=True)
    po_state = models.CharField('客户订单行状态', max_length=16, choices=POState.choices, default=POState.OPEN)
    confirmed_delivery = models.DateField('已确认交期', null=True, blank=True)
    draft_delivery = models.DateField('当前回复交期', null=True, blank=True)
    draft_reason = models.CharField('草稿延期／变更原因', max_length=240, blank=True)
    delivery_reason = models.CharField('延期／变更原因', max_length=240, blank=True)
    first_reply_at = models.DateTimeField('首次回复日期', null=True, blank=True)
    revised_reply_at = models.DateTimeField('交期修改日期', null=True, blank=True)
    reply_version = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['id']
        verbose_name = '客户订单产品'
        verbose_name_plural = '客户订单产品'


class CustomerOrderContract(models.Model):
    order = models.ForeignKey(CustomerOrder, on_delete=models.CASCADE, related_name='customer_contracts')
    file = models.FileField(upload_to='customer-contracts/%Y/%m/', max_length=500, storage=FinancePrivateStorage())
    original_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


def format_material_specification(model_no, size_spec, technical_spec=''):
    parts = (' '.join((value or '').split()) for value in (model_no, size_spec))
    return ' / '.join(dict.fromkeys(filter(None, parts))) or ' '.join((technical_spec or '').split())


class Item(models.Model):
    """物料档案 —— 采购件与自产成品共用，靠 kind 区分"""
    kind = models.CharField(
        '物料类型', max_length=16, choices=ItemKind.choices,
        default=ItemKind.PURCHASED,
        help_text='采购件：外购物料；成品：自己生产的产品，可建组装单'
    )
    category = models.ForeignKey(
        Category, on_delete=models.PROTECT,
        related_name='items', verbose_name='分类'
    )

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.category_id and self.category.kind != self.kind:
            raise ValidationError({'category': '原料只能选原料分类，产品只能选产品分类。'})

    code = models.CharField('物料编码', max_length=64, unique=True)
    name = models.CharField('物料名称', max_length=200)
    model_no = models.CharField('型号规格', max_length=200, blank=True, default='')
    size_spec = models.CharField('尺寸规格', max_length=100, blank=True, default='')
    thermal_conductivity = models.CharField('导热系数', max_length=48, blank=True, default='',
                                            help_text='例如 1.5 W/(m·K)')
    brand = models.CharField('品牌', max_length=100, blank=True, default='')
    manufacturer = models.CharField('生产厂家', max_length=160, blank=True, default='')
    unit = models.CharField('单位', max_length=16, default='个')
    spec = models.TextField('技术参数', blank=True, default='')
    supplier = models.ForeignKey(
        Supplier, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='items', verbose_name='默认供应商'
    )
    min_stock = models.IntegerField(
        '安全库存', default=0,
        validators=[MinValueValidator(0)],
        help_text='低于此数量时提示补货'
    )
    purchase_price = models.DecimalField(
        '当前采购单价', max_digits=12, decimal_places=2,
        null=True, blank=True, default=None,
    )
    purchase_price_date = models.DateField(
        '采购单价日期', null=True, blank=True, default=None,
    )
    note = models.TextField('备注', blank=True, default='')
    is_active = models.BooleanField('启用', default=True)
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '物料'
        verbose_name_plural = '物料'
        ordering = ['category', 'code']
        indexes = [
            models.Index(fields=['code']),
            models.Index(fields=['name']),
        ]

    def __str__(self):
        # 下拉框、后台列表里带上分类和编码，便于识别物料。
        cat = self.category.name if self.category_id else '未分类'
        spec = ' '.join(self.spec.split())
        if len(spec) > 45:
            spec = spec[:44] + '…'
        variant = ' / '.join(filter(None, (self.model_no, self.size_spec, self.thermal_conductivity,
                                          self.brand, self.manufacturer, spec)))
        return f'[{cat}] {self.code} {self.name}' + (f' · {variant}' if variant else '')

    @property
    def material_specification(self):
        return format_material_specification(self.model_no, self.size_spec, self.spec)

    @property
    def current_stock(self):
        """实时库存 —— 由台账汇总得出，不单独存字段"""
        agg = self.ledger.aggregate(s=Sum('change_qty'))
        return agg['s'] or 0

    @property
    def is_low_stock(self):
        return self.current_stock <= self.min_stock


class InboundOrder(models.Model):
    """入库单 —— 采购收货（数量入库）+ 对供应商的应付账款"""
    order_no = models.CharField('入库单号', max_length=64, unique=True)
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='inbound_orders', verbose_name='供应商'
    )
    purchase_no = models.CharField(
        '采购单号', max_length=64, blank=True, default='',
        help_text='供应商侧的订单号 / 我方请购单号，便于对账'
    )
    receipt_no = models.CharField(
        '送货单号', max_length=64, blank=True, default='',
        help_text='供应商送货单上的单号'
    )
    inbound_date = models.DateField('入库日期', default=date.today)
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='inbound_orders', verbose_name='经办人'
    )
    note = models.TextField('备注', blank=True, default='')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    # ---------- 付款给供应商（应付账款） ----------
    due_date = models.DateField(
        '约定付款日期', null=True, blank=True,
        help_text='和供应商约定哪天付款，留空表示未约定'
    )
    paid_amount = models.DecimalField(
        '已付金额', max_digits=12, decimal_places=2, default=Decimal('0.00'),
        help_text='由「付款记录」自动汇总，不手工填'
    )

    operator_name = models.CharField('经办人（手填）', max_length=100, blank=True, default='')

    class Meta:
        verbose_name = '入库单'
        verbose_name_plural = '入库单'
        ordering = ['-inbound_date', '-id']

    def __str__(self):
        return self.order_no

    def save(self, *args, **kwargs):
        old_date = None
        if self.pk:
            old_date = (InboundOrder.objects.filter(pk=self.pk)
                        .values_list('inbound_date', flat=True).first())
        super().save(*args, **kwargs)
        if old_date is not None and old_date != self.inbound_date:
            for item_id in self.lines.values_list('item_id', flat=True).distinct():
                ItemPriceHistory.objects.filter(
                    inbound_line__order_id=self.pk,
                    item_id=item_id).update(effective_date=self.inbound_date)
                refresh_item_purchase_price(item_id)

    def delete(self, *args, **kwargs):
        item_ids = set(self.lines.values_list('item_id', flat=True))
        (ItemPriceHistory.objects.filter(inbound_line__order_id=self.pk)
         .update(inbound_line=None, active=False,
                 note=f'入库单作废：{self.order_no}'))
        result = super().delete(*args, **kwargs)
        for item_id in item_ids:
            refresh_item_purchase_price(item_id)
        return result

    @property
    def total_qty(self):
        return self.lines.aggregate(s=Sum('quantity'))['s'] or 0

    @property
    def total_amount(self):
        return self.lines.aggregate(s=_line_amount_sum())['s'] or Decimal('0.00')

    # ---------- 付款状态 ----------
    @property
    def unpaid_amount(self):
        """还欠供应商多少"""
        return (self.total_amount - (self.paid_amount or 0)).quantize(Decimal('0.01'))

    @property
    def payment_status(self):
        total = self.total_amount
        if total <= 0:
            return ''
        paid = self.paid_amount or 0
        if paid <= 0:
            return PaymentStatus.UNPAID
        if paid >= total:
            return PaymentStatus.PAID
        return PaymentStatus.PARTIAL

    @property
    def payment_status_label(self):
        return dict(PaymentStatus.choices).get(self.payment_status, '')

    @property
    def is_overdue(self):
        """是否已过约定付款日还没付清"""
        if not self.due_date or self.payment_status == PaymentStatus.PAID:
            return False
        return self.due_date < date.today()

    @property
    def overdue_days(self):
        if not self.is_overdue:
            return 0
        return (date.today() - self.due_date).days



class InboundLine(models.Model):
    """入库明细 —— 记录数量"""
    order = models.ForeignKey(
        InboundOrder, on_delete=models.CASCADE,
        related_name='lines', verbose_name='入库单'
    )
    item = models.ForeignKey(
        Item, on_delete=models.PROTECT,
        related_name='inbound_lines', verbose_name='物料'
    )
    quantity = models.DecimalField(
        '数量', max_digits=14, decimal_places=3,
        validators=[MinValueValidator(Decimal('0.001'))],
    )
    unit_price = models.DecimalField(
        '单价', max_digits=12, decimal_places=2,
        null=True, blank=True, default=None,
        validators=[MinValueValidator(Decimal('0.00'))],
    )
    remark = models.CharField('备注', max_length=200, blank=True, default='')

    class Meta:
        verbose_name = '入库明细'
        verbose_name_plural = '入库明细'
        ordering = ['id']

    def __str__(self):
        return f'{self.item.name} x{self.quantity}'

    def save(self, *args, **kwargs):
        old = None
        if self.pk:
            old = (InboundLine.objects.filter(pk=self.pk)
                   .values('item_id', 'unit_price').first())
        super().save(*args, **kwargs)
        event = ItemPriceHistory.objects.filter(inbound_line=self).first()
        changed_price = bool(old and (
            old['item_id'] != self.item_id or old['unit_price'] != self.unit_price))
        if event and changed_price:
            previous_item_id = event.item_id
            event.inbound_line = None
            event.active = False
            event.note = f'入库单价修正前记录：{self.order.order_no}'
            event.save(update_fields=['inbound_line', 'active', 'note'])
            refresh_item_purchase_price(previous_item_id)
            event = None
        if self.unit_price is None:
            if event:
                event.active = False
                event.save(update_fields=['active'])
        elif event:
            event.item_id = self.item_id
            event.unit_price = self.unit_price
            event.effective_date = self.order.inbound_date
            event.active = True
            event.save(update_fields=['item', 'unit_price', 'effective_date', 'active'])
        else:
            ItemPriceHistory.objects.create(
                inbound_line=self, item_id=self.item_id,
                unit_price=self.unit_price,
                effective_date=self.order.inbound_date,
                source=ItemPriceHistory.Source.INBOUND)
        if old and old['item_id'] != self.item_id:
            refresh_item_purchase_price(old['item_id'])
        refresh_item_purchase_price(self.item_id)

    def delete(self, *args, **kwargs):
        item_id = self.item_id
        (ItemPriceHistory.objects.filter(inbound_line_id=self.pk)
         .update(inbound_line=None, active=False,
                 note=f'入库明细删除：{self.order.order_no}'))
        result = super().delete(*args, **kwargs)
        refresh_item_purchase_price(item_id)
        return result

    @property
    def amount(self):
        if self.unit_price is None:
            return None
        return (self.unit_price * self.quantity).quantize(Decimal('0.01'))


class ItemPriceHistory(models.Model):
    """Auditable item reference-price events; purchase lines remain the source docs."""

    class Source(models.TextChoices):
        INBOUND = 'inbound', '入库单价'
        MANUAL = 'manual', '手工调整'

    item = models.ForeignKey(
        Item, on_delete=models.CASCADE, related_name='price_history',
        verbose_name='物料')
    inbound_line = models.OneToOneField(
        InboundLine, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='price_history_event', verbose_name='入库明细')
    unit_price = models.DecimalField('单价', max_digits=12, decimal_places=2, null=True, blank=True)
    previous_price = models.DecimalField('原价', max_digits=12, decimal_places=2, null=True, blank=True)
    source_no = models.CharField('来源单号', max_length=64, blank=True, default='')
    effective_date = models.DateField('生效日期')
    source = models.CharField('来源', max_length=16, choices=Source.choices)
    active = models.BooleanField('计入当前参考价', default=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name='修改人')
    note = models.CharField('说明', max_length=200, blank=True, default='')
    created_at = models.DateTimeField('记录时间', auto_now_add=True)

    class Meta:
        ordering = ['-effective_date', '-id']
        verbose_name = '物料单价历史'
        verbose_name_plural = '物料单价历史'


@receiver(post_delete, sender=InboundLine)
def deactivate_deleted_inbound_price(sender, instance, **kwargs):
    event = ItemPriceHistory.objects.filter(inbound_line_id=instance.pk).first()
    if event:
        item_id = event.item_id
        event.inbound_line = None
        event.active = False
        event.note = event.note or f'入库明细已删除：{instance.order_id}'
        event.save(update_fields=['inbound_line', 'active', 'note'])
        refresh_item_purchase_price(item_id)


class OutboundKind(models.TextChoices):
    """出库去向"""
    PROJECT = 'project', '领料出库（装到项目/设备上，不归还）'
    SALE = 'sale', '销售出库（送货给客户）'


class OutboundOrder(models.Model):
    """
    出库单 —— 两种去向：
      · 领料出库：物料装到某个项目设备上，永久记录，不归还。
        项目和客户都是选填 —— 领料时知道用在哪个项目、给哪个客户做就填上，
        临时领用、备件、研发试用等情况不填也能出库。
      · 销售出库：作为送货单，发给客户，可发货/送货签收
    """
    order_no = models.CharField('出库单号', max_length=64, unique=True)
    outbound_type = models.CharField(
        '出库类型', max_length=16, choices=OutboundKind.choices,
        default=OutboundKind.PROJECT
    )

    # ---------- 领料出库（项目 / 客户均可选填） ----------
    project = models.ForeignKey(
        'projects.Project', on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='outbound_orders', verbose_name='使用项目',
        help_text='这批料用在哪个项目上，选填'
    )
    device = models.ForeignKey(
        'projects.ProjectDevice', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='outbound_orders', verbose_name='用在设备上'
    )
    usage_note = models.TextField(
        '用途说明', blank=True, default='',
        help_text='说明这批物料具体用在什么地方'
    )

    # ---------- 客户（销售出库必填；领料出库选填） ----------
    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='outbound_orders', verbose_name='客户',
        help_text='领料时填「这批料是给哪个客户做的」，选填；销售出库必填'
    )
    delivery_no = models.CharField(
        '送货单号', max_length=64, blank=True, default='',
        help_text='留空自动生成 SH-日期-序号'
    )
    sales_order_no = models.CharField(
        '销售订单号', max_length=64, blank=True, default=''
    )
    is_sample = models.BooleanField('送样单', default=False)
    signed_at = models.DateTimeField('客户签收时间', null=True, blank=True)
    signed_by = models.CharField('客户签收人', max_length=100, blank=True)
    delivery_address = models.CharField('送货地址', max_length=300, blank=True, default='')
    contact_person = models.CharField('客户联系人', max_length=64, blank=True, default='')
    contact_phone = models.CharField('联系人电话', max_length=64, blank=True, default='')
    discount = models.DecimalField(
        '折扣/优惠金额', max_digits=12, decimal_places=2,
        default=Decimal('0.00'), validators=[MinValueValidator(Decimal('0.00'))]
    )
    received_amount = models.DecimalField(
        '已收金额', max_digits=12, decimal_places=2, default=Decimal('0.00')
    )

    # ---------- 通用 ----------
    outbound_date = models.DateField('出库日期', default=date.today)
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='outbound_orders', verbose_name='经办人'
    )
    receiver = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='received_outbounds', verbose_name='领用人',
        help_text='项目领用时填；销售出库用上面的客户联系人'
    )
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    operator_name = models.CharField('经办人（手填）', max_length=100, blank=True, default='')

    class Meta:
        verbose_name = '出库单'
        verbose_name_plural = '出库单'
        ordering = ['-outbound_date', '-id']

    def __str__(self):
        return self.order_no

    @property
    def total_qty(self):
        return self.lines.aggregate(s=Sum('quantity'))['s'] or 0

    @property
    def subtotal(self):
        """明细金额合计（不含折扣）"""
        return self.lines.aggregate(s=_line_amount_sum())['s'] or Decimal('0.00')

    @property
    def total_amount(self):
        """应收金额 = 明细合计 - 折扣"""
        return (self.subtotal - (self.discount or 0)).quantize(Decimal('0.01'))

    @property
    def unpaid_amount(self):
        return (self.total_amount - (self.received_amount or 0)).quantize(Decimal('0.01'))

    @property
    def payment_status(self):
        if self.outbound_type != OutboundKind.SALE:
            return ''
        received = self.received_amount or 0
        total = self.total_amount
        if received <= 0:
            return PaymentStatus.UNPAID
        if received >= total:
            return PaymentStatus.PAID
        return PaymentStatus.PARTIAL

    @property
    def payment_status_label(self):
        """销售语境用「收」：未收款 / 部分收款 / 已收款"""
        return {'unpaid': '未收款', 'partial': '部分收款',
                'paid': '已收款'}.get(self.payment_status, '')

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.outbound_type == OutboundKind.SALE:
            if not self.customer_id:
                raise ValidationError({'customer': '销售出库必须选择客户'})
            if self.project_id or self.device_id:
                raise ValidationError('销售出库不需要填项目和设备，请清空')
        else:
            # 领料出库：项目和客户都是选填，只要求设备和项目对得上
            if self.device_id and not self.project_id:
                raise ValidationError(
                    {'project': '选了「用在设备上」就要选使用项目，'
                                '否则不知道是哪台设备'})
            if self.device_id and self.project_id and \
                    self.device.project_id != self.project_id:
                raise ValidationError(
                    {'device': '所选设备不属于这个项目，请重新选择'})

    def save(self, *args, **kwargs):
        # 送货单号留空时自动生成；出库单号与原逻辑保持兼容
        if self.outbound_type == OutboundKind.SALE and not self.delivery_no:
            self.delivery_no = DocSequence.next_no('SH')
        super().save(*args, **kwargs)


class OutboundLine(models.Model):
    """出库明细"""
    order = models.ForeignKey(
        OutboundOrder, on_delete=models.CASCADE,
        related_name='lines', verbose_name='出库单'
    )
    item = models.ForeignKey(
        Item, on_delete=models.PROTECT,
        related_name='outbound_lines', verbose_name='物料'
    )
    quantity = models.DecimalField(
        '数量', max_digits=14, decimal_places=3,
        validators=[MinValueValidator(Decimal('0.001'))],
    )
    unit_price = models.DecimalField(
        '单价', max_digits=12, decimal_places=2,
        null=True, blank=True, default=None,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='销售出库填写；项目领用自动保存领用日采购成本'
    )
    remark = models.CharField('备注', max_length=200, blank=True, default='')

    cost_source = models.CharField('成本来源', max_length=100, blank=True, default='')
    cost_date = models.DateField('成本日期', null=True, blank=True)

    class Meta:
        verbose_name = '出库明细'
        verbose_name_plural = '出库明细'
        ordering = ['id']

    def __str__(self):
        return f'{self.item.name} x{self.quantity}'

    def save(self, *args, **kwargs):
        old_item_id = None
        if self.pk:
            old_item_id = type(self).objects.filter(pk=self.pk).values_list('item_id', flat=True).first()
        if self.order_id and self.order.outbound_type == OutboundKind.PROJECT:
            if self.unit_price is None or (old_item_id and old_item_id != self.item_id):
                from .pricing import estimated_unit_cost
                self.unit_price, self.cost_source = estimated_unit_cost(self.item, self.order.outbound_date)
                self.cost_date = self.order.outbound_date
            elif not self.cost_source:
                self.cost_source = '单据录入成本'
                self.cost_date = self.order.outbound_date
        super().save(*args, **kwargs)

    @property
    def amount(self):
        if self.unit_price is None:
            return None
        return (self.unit_price * self.quantity).quantize(Decimal('0.01'))


class LedgerType(models.TextChoices):
    INBOUND = 'inbound', '入库'
    OUTBOUND = 'outbound', '出库'
    PRODUCTION_IN = 'production_in', '成品入库'
    PRODUCTION_OUT = 'production_out', '生产领料'
    ADJUST = 'adjust', '盘点调整'
    INBOUND_FIX = 'inbound_fix', '入库更正'
    SAMPLE_ISSUE = 'sample_issue', '成品样品领用'
    SAMPLE_RETURN = 'sample_return', '成品样品归还'


def inbound_stock_delta(before, after):
    """
    比较入库明细改动前后的差异，算出每个物料的库存增减。

    before / after 形如 {明细 pk 或 'new-i': (物料 id, 数量)}；
    before 里没有的 key 是新增行，after 里没有的 key 是被删掉的行。
    单价、备注改了不影响库存，所以不在计算范围内。
    """
    delta = {}
    for key, (item_id, qty) in before.items():
        new = after.get(key)
        # 原来的数量先冲掉，再按新行记（改物料、改数量、删行都走这条）
        delta[item_id] = delta.get(item_id, 0) - qty
        if new:
            new_item_id, new_qty = new
            delta[new_item_id] = delta.get(new_item_id, 0) + new_qty
    for key, (item_id, qty) in after.items():
        if key not in before:
            delta[item_id] = delta.get(item_id, 0) + qty
    return {k: v for k, v in delta.items() if v}


# ======================================================================
# 生产：成品配方（BOM）与组装单
# ======================================================================
class BomLine(models.Model):
    """成品配方 —— 生产 1 个成品需要哪些物料、各多少"""
    product = models.ForeignKey(
        Item, on_delete=models.CASCADE,
        related_name='bom_lines', verbose_name='成品',
        limit_choices_to={'kind': ItemKind.FINISHED},
    )
    component = models.ForeignKey(
        Item, on_delete=models.PROTECT,
        related_name='used_in_boms', verbose_name='用料',
        limit_choices_to={'kind': ItemKind.PURCHASED},
    )
    quantity = models.DecimalField(
        '单件用量', max_digits=12, decimal_places=3,
        validators=[MinValueValidator(Decimal('0.001'))],
        help_text='生产 1 个成品需要的数量，可以是小数（如 0.5 米线）'
    )
    remark = models.CharField('备注', max_length=200, blank=True, default='')

    class Meta:
        verbose_name = '成品配方'
        verbose_name_plural = '成品配方'
        ordering = ['product', 'id']
        unique_together = [('product', 'component')]

    def __str__(self):
        return f'{self.product.name} ← {self.component.name} x{self.quantity}'

    @property
    def unit_name(self):
        return self.component.unit


class AssemblyOrder(models.Model):
    """
    组装单（生产入库单）—— 登记生产了多少成品。
    记账时：成品 + 数量（成品入库），原料 - 数量×配方用量（生产领料）。
    """
    order_no = models.CharField('组装单号', max_length=64, unique=True)
    product = models.ForeignKey(
        Item, on_delete=models.PROTECT,
        related_name='assembly_orders', verbose_name='成品'
    )
    quantity = models.DecimalField(
        '生产数量', max_digits=12, decimal_places=3,
        validators=[MinValueValidator(Decimal('0.001'))],
    )
    project = models.ForeignKey(
        'projects.Project', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='assembly_orders', verbose_name='归属项目',
        help_text='如果这批成品是为某个项目生产的，选上项目后材料成本会计入该项目'
    )
    assemble_date = models.DateField('生产日期', default=date.today)
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='assembly_orders', verbose_name='经办人'
    )
    unit_cost = models.DecimalField(
        '单位成本', max_digits=12, decimal_places=2,
        null=True, blank=True, default=None,
        help_text='按配方物料单价 × 用量自动计算，也可手工填写'
    )
    note = models.TextField('备注', blank=True, default='')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    operator_name = models.CharField('经办人（手填）', max_length=100, blank=True, default='')

    class Meta:
        verbose_name = '组装单'
        verbose_name_plural = '组装单'
        ordering = ['-assemble_date', '-id']

    def __str__(self):
        return self.order_no

    def material_rows(self):
        """Return posted consumption when available, otherwise preview the BOM."""
        if self.pk:
            batch = getattr(self, 'finished_batch', None)
            if batch is not None:
                return [{'component': row.item, 'per_unit': row.per_unit, 'required': row.quantity}
                        for row in batch.schedule.materials.select_related('item')]
            posted = list(StockLedger.objects.filter(
                ref_type='assembly', ref_id=self.pk,
                ledger_type=LedgerType.PRODUCTION_OUT,
            ).select_related('item').order_by('id'))
            if posted:
                return [{
                    'component': movement.item,
                    'per_unit': (Decimal(abs(movement.change_qty)) / self.quantity
                                 if self.quantity else Decimal('0')),
                    'required': abs(movement.change_qty),
                } for movement in posted]
        rows = []
        for b in self.product.bom_lines.select_related('component'):
            rows.append({
                'component': b.component,
                'per_unit': b.quantity,
                'required': (b.quantity * self.quantity),
            })
        return rows

    def calc_unit_cost(self):
        """Estimate unit cost using prices effective on the assembly date."""
        total = Decimal('0')
        has_price = False
        for b in self.product.bom_lines.select_related('component'):
            price = latest_purchase_reference(
                b.component_id, as_of_date=self.assemble_date)
            if price is None:
                price = b.component.purchase_price
            if price is not None:
                total += price * b.quantity
                has_price = True
        return total.quantize(Decimal('0.01')) if has_price else None


# ======================================================================
# 销售收款记录
# ======================================================================
class Receipt(models.Model):
    """销售收款记录 —— 同一张送货单可以分多次收款"""
    order = models.ForeignKey(
        OutboundOrder, on_delete=models.PROTECT,
        related_name='receipts', verbose_name='出库单/送货单'
    )
    receipt_date = models.DateField('收款日期', default=date.today)
    amount = models.DecimalField(
        '收款金额', max_digits=12, decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    method = models.CharField(
        '收款方式', max_length=32, blank=True, default='',
        help_text='转账 / 承兑 / 现金 ...'
    )
    note = models.CharField('备注', max_length=200, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, verbose_name='登记人'
    )
    created_at = models.DateTimeField('登记时间', auto_now_add=True)

    class Meta:
        verbose_name = '收款记录'
        verbose_name_plural = '收款记录'
        ordering = ['-receipt_date', '-id']

    def __str__(self):
        return f'{self.order.delivery_no or self.order.order_no} 收款 {self.amount}'

    def clean(self):
        from django.core.exceptions import ValidationError

        if not self.order_id or self.amount is None or self.amount <= 0:
            return
        received = self.order.receipts.exclude(pk=self.pk).aggregate(
            total=Sum('amount'))['total'] or Decimal('0.00')
        if received + self.amount > self.order.total_amount:
            raise ValidationError({
                'amount': f'本单剩余应收 {max(self.order.total_amount - received, Decimal("0.00"))}，不能超收。'
            })


class SupplierPayment(models.Model):
    """
    付款给供应商的记录 —— 一张入库单可以分多次付。

    和销售侧的 Receipt 对称：那边是客户付给我们，这边是我们付给供应商。
    InboundOrder.paid_amount 由这里汇总回写。
    """
    order = models.ForeignKey(
        InboundOrder, on_delete=models.PROTECT, null=True, blank=True,
        related_name='payments', verbose_name='入库单'
    )
    purchase_order = models.ForeignKey(
        'PurchaseOrder', on_delete=models.PROTECT, null=True, blank=True,
        related_name='payments', verbose_name='采购单')
    request_key = models.UUIDField(null=True, unique=True, editable=False)
    pay_date = models.DateField('付款日期', default=date.today)
    amount = models.DecimalField(
        '付款金额', max_digits=12, decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))]
    )
    method = models.CharField(
        '付款方式', max_length=32, blank=True, default='',
        help_text='转账 / 承兑 / 现金 / 微信 ...'
    )
    note = models.CharField('备注', max_length=200, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, verbose_name='登记人'
    )
    created_at = models.DateTimeField('登记时间', auto_now_add=True)

    class Meta:
        verbose_name = '供应商付款'
        verbose_name_plural = '供应商付款'
        ordering = ['-pay_date', '-id']
        constraints = [models.CheckConstraint(
            check=(models.Q(order__isnull=False, purchase_order__isnull=True) |
                   models.Q(order__isnull=True, purchase_order__isnull=False)),
            name='supplier_payment_one_document')]

    def __str__(self):
        parent = self.purchase_order if self.purchase_order_id else self.order
        return f'{parent} 付款 {self.amount}'

    def clean(self):
        from django.core.exceptions import ValidationError

        if not self.order_id or self.amount is None or self.amount <= 0:
            return
        paid = self.order.payments.exclude(pk=self.pk).aggregate(
            total=Sum('amount'))['total'] or Decimal('0.00')
        if paid + self.amount > self.order.total_amount:
            raise ValidationError({
                'amount': f'本单剩余应付 {max(self.order.total_amount - paid, Decimal("0.00"))}，不能超付。'
            })


class StockLedger(models.Model):
    """
    库存台账 —— 唯一改变库存的途径。
    任何库存变动都必须产生一条台账流水，绝不允许直接修改数量。
    """
    item = models.ForeignKey(
        Item, on_delete=models.PROTECT,
        related_name='ledger', verbose_name='物料'
    )
    change_qty = models.DecimalField(
        '变动数量', max_digits=16, decimal_places=3,
        help_text='入库为正，出库为负')
    balance_after = models.DecimalField(
        '变动后结存', max_digits=16, decimal_places=3)
    ledger_type = models.CharField(
        '类型', max_length=16, choices=LedgerType.choices
    )
    ref_type = models.CharField('关联单据类型', max_length=32, blank=True, default='')
    ref_id = models.IntegerField('关联单据 ID', null=True, blank=True)
    ref_no = models.CharField('关联单号', max_length=64, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, verbose_name='操作人'
    )
    note = models.CharField('说明', max_length=200, blank=True, default='')
    created_at = models.DateTimeField('发生时间', auto_now_add=True)

    class Meta:
        verbose_name = '库存流水'
        verbose_name_plural = '库存流水'
        ordering = ['-id']
        indexes = [
            models.Index(fields=['item', '-id']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self):
        sign = '+' if self.change_qty >= 0 else ''
        return f'{self.item.name} {sign}{self.change_qty} → {self.balance_after}'

    @staticmethod
    def require_item_kind(item, expected_kind):
        if expected_kind and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and item.kind != expected_kind:
            from django.core.exceptions import ValidationError

            label = '原料' if expected_kind == ItemKind.PURCHASED else '成品'
            raise ValidationError(f'「{item.code} {item.name}」不属于{label}，此单据不能办理。')

    # ------------------------------------------------------------------
    @staticmethod
    def _post(item, change_qty, ledger_type, *, expected_kind=None, **kwargs):
        """
        内部方法：写一条台账并锁定该物料，保证并发下结存正确。
        自身包裹事务，可安全单独调用；外层再用 atomic 也可嵌套。
        """
        with transaction.atomic():
            # 用 select_for_update 锁行，避免并发写入时结存算错
            locked = Item.objects.select_for_update().get(pk=item.pk)
            StockLedger.require_item_kind(locked, expected_kind or {
                LedgerType.INBOUND: ItemKind.PURCHASED,
                LedgerType.PRODUCTION_OUT: ItemKind.PURCHASED,
                LedgerType.PRODUCTION_IN: ItemKind.FINISHED,
                LedgerType.SAMPLE_ISSUE: ItemKind.FINISHED,
                LedgerType.SAMPLE_RETURN: ItemKind.FINISHED,
            }.get(ledger_type))
            last = (
                StockLedger.objects.filter(item=locked)
                .order_by('-id')
                .first()
            )
            prev_balance = last.balance_after if last else 0
            new_balance = prev_balance + change_qty
            if new_balance < 0:
                raise ValueError(
                    f'物料「{locked.name}」库存不足：当前结存 {prev_balance}，'
                    f'本次需要 {abs(change_qty)}'
                )
            batch = kwargs.pop('purchase_batch', None)
            if change_qty < 0 and locked.kind == ItemKind.FINISHED and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
                reserved = FinishedBatch.objects.filter(product=locked, voided_at__isnull=True).aggregate(
                    total=Sum('remaining'))['total'] or Decimal('0')
                if new_balance < reserved:
                    raise ValueError(f'产品「{locked.name}」库存已保留给客户订单，请通过对应订单或成品批次办理。')
            if batch is not None or change_qty < 0:
                from .purchase_services import allocate_stock
                allocate_stock(locked, prev_balance, change_qty, batch)
            return StockLedger.objects.create(
                item=locked,
                change_qty=change_qty,
                balance_after=new_balance,
                ledger_type=ledger_type,
                **kwargs
            )


    @classmethod
    def apply_inbound(cls, order, lines, operator=None):
        """整单入库：一次性写入所有明细的台账"""
        with transaction.atomic():
            for line in lines:
                cls._post(
                    item=line.item,
                    change_qty=line.quantity,
                    ledger_type=LedgerType.INBOUND,
                    ref_type='inbound',
                    ref_id=order.id,
                    ref_no=order.order_no,
                    operator=operator,
                    note=line.remark or '',
                )

    @classmethod
    def apply_inbound_fix(cls, order, delta, operator=None):
        """
        入库单被修改后，按差额补记台账。

        原明细的流水一律不动（台账是流水账，改历史会破坏对账），
        只把「改完之后还差多少」记一笔，所以改了价格也不会影响库存。
        delta 形如 {item_id: 差额}，正数是补入、负数是冲回。
        """
        with transaction.atomic():
            for item_id, change in delta.items():
                if not change:
                    continue
                cls._post(
                    item=Item.objects.get(pk=item_id),
                    change_qty=change,
                    ledger_type=LedgerType.INBOUND_FIX,
                    ref_type='inbound',
                    ref_id=order.id,
                    ref_no=order.order_no,
                    operator=operator,
                    note='入库单更正',
                )

    @classmethod
    def apply_outbound(cls, order, lines, operator=None):
        """整单出库：库存不足会整体回滚"""
        required = ItemKind.PURCHASED if order.outbound_type == OutboundKind.PROJECT else None
        with transaction.atomic():
            for line in lines:
                cls._post(
                    item=line.item,
                    change_qty=-line.quantity,
                    ledger_type=LedgerType.OUTBOUND,
                    expected_kind=required,
                    ref_type='outbound',
                    ref_id=order.id,
                    ref_no=order.order_no,
                    operator=operator,
                    note=line.remark or '',
                )

    @classmethod
    def apply_assembly(cls, order, operator=None):
        """
        组装单记账：先按配方扣原料（生产领料），再加成品（成品入库）。
        任何一步库存不足都会整单回滚。
        """
        with transaction.atomic():
            rows = order.material_rows()
            for row in rows:
                qty = row['required']
                if qty <= 0:
                    continue
                cls._post(
                    item=row['component'],
                    change_qty=-qty,
                    ledger_type=LedgerType.PRODUCTION_OUT,
                    ref_type='assembly',
                    ref_id=order.id,
                    ref_no=order.order_no,
                    operator=operator,
                    note=f'生产 {order.product.name}',
                )
            cls._post(
                item=order.product,
                change_qty=order.quantity,
                ledger_type=LedgerType.PRODUCTION_IN,
                ref_type='assembly',
                ref_id=order.id,
                ref_no=order.order_no,
                operator=operator,
                note='生产入库',
            )


class DocSequence(models.Model):
    """单据流水号计数器（按天生成单号用）"""
    prefix = models.CharField('前缀', max_length=16)
    day = models.DateField('日期')
    last_no = models.IntegerField('当前序号', default=0)

    class Meta:
        verbose_name = '单号计数'
        verbose_name_plural = '单号计数'
        unique_together = [('prefix', 'day')]

    @classmethod
    def next_no(cls, prefix):
        """生成形如 RK-20261112-001 的单号"""
        # 兼容 USE_TZ=False（项目按本地时间存储，不用 UTC）
        today = timezone.localdate() if timezone.is_aware(timezone.now()) else date.today()
        with transaction.atomic():
            seq, _ = cls.objects.select_for_update().get_or_create(
                prefix=prefix, day=today, defaults={'last_no': 0}
            )
            seq.last_no = F('last_no') + 1
            seq.save(update_fields=['last_no'])
            seq.refresh_from_db(fields=['last_no'])
        return f'{prefix}-{today:%Y%m%d}-{seq.last_no:03d}'


class PurchaseStatus(models.TextChoices):
    DRAFT = 'draft', '草稿'
    PENDING = 'pending', '待签字'
    APPROVED = 'approved', '已签字'
    RETURNED = 'returned', '已退回'
    CANCELLED = 'cancelled', '已取消'


class IssuePurchaseRequest(models.Model):
    key = models.UUIDField(unique=True, editable=False)
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    payload = models.JSONField()

    class Meta:
        ordering = ('-id',)

    @property
    def number(self):
        return f'LLCG-{self.pk}'


class PurchaseOrder(models.Model):
    customer_order = models.ForeignKey(CustomerOrder, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='material_purchases', verbose_name='来源客户订单')
    order_no = models.CharField('采购单号', max_length=64, unique=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name='purchase_orders', verbose_name='供应商')
    order_date = models.DateField('采购日期', default=date.today)
    expected_date = models.DateField('预计到货日期', null=True, blank=True)
    due_date = models.DateField('约定付款日期', null=True, blank=True)
    terms = models.CharField('付款条件', max_length=200, blank=True)
    invoice_required = models.BooleanField('需要发票', default=True)
    operator_name = models.CharField('经办人', max_length=100)
    note = models.TextField('备注', blank=True)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    status = models.CharField('审批状态', choices=PurchaseStatus.choices, max_length=12, default=PurchaseStatus.DRAFT)
    revision = models.PositiveIntegerField(default=1)
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='+', verbose_name='待签核人')
    request_key = models.UUIDField(default=uuid4, unique=True, editable=False)
    issue_request = models.ForeignKey(IssuePurchaseRequest, on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='purchase_orders', verbose_name='来源领料需求')
    issue_group = models.PositiveIntegerField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ['-order_date', '-id']
        verbose_name = '物料采购单'
        constraints = [models.UniqueConstraint(fields=('issue_request', 'issue_group'),
                                               name='inventory_one_purchase_per_issue_group')]

    def __str__(self):
        return self.order_no


class PurchaseLine(models.Model):
    order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='lines')
    item = models.ForeignKey(Item, on_delete=models.PROTECT, verbose_name='物料')
    spec = models.CharField('规格', max_length=200, blank=True)

    @property
    def material_specification(self):
        return self.spec or self.item.material_specification
    unit = models.CharField('单位', max_length=32, blank=True)
    quantity = models.DecimalField('订购数量', max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal('0.001'))])
    unit_price = models.DecimalField('成交单价', max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal('0.00'))])
    product = models.ForeignKey(Item, on_delete=models.PROTECT, null=True, blank=True, related_name='purchase_uses', verbose_name='产品')
    project = models.ForeignKey('projects.Project', on_delete=models.PROTECT, null=True, blank=True, verbose_name='历史履约档案')
    purpose = models.CharField('用途或事项', max_length=240, blank=True)
    note = models.CharField('备注', max_length=200, blank=True)

    class Meta:
        ordering = ['pk']
        verbose_name = '采购明细'

    def __str__(self):
        return f'{self.item}（{self.quantity} {self.unit}）'

    @property
    def amount(self):
        return (self.quantity * self.unit_price).quantize(Decimal('0.01'))


class PurchaseDecision(models.Model):
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name='decisions')
    status = models.CharField('操作结果', choices=PurchaseStatus.choices, max_length=12)
    revision = models.PositiveIntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField('意见', max_length=240, blank=True)

    class Meta:
        verbose_name = '采购签字记录'
        ordering = ['-pk']


class PurchaseMovement(models.Model):
    class Kind(models.TextChoices):
        RECEIVE = 'receive', '采购入库'
        INTERNAL = 'internal', '仓库领料出库'
        SALE = 'sale', '仓库销售出库'
        DIRECT = 'direct', '供应商直发'

    class State(models.TextChoices):
        PENDING = 'pending', '待业务确认'
        POSTED = 'posted', '已确认'
        VOID = 'void', '已冲销 / 撤回'

    line = models.ForeignKey(PurchaseLine, on_delete=models.PROTECT, related_name='movements')
    kind = models.CharField(choices=Kind.choices, max_length=12)
    state = models.CharField(choices=State.choices, max_length=12, default=State.PENDING)
    quantity = models.DecimalField(max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal('0.001'))])
    event_date = models.DateField('实际日期')
    source_reference = models.CharField('送货单号 / 运单号', max_length=64, blank=True)
    warehouse = models.CharField('仓库 / 库位备注', max_length=120, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True, verbose_name='客户')
    customer_order = models.ForeignKey(CustomerOrder, on_delete=models.PROTECT, null=True, blank=True, verbose_name='客户订单')
    batch = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='warehouse_issues')
    stock_left = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    inbound = models.OneToOneField(InboundOrder, on_delete=models.PROTECT, null=True, blank=True, related_name='purchase_movement')
    outbound = models.OneToOneField(OutboundOrder, on_delete=models.PROTECT, null=True, blank=True, related_name='purchase_movement')
    document_no = models.CharField(max_length=64, blank=True)
    sale_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    signed_at = models.DateTimeField('客户签收时间', null=True, blank=True)
    signed_by = models.CharField('客户签收人', max_length=100, blank=True)
    note = models.CharField('备注', max_length=200, blank=True)
    void_reason = models.CharField('冲销原因', max_length=200, blank=True)
    request_key = models.UUIDField(default=uuid4, unique=True, editable=False)
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='+', verbose_name='待签核人')
    approval_note = models.CharField('签核意见', max_length=200, blank=True)

    class Meta:
        verbose_name = '采购履约记录'
        ordering = ['-pk']
        indexes = [models.Index(fields=['kind', 'state', 'line'])]
        constraints = [models.CheckConstraint(check=models.Q(stock_left__gte=0), name='purchase_batch_stock_nonnegative')]


def purchase_attachment_path(instance, filename):
    return f'purchase/{instance.order_id}/{uuid4().hex}'


class SupplierDeliveryData(models.Model):
    """Supplier document facts, independent of purchasing and inventory valuation."""
    class Gift(models.TextChoices):
        STANDARD = 'standard', '正常'
        GIFT = 'gift', '赠品'

    receipt_line = models.OneToOneField(InboundLine, null=True, blank=True, on_delete=models.CASCADE,
                                        related_name='supplier_delivery_data')
    direct_movement = models.OneToOneField(PurchaseMovement, null=True, blank=True, on_delete=models.CASCADE,
                                           related_name='supplier_delivery_data')
    is_gift = models.CharField('是否赠品', max_length=12, choices=Gift.choices, blank=True)
    legacy_code = models.CharField('旧物料编码', max_length=80, blank=True)
    delivered_at = models.DateTimeField('供应商实际送货时间', null=True, blank=True)
    unit_price = models.DecimalField('供应商送货单价', max_digits=16, decimal_places=6, null=True, blank=True,
                                     validators=[MinValueValidator(Decimal('0'))])
    tax_included_price = models.DecimalField('含税单价', max_digits=16, decimal_places=6, null=True, blank=True,
                                              validators=[MinValueValidator(Decimal('0'))])
    tax_rate = models.DecimalField('税率（%）', max_digits=5, decimal_places=2, null=True, blank=True,
                                   validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('100'))])
    specification = models.CharField('物料规格（供应商单据）', max_length=500, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(
            check=(models.Q(receipt_line__isnull=False, direct_movement__isnull=True) |
                   models.Q(receipt_line__isnull=True, direct_movement__isnull=False)), name='supplier_delivery_one_source')]


class MonthlyPurchaseStatement(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', '供应商提交附件'
        BUYER = 'buyer', '待采购员确认'
        SUPERVISOR = 'supervisor', '待采购主管确认'
        FINANCE = 'finance', '待财务确认'
        CONFIRMED = 'confirmed', '财务已确认'
        RETURNED = 'returned', '退回待复核'

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT)
    month = models.DateField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name='+')
    supervisor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name='+')
    finance = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name='+')
    attachment = models.FileField(upload_to='purchase-monthly/%Y/%m/', max_length=500, blank=True, storage=FinancePrivateStorage())
    attachment_name = models.CharField(max_length=255, blank=True)
    supplier_amount = models.DecimalField(max_digits=20, decimal_places=2, null=True)
    supplier_note = models.CharField(max_length=500, blank=True)
    payable = models.DecimalField(max_digits=20, decimal_places=2, null=True)
    payable_reason = models.CharField(max_length=500, blank=True)
    terms = models.CharField(max_length=500, blank=True)
    snapshot = models.JSONField(default=list, blank=True)
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('supplier', 'month'), name='purchase_month_one_per_supplier')]
        indexes = [models.Index(fields=('month', 'status'), name='purchase_month_status_idx')]


class MonthlyPurchaseClaim(models.Model):
    statement = models.ForeignKey(MonthlyPurchaseStatement, on_delete=models.CASCADE, related_name='claims')
    source_key = models.CharField(max_length=48, unique=True)


class MonthlyPurchaseAction(models.Model):
    statement = models.ForeignKey(MonthlyPurchaseStatement, on_delete=models.PROTECT, related_name='actions')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    action = models.CharField(max_length=16)
    note = models.CharField(max_length=500, blank=True)
    evidence = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PurchaseEvidence(models.Model):
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name='evidence')
    movement = models.ForeignKey(PurchaseMovement, on_delete=models.PROTECT, null=True, blank=True, related_name='evidence')
    file = models.FileField(upload_to=purchase_attachment_path, storage=FinancePrivateStorage(), max_length=500)
    original_name = models.CharField(max_length=255)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '采购凭证'


class TablePreference(models.Model):
    """Factory pricing policy; never changes prices on posted documents."""
    cost_policy = models.CharField('估算成本优先来源', max_length=24,
        choices=[('inventory_first', '库存计价优先'), ('reference_first', '物料参考价优先')],
        default='inventory_first')
    warning_percent = models.DecimalField('价差提醒阈值（%）', max_digits=7,
        decimal_places=2, default=Decimal('30.00'),
        validators=[MinValueValidator(Decimal('0.01'))])
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = '价格与表格设置'
        verbose_name_plural = verbose_name


class TableOperationAudit(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.CharField('操作账号', max_length=150)
    table = models.CharField('数据表', max_length=48)
    action = models.CharField('操作', max_length=32)
    count = models.PositiveIntegerField('影响条数', default=0)
    object_type = models.CharField('对象类型', max_length=160, blank=True, default='')
    object_id = models.CharField('对象编号', max_length=80, blank=True, default='')
    object_label = models.CharField('对象名称', max_length=500, blank=True, default='')
    method = models.CharField('请求方式', max_length=10, blank=True, default='')
    path = models.CharField('请求路径', max_length=500, blank=True, default='')
    changes = models.JSONField('字段变更', default=dict)
    submitted = models.JSONField('提交内容', default=dict)
    details = models.JSONField('操作详情', default=dict)

    class Meta:
        ordering = ['-id']


class TableAttachment(models.Model):
    """Private per-record attachments, served only after table/object ACL checks."""
    table = models.CharField(max_length=48)
    object_id = models.PositiveBigIntegerField()
    file = models.FileField(upload_to='business/%Y/%m/', max_length=500,
                           storage=FinancePrivateStorage())
    original_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['table', 'object_id'])]


class PlanningLine(models.Model):
    """Plan-only materials/tasks, explicitly separated from posted stock usage."""
    project = models.ForeignKey('projects.Project', null=True, blank=True,
                               on_delete=models.CASCADE, related_name='plan_lines')
    product = models.ForeignKey(Item, null=True, blank=True,
                               on_delete=models.CASCADE, related_name='plan_lines')
    customer_order = models.ForeignKey(CustomerOrder, null=True, blank=True,
                                      on_delete=models.CASCADE, related_name='plan_lines')
    line_type = models.CharField('类型', max_length=12,
        choices=[('material', '计划物料'), ('task', '事项')], default='material')
    item = models.ForeignKey(Item, null=True, blank=True, on_delete=models.PROTECT,
                             related_name='planned_uses', verbose_name='物料')
    title = models.CharField('事项/摘要', max_length=240, blank=True)
    quantity = models.DecimalField('数量', max_digits=14, decimal_places=3,
        null=True, blank=True, validators=[MinValueValidator(Decimal('0.001'))])
    unit_price = models.DecimalField('估算单价', max_digits=12, decimal_places=2,
        null=True, blank=True, validators=[MinValueValidator(Decimal('0.00'))])
    date = models.DateField('日期', default=date.today)
    operator_name = models.CharField('经办人', max_length=100, blank=True)
    remark = models.TextField('备注', blank=True)

    def clean(self):
        from django.core.exceptions import ValidationError
        if sum(bool(x) for x in [self.project_id, self.product_id, self.customer_order_id]) != 1:
            raise ValidationError('计划行必须且只能属于一份产品或订单档案')
        if self.line_type == 'material' and (not self.item_id or not self.quantity):
            raise ValidationError('计划物料必须选择物料并填写大于零的数量')
        if self.line_type == 'task':
            if not self.title.strip():
                raise ValidationError({'title': '请填写事项摘要'})
            if self.item_id or self.quantity is not None or self.unit_price is not None:
                raise ValidationError('事项不参与库存或金额统计，请清空物料、数量和单价')

    class Meta:
        ordering = ['id']
        constraints = [models.CheckConstraint(
            check=(models.Q(project__isnull=False, product__isnull=True, customer_order__isnull=True) |
                   models.Q(project__isnull=True, product__isnull=False, customer_order__isnull=True) |
                   models.Q(project__isnull=True, product__isnull=True, customer_order__isnull=False)),
            name='plan_exactly_one_parent')]


class CompletionStage(models.TextChoices):
    NEED_PURCHASE = 'need_purchase', '需要采购补料'
    ORDERED = 'ordered', '已下采购单'
    STOCK_READY = 'stock_ready', '物料已到位 / 备料完成'
    SCHEDULED = 'scheduled', '已安排生产'
    PRODUCED = 'produced', '生产已完成'
    TESTED = 'tested', '工程已测试通过'
    TEST_REPORT = 'test_report', '测试报告已归档'
    BUSINESS_RECEIVED = 'business_received', '业务部已接收成品'
    DELIVERY_READY = 'delivery_ready', '送货单已备妥'
    CUSTOMER_SIGNED = 'customer_signed', '客户已回签送货单'


class ProductCompletionPlan(models.Model):
    class Purpose(models.TextChoices):
        SAMPLE = 'sample', '打样 / 送样'
        FORMAL = 'formal', '正式交货'

    product = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='completion_plans', verbose_name='产品')
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='completion_plans', verbose_name='客户')
    order = models.ForeignKey(CustomerOrder, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='completion_plans', verbose_name='客户订单')
    delivery = models.ForeignKey(OutboundOrder, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='completion_plans', verbose_name='送货单')
    purpose = models.CharField('用途', max_length=12, choices=Purpose.choices, default=Purpose.FORMAL)
    quantity = models.DecimalField('计划数量', max_digits=12, decimal_places=3,
                                   validators=[MinValueValidator(Decimal('0.001'))])
    due_date = models.DateField('客户交期')
    batch_name = models.CharField('批次 / 计划名称', max_length=100)
    note = models.TextField('交付要求 / 备注', blank=True, max_length=2000)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                    related_name='+', verbose_name='创建人')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('修改时间', auto_now=True)
    cancelled = models.BooleanField('已取消', default=False)

    class Meta:
        verbose_name = '产品完成计划'
        ordering = ['cancelled', 'due_date', '-pk']
        indexes = [models.Index(fields=['product', 'cancelled', 'due_date'])]
        constraints = [models.CheckConstraint(check=models.Q(quantity__gt=0), name='completion_plan_positive_qty')]

    def __str__(self):
        return self.batch_name


class ProductCompletionCheck(models.Model):
    plan = models.ForeignKey(ProductCompletionPlan, on_delete=models.CASCADE, related_name='checks')
    stage = models.CharField('节点', max_length=24, choices=CompletionStage.choices)
    checked = models.BooleanField('已勾选', default=False)
    event_date = models.DateField('确认日期', null=True, blank=True)
    note = models.TextField('备注', blank=True, max_length=1000)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    updated_at = models.DateTimeField('修改时间', auto_now=True)

    class Meta:
        verbose_name = '完成计划节点'
        constraints = [models.UniqueConstraint(fields=['plan', 'stage'], name='completion_plan_unique_stage')]

    def __str__(self):
        return f'{self.plan} / {self.get_stage_display()}'


def completion_attachment_path(instance, filename):
    return f'{instance.checkpoint.plan_id}/{uuid4().hex}'


class ProductCompletionAttachment(models.Model):
    checkpoint = models.ForeignKey(ProductCompletionCheck, on_delete=models.PROTECT, related_name='files')
    file = models.FileField(upload_to=completion_attachment_path, storage=ProductPlanStorage())
    original_name = models.CharField('文件名', max_length=255)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    created_at = models.DateTimeField('上传时间', auto_now_add=True)

    class Meta:
        verbose_name = '完成计划附件'
        ordering = ['pk']

    def __str__(self):
        return self.original_name


def test_report_path(instance, filename):
    return f'test-requests/{uuid4().hex}'


class EngineeringTestRequest(models.Model):
    class Department(models.TextChoices):
        PRODUCTION = 'production', '生产部'
        PROCUREMENT = 'procurement', '采购部'

    class Status(models.TextChoices):
        PENDING = 'pending', '待受理'
        TESTING = 'testing', '测试中'
        COMPLETED = 'completed', '已出报告'
        RETURNED = 'returned', '已退回'
        CANCELLED = 'cancelled', '已撤回'

    class Result(models.TextChoices):
        PASS = 'pass', '通过'
        FAIL = 'fail', '不通过'

    idempotency_key = models.UUIDField(default=uuid4, unique=True, editable=False)
    department = models.CharField('申请部门', max_length=12, choices=Department.choices)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='engineering_test_requests')
    item_kind = models.CharField('送检类型', max_length=12, choices=ItemKind.choices)
    item_code = models.CharField('送检编码', max_length=80)
    item_name = models.CharField('送检名称', max_length=200)
    item_model = models.CharField('型号', max_length=200, blank=True)

    @property
    def material_specification(self):
        if self.item_model and self.item_model != self.item.model_no:
            return self.item_model
        return self.item.material_specification
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, null=True, blank=True, verbose_name='供应商')
    batch = models.CharField('样品 / 批次编号', max_length=120, blank=True)
    due_date = models.DateField('期望完成日期', null=True, blank=True)
    requirements = models.TextField('测试项目、要求及判定标准', max_length=5000)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    applicant_name = models.CharField('申请人', max_length=150)
    submitted_at = models.DateTimeField('申请时间', auto_now_add=True)
    status = models.CharField('状态', max_length=12, choices=Status.choices, default=Status.PENDING)
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    accepted_at = models.DateTimeField('受理时间', null=True, blank=True)
    returned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    returned_at = models.DateTimeField('退回时间', null=True, blank=True)
    return_reason = models.CharField('退回原因', max_length=500, blank=True)
    result = models.CharField('测试结论', max_length=8, choices=Result.choices, blank=True)
    result_note = models.TextField('结论说明', max_length=5000, blank=True)
    report = models.FileField(upload_to=test_report_path, storage=ProductPlanStorage(), blank=True)
    report_name = models.CharField('报告文件名', max_length=255, blank=True)
    reported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    reported_at = models.DateTimeField('报告时间', null=True, blank=True)

    class Meta:
        verbose_name = '工程送检申请'
        ordering = ['-pk']
        indexes = [models.Index(fields=['department', 'status', '-id'], name='jbr_test_dept_status_idx')]
        constraints = [
            models.CheckConstraint(check=models.Q(department='production') | models.Q(
                department='procurement', item_kind='purchased', supplier__isnull=False), name='jbr_test_procurement_raw'),
            models.CheckConstraint(check=~models.Q(status='completed') | (
                models.Q(result__in=('pass', 'fail'), reported_at__isnull=False) & ~models.Q(report='')
                & ~models.Q(report_name='') & ~models.Q(result_note='')), name='jbr_test_completed_report'),
        ]

    @property
    def number(self):
        return f'TST-{self.pk:06d}'

    @property
    def report_label(self):
        return '材料承认报告' if self.department == self.Department.PROCUREMENT else '测试报告'

    def __str__(self):
        return f'{self.number} · {self.item_name}'


@receiver(pre_save, sender=ItemPriceHistory)
def record_previous_price(sender, instance, **kwargs):
    if instance.pk:
        return
    previous = ItemPriceHistory.objects.filter(item_id=instance.item_id).order_by('-id').first()
    if instance.previous_price is None and previous:
        instance.previous_price = previous.unit_price
    if instance.inbound_line_id:
        instance.source_no = instance.inbound_line.order.order_no


class ScheduleStatus(models.TextChoices):
    PENDING = 'pending', '待生产'
    RUNNING = 'running', '生产中'
    COMPLETED = 'completed', '已完工待入库'
    STOCKED = 'stocked', '已入成品仓'
    CANCELLED = 'cancelled', '已取消'


class ProductionSchedule(models.Model):
    order_no = models.CharField('排单号', max_length=64, unique=True)
    customer_order = models.ForeignKey(CustomerOrder, on_delete=models.PROTECT, related_name='production_schedules')
    product = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='production_schedules')
    quantity = models.DecimalField('排产数量', max_digits=16, decimal_places=3)
    status = models.CharField('生产状态', max_length=12, choices=ScheduleStatus.choices, default=ScheduleStatus.PENDING)
    due_date = models.DateField('要求完工日期')
    delivery_date = models.DateField('要求交货日期')
    sales_owner = models.CharField('业务负责人', max_length=100)
    production_owner = models.CharField('生产负责人', max_length=100, blank=True)
    outsourced = models.BooleanField('有外协', default=False)
    contractor = models.CharField('外协单位', max_length=200, blank=True)
    note = models.TextField('生产要求 / 备注', blank=True, max_length=4000)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    material_issue = models.OneToOneField(OutboundOrder, on_delete=models.PROTECT, null=True, blank=True,
                                         related_name='production_schedule')

    class Meta:
        verbose_name = '生产排单'
        ordering = ['due_date', '-id']
        constraints = [
            models.CheckConstraint(check=models.Q(quantity__gt=0), name='production_schedule_positive_qty'),
            models.UniqueConstraint(fields=['customer_order', 'product'], condition=~models.Q(status='cancelled'),
                                    name='production_schedule_active_order_product'),
        ]

    def __str__(self):
        return self.order_no


class ProductionMaterial(models.Model):
    schedule = models.ForeignKey(ProductionSchedule, on_delete=models.PROTECT, related_name='materials')
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='production_materials')
    code = models.CharField(max_length=64)
    name = models.CharField(max_length=200)
    model_no = models.CharField(max_length=200, blank=True)
    unit = models.CharField(max_length=16)
    per_unit = models.DecimalField(max_digits=12, decimal_places=3)
    quantity = models.DecimalField(max_digits=16, decimal_places=3)
    estimated_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    price_source = models.CharField(max_length=80, blank=True)
    price_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ['id']
        constraints = [models.UniqueConstraint(fields=['schedule', 'item'], name='production_material_schedule_item')]


class FinishedBatch(models.Model):
    batch_no = models.CharField('成品批次号', max_length=64, unique=True)
    schedule = models.OneToOneField(ProductionSchedule, on_delete=models.PROTECT, related_name='finished_batch')
    assembly = models.OneToOneField(AssemblyOrder, on_delete=models.SET_NULL, null=True, related_name='finished_batch')
    product = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='finished_batches')
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='finished_batches')
    product_name = models.CharField(max_length=200)
    product_code = models.CharField(max_length=64)
    model_no = models.CharField(max_length=200, blank=True)
    unit = models.CharField(max_length=16)
    spec = models.TextField(blank=True)
    quantity = models.DecimalField('入库数量', max_digits=16, decimal_places=3)
    remaining = models.DecimalField('在库数量', max_digits=16, decimal_places=3)
    production_date = models.DateField('生产日期')
    delivery_date = models.DateField('交货日期')
    sales_owner = models.CharField('业务负责人', max_length=100)
    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    received_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name = '成品仓库批次'
        ordering = ['-received_at', '-id']
        indexes = [models.Index(fields=['product', 'voided_at'], name='finished_batch_stock_idx')]
        constraints = [models.CheckConstraint(check=models.Q(remaining__gte=0, remaining__lte=F('quantity')),
                                               name='finished_batch_valid_balance')]

    @property
    def material_specification(self):
        size = self.product.size_spec if self.model_no == self.product.model_no else ''
        return format_material_specification(self.model_no, size, self.spec)

    def __str__(self):
        return self.batch_no


class FinishedAllocation(models.Model):
    batch = models.ForeignKey(FinishedBatch, on_delete=models.PROTECT, related_name='allocations')
    outbound = models.ForeignKey(OutboundOrder, on_delete=models.CASCADE, related_name='finished_allocations')
    quantity = models.DecimalField(max_digits=16, decimal_places=3)

    class Meta:
        constraints = [
            models.CheckConstraint(check=models.Q(quantity__gt=0), name='finished_allocation_positive_qty'),
            models.UniqueConstraint(fields=['batch', 'outbound'], name='finished_allocation_batch_delivery'),
        ]


class FinishedSampleRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', '待审核'
        APPROVED = 'approved', '待仓库发放'
        ISSUED = 'issued', '已领用'
        REJECTED = 'rejected', '已驳回'
        CANCELLED = 'cancelled', '已撤回'
        RETURNED = 'returned', '已归还'

    key = models.UUIDField(unique=True, editable=False)
    department = models.CharField(max_length=24)
    applicant = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    product = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='sample_requests')
    product_label = models.CharField(max_length=470)
    unit = models.CharField(max_length=16)
    quantity = models.DecimalField(max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal('0.001'))])
    purpose = models.TextField()
    needed_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    submitted_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+', null=True)
    reviewed_at = models.DateTimeField(null=True)
    review_note = models.CharField(max_length=500, blank=True)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+', null=True)
    issued_at = models.DateTimeField(null=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+', null=True)
    closed_at = models.DateTimeField(null=True)
    close_note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ('-id',)
        constraints = [models.CheckConstraint(check=models.Q(quantity__gt=0), name='finished_sample_positive_qty')]

    @property
    def number(self):
        return f'YP-{self.pk}'


class OutboundApproval(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', '待签核'
        APPROVED = 'approved', '已签核并出库'
        RETURNED = 'returned', '已退回'
        CANCELLED = 'cancelled', '已撤回'

    key = models.UUIDField(unique=True, editable=False)
    kind = models.CharField(max_length=16, choices=[('deliveries', '送货 / 出货'), ('issues', '领料出库')])
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    payload = models.JSONField()
    opinion = models.CharField(max_length=2000, blank=True)
    result = models.ForeignKey(OutboundOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    result_no = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = '出库单签核'
        ordering = ['-pk']
        constraints = [models.CheckConstraint(check=~models.Q(requester=models.F('approver')),
                                               name='outbound_approval_distinct_users')]
