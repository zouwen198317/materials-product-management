from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Exists, OuterRef, Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_safe

from .internal_messages import department_deliveries, department_message_counts, personal_message_counts
from .models import InternalAlertPopup, InternalDecision as Decision, InternalDelivery, InternalMessage, InternalMessageKind as Kind


def alerts_for(user):
    direct = InternalDelivery.objects.filter(recipient=user, message_id=OuterRef('pk'))
    depart = department_deliveries(user).filter(message_id=OuterRef('pk'), handled=False)
    pending = Q(kind__in=[Kind.REQUEST, Kind.WORKFLOW], decision=Decision.PENDING, signer=user)
    important = pending | (Q(kind=Kind.WORKFLOW) & ~Q(decision__in=[Decision.APPROVED, Decision.RETURNED, Decision.CANCELLED])) | Q(important=True)
    rows = (InternalMessage.objects.exclude(sender=user)
            .annotate(direct=Exists(direct), unread=Exists(direct.filter(read_at=None)),
                      department=depart.order_by('department').values('department')[:1],
                      popup_seen=Exists(InternalAlertPopup.objects.filter(user=user, message_id=OuterRef('pk'))))
            .annotate(needs_popup=important)
            .filter(Q(unread=True) | Q(department__isnull=False) | (Q(direct=True) & pending))
            .filter(Q(created_at__gte=timezone.now() - timedelta(days=7)) | pending)
            .exclude(Q(kind=Kind.REQUEST) & ~Q(decision=Decision.PENDING)))
    return rows if user.can_manage_users() else rows.exclude(source_kind='registration')


def entry(message):
    route = (reverse('internal_detail', args=[message.pk]) if message.direct else
             reverse('department_message_detail', args=[message.department, message.pk]))
    return {'id': message.pk, 'title': message.title, 'kind': message.get_kind_display(),
            'important': message.needs_popup, 'url': route}


@login_required
@never_cache
@ensure_csrf_cookie
@require_safe
def feed(request):
    rows = alerts_for(request.user)
    popup = rows.filter(needs_popup=True, popup_seen=False).order_by('pk').first()
    personal = personal_message_counts(request.user)
    departments = department_message_counts(request.user)
    return JsonResponse({'notices': [entry(message) for message in rows.order_by('-pk')[:30]],
                         'popup': popup.pk if popup else None,
                         'message_counts': {'personal': personal, 'departments': departments},
                         'pending_counts': {'personal': personal['pending'],
                                            'departments': {code: counts['pending'] for code, counts in departments.items()
                                                            if counts['pending']}}})


@login_required
@never_cache
@require_POST
def claim(request, pk):
    message = alerts_for(request.user).filter(pk=pk, needs_popup=True).first()
    if not message:
        return JsonResponse({'message': None})
    _, created = InternalAlertPopup.objects.get_or_create(user=request.user, message=message)
    return JsonResponse({'message': entry(message) if created else None})
