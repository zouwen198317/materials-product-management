from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.internal_messages import APPROVAL_KINDS, approval_department
from accounts.models import InternalDecision, InternalDelivery, InternalMessage


class Command(BaseCommand):
    help = '为已有的待签核消息补发签核人所属部门的信息。'

    @transaction.atomic
    def handle(self, *args, **options):
        if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
            raise CommandError('此命令仅用于物料和产品管理系统。')

        pending = InternalMessage.objects.filter(
            kind__in=APPROVAL_KINDS, decision=InternalDecision.PENDING, signer__is_active=True,
        ).select_related('signer').order_by('pk')

        added = 0
        for message in pending.iterator():
            department = approval_department(message.signer)
            if department:
                _, created = InternalDelivery.objects.get_or_create(message=message, department=department)
                added += created

        self.stdout.write(f'已补发 {added} 条部门签核消息。')
