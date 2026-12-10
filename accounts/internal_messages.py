"""Transactional site-local messaging; documents keep their own permissions."""
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q

from .departments import departments_for_user, normalize_department
from .models import InternalDecision, InternalDelivery, InternalDepartmentRead, InternalMessage, InternalMessageKind


UNHANDLED_MESSAGE = Q(message__decision='', handled=False)
DEPARTMENT_SIGN = Q(message__decision=InternalDecision.PENDING)
DEPARTMENT_PENDING = UNHANDLED_MESSAGE | DEPARTMENT_SIGN
APPROVAL_KINDS = (InternalMessageKind.REQUEST, InternalMessageKind.WORKFLOW)


def personal_deliveries(user):
    rows = InternalDelivery.objects.filter(recipient=user)
    return rows if user.can_manage_users() else rows.exclude(message__source_kind='registration')


def personal_messages(user):
    direct = personal_deliveries(user).values('message_id')
    rows = InternalMessage.objects.filter(Q(sender=user) | Q(pk__in=direct))
    return rows if user.can_manage_users() else rows.exclude(source_kind='registration')


def department_deliveries(user):
    rows = InternalDelivery.objects.filter(department__in=departments_for_user(user))
    if not user.can_manage_users():
        rows = rows.exclude(message__source_kind='registration')
    # A department copy of a private approval follows the same visibility rules
    # as the linked document. This applies to lists, alerts, search and downloads.
    if not user.is_finance_role:
        rows = rows.exclude(message__source_kind='finance')
    from inventory.purchase_services import purchase_read
    if not (purchase_read(user) or user.can_view_sales_amount()):
        from inventory.models import PurchaseMovement
        private_delivery_ids = PurchaseMovement.objects.exclude(outbound_id=None).values('outbound_id')
        rows = rows.exclude(message__source_kind='delivery', message__source_id__in=private_delivery_ids,
                            message__kind__in=(InternalMessageKind.REQUEST, InternalMessageKind.RESULT))
    return rows


def department_read_status(user):
    return Exists(InternalDepartmentRead.objects.filter(user=user, delivery_id=OuterRef('pk')))


def department_message_counts(user):
    rows = department_deliveries(user).order_by().values('department').annotate(
        total=Count('pk'),
        unhandled=Count('pk', filter=UNHANDLED_MESSAGE),
        sign=Count('pk', filter=DEPARTMENT_SIGN),
        pending=Count('pk', filter=DEPARTMENT_PENDING),
    )
    return {row['department']: {key: row[key] for key in ('total', 'unhandled', 'sign', 'pending')} for row in rows}


def personal_sign_filter(user):
    return DEPARTMENT_SIGN & (
        Q(message__signer=user, message__kind=InternalMessageKind.REQUEST) |
        Q(message__kind=InternalMessageKind.WORKFLOW))


def personal_message_counts(user):
    signer_work = personal_sign_filter(user)
    return personal_deliveries(user).aggregate(
        total=Count('pk'),
        unread=Count('pk', filter=Q(read_at__isnull=True)),
        unhandled=Count('pk', filter=UNHANDLED_MESSAGE),
        pending=Count('pk', filter=UNHANDLED_MESSAGE | signer_work),
        sign=Count('pk', filter=signer_work),
    )


def approval_department(signer):
    if not signer or not signer.is_active:
        return None
    if signer.is_admin_role:
        # Administrators can open every board, but belong to their assigned department.
        return normalize_department(signer.department)
    return next(iter(departments_for_user(signer)), None)


@transaction.atomic
def publish(*, key, title, body='', sender=None, kind=InternalMessageKind.NOTICE,
            users=(), departments=(), signer=None, decision='', source=('', None), reference=None, on_create=None,
            important=False):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        return None
    message, created = InternalMessage.objects.get_or_create(event_key=key, defaults={
        'title': title[:160], 'body': body, 'sender': sender, 'sender_name': sender.username if sender else '系统',
        'kind': kind, 'important': important, 'signer': signer, 'signer_name': signer.username if signer else '', 'decision': decision,
        'source_kind': source[0], 'source_id': source[1], 'reference': reference,
    })
    if created:
        recipients = set(users) - {None}
        department_codes = set(departments)
        if signer:
            recipients.add(signer.pk)
            if kind in APPROVAL_KINDS and decision == InternalDecision.PENDING:
                department = approval_department(signer)
                if department:
                    department_codes.add(department)
        targets = [InternalDelivery(message=message, recipient_id=pk) for pk in sorted(recipients)]
        targets.extend(InternalDelivery(message=message, department=code) for code in sorted(department_codes))
        InternalDelivery.objects.bulk_create(targets)
        if on_create is not None:
            on_create(message)
    return message
