from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.signals import post_delete
from django.db import transaction
from django.dispatch import receiver
from .storage import FinancePrivateStorage


class EntryKind(models.TextChoices):
    OPENING = 'opening', '期初余额'
    INCOME = 'income', '收入'
    EXPENSE = 'expense', '支出'


class FinanceAccount(models.Model):
    name = models.CharField('账户名称', max_length=100, unique=True)
    account_type = models.CharField('账户类型', max_length=32, blank=True, default='')
    is_active = models.BooleanField('启用', default=True)
    note = models.CharField('备注', max_length=200, blank=True, default='')

    class Meta:
        ordering = ['name']
        verbose_name = '财务账户'
        verbose_name_plural = '财务账户'

    def __str__(self):
        return self.name


class FinanceEntry(models.Model):
    date = models.DateField('日期')
    voucher_no = models.CharField('凭证编号', max_length=64, blank=True, default='')
    kind = models.CharField('类型', max_length=12, choices=EntryKind.choices)
    summary = models.CharField('摘要', max_length=240)
    amount = models.DecimalField('金额（元）', max_digits=14, decimal_places=2,
                                 validators=[MinValueValidator(Decimal('0.01'))])
    account = models.ForeignKey(FinanceAccount, on_delete=models.PROTECT,
                                null=True, blank=True, related_name='entries',
                                verbose_name='账户')
    purpose = models.CharField('用途', max_length=240, blank=True, default='')
    project = models.CharField('项目', max_length=240, blank=True, default='')
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                 related_name='finance_entries', verbose_name='录入账号')
    operator_name = models.CharField('经办人', max_length=100, default='')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        ordering = ['date', 'id']
        verbose_name = '财务收支记录'
        verbose_name_plural = '财务收支记录'

    def __str__(self):
        return f'{self.date} {self.get_kind_display()} {self.summary}'

    @property
    def balance_delta(self):
        if self.kind == EntryKind.INCOME or self.kind == EntryKind.OPENING:
            return self.amount
        return -self.amount


def finance_attachment_path(instance, filename):
    return f'attachments/{instance.entry_id}/{Path(filename).name}'


class FinanceAttachment(models.Model):
    entry = models.ForeignKey(FinanceEntry, on_delete=models.CASCADE,
                              related_name='attachments', verbose_name='收支记录')
    file = models.FileField('附件', upload_to=finance_attachment_path,
                            storage=FinancePrivateStorage(), max_length=500)
    original_name = models.CharField('原文件名', max_length=255)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                    null=True, blank=True, verbose_name='上传人')
    uploaded_at = models.DateTimeField('上传时间', auto_now_add=True)

    class Meta:
        ordering = ['uploaded_at', 'id']
        verbose_name = '财务附件'
        verbose_name_plural = '财务附件'


@receiver(post_delete, sender=FinanceAttachment)
def delete_finance_attachment_file(sender, instance, **kwargs):
    if instance.file:
        storage, name = instance.file.storage, instance.file.name
        transaction.on_commit(lambda: storage.delete(name))
