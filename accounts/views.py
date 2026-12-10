"""用户管理、注册、修改密码"""
import secrets
import string

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.views import LoginView, LogoutView
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_http_methods
from django.views.decorators.debug import sensitive_post_parameters

from .forms import (DEPARTMENT_CHOICES, AppAuthenticationForm, ColumnZeroForm, ManagedAccountForm,
                    PermissionGrantForm, ProfileForm, RegisterForm, RegistrationReviewForm, SystemResetForm)
from .departments import DEPARTMENT_LABELS
from .internal_messages import publish
from .models import (InternalDecision, InternalMessage, InternalMessageKind, PermissionGrant,
                     Position, RegistrationStatus, Role, SystemResetAudit, User)

ROLE_CHOICES = Role.choices
POSITION_CHOICES = Position.choices

# Only explicitly reviewed numeric columns are available. Stock-affecting
# quantities and denormalized totals are intentionally excluded.
COLUMN_ZERO_TARGETS = {
    'inventory.Item.purchase_price': ('inventory', 'Item', 'purchase_price', '物料档案', '当前采购单价'),
    'inventory.InboundLine.unit_price': ('inventory', 'InboundLine', 'unit_price', '入库明细', '采购单价'),
    'inventory.OutboundLine.unit_price': ('inventory', 'OutboundLine', 'unit_price', '出库明细', '出库单价'),
    'inventory.ItemPriceHistory.unit_price': ('inventory', 'ItemPriceHistory', 'unit_price', '物料单价历史', '历史单价'),
    'inventory.AssemblyOrder.unit_cost': ('inventory', 'AssemblyOrder', 'unit_cost', '组装单', '单位成本'),
    'inventory.Receipt.amount': ('inventory', 'Receipt', 'amount', '客户收款记录', '收款金额'),
    'inventory.SupplierPayment.amount': ('inventory', 'SupplierPayment', 'amount', '供应商付款记录', '付款金额'),
    'projects.Project.contract_amount': ('projects', 'Project', 'contract_amount', '项目档案', '合同金额'),
    'projects.Project.paid_amount': ('projects', 'Project', 'paid_amount', '项目档案', '已收金额'),
    'projects.ProjectInvoice.amount': ('projects', 'ProjectInvoice', 'amount', '项目开票记录', '开票金额'),
    'finance.FinanceEntry.amount': ('finance', 'FinanceEntry', 'amount', '财务记录', '收支金额'),
}


def _business_models_in_delete_order(business_apps):
    """Order business tables so every referencing table is deleted first."""
    models = [
        model for model in apps.get_models()
        if model._meta.app_label in business_apps
        and not model._meta.proxy
        and model._meta.managed
    ]
    model_set = set(models)
    dependencies = {model: set() for model in models}
    dependents = {model: set() for model in models}

    for model in models:
        for field in model._meta.concrete_fields:
            related_model = getattr(getattr(field, 'remote_field', None), 'model', None)
            if related_model in model_set and related_model is not model:
                dependencies[model].add(related_model)
                dependents[related_model].add(model)

    ready = [model for model in models if not dependencies[model]]
    ordered = []
    while ready:
        model = ready.pop()
        ordered.append(model)
        for dependent in dependents[model]:
            dependencies[dependent].discard(model)
            if not dependencies[dependent]:
                ready.append(dependent)

    if len(ordered) != len(models):
        raise RuntimeError('业务表外键存在循环依赖，已取消清理以保护数据。')
    # The topological walk yields referenced (parent) models before their
    # dependents. Raw deletes bypass Django's Collector, so delete in reverse.
    return list(reversed(ordered))


def _clear_apps_and_audit(request, app_labels, operation):
    user = request.user
    using = user._state.db or 'default'
    counts = {}
    files = []
    with transaction.atomic(using=using):
        for model in _business_models_in_delete_order(app_labels):
            queryset = model._base_manager.using(using).all()
            count = queryset.count()
            if count:
                counts[model._meta.label] = count
                for field in model._meta.concrete_fields:
                    if getattr(field, 'stored', False):
                        files.extend(
                            (field.storage, name)
                            for name in queryset.exclude(**{field.name: ''})
                            .values_list(field.name, flat=True) if name
                        )
                queryset._raw_delete(using)

        SystemResetAudit.objects.using(using).create(
            actor_username=user.username,
            actor_name=user.get_full_name().strip() or user.username,
            actor_phone=user.phone,
            national_id_last4='',
            source_ip=request.META.get('REMOTE_ADDR') or None,
            operation=operation,
            deleted_counts=counts,
        )
        transaction.on_commit(
            lambda: [storage.delete(name) for storage, name in files],
            using=using,
        )
    return counts


def _gen_password(length=16):
    """生成一个含字母与数字的随机密码"""
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))


def _admin_only(request):
    if not request.user.can_manage_users():
        messages.error(request, '只有管理员可以管理用户')
        return redirect('/dashboard/')
    return None


def _lock_administrators(actor):
    ids = list(User.active_administrators().select_for_update().order_by('pk').values_list('pk', flat=True))
    if actor.pk not in ids:
        raise PermissionDenied('当前账号已无用户管理权限。')
    return ids


def _set_grants(target, grants):
    for code in PermissionGrant.values:
        setattr(target, code, code in grants)


def _audit_grants(actor, target, previous=()):
    from inventory.table_services import audit
    current = target.permission_grants
    if set(current) != set(previous):
        audit(actor, '用户权限', '更新额外权限', [target.pk], account=target.username,
              before=[PermissionGrant(code).label for code in previous], after=target.permission_grant_labels)


def _parse_role(value):
    valid = {k for k, _ in ROLE_CHOICES}
    return value if value in valid else None


def _parse_position(value):
    valid = {k for k, _ in POSITION_CHOICES}
    return value if value in valid else None


# ======================================================================
# 登录 / 注册
# ======================================================================
class AppLoginView(LoginView):
    """自定义登录页（带注册入口）"""
    template_name = 'accounts/login.html'
    authentication_form = AppAuthenticationForm

    def get_success_url(self):
        if settings.LOGIN_IGNORE_NEXT:
            return settings.LOGIN_REDIRECT_URL
        return super().get_success_url()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['allow_register'] = settings.ALLOW_SELF_REGISTER
        return ctx


class AppLogoutView(LogoutView):
    http_method_names = ['post', 'options']

    def get_success_url(self):
        return reverse('accounts_login')


def _registration_notice_key(user):
    return f'registration-review:{user.pk}'


def _close_registration_notice(user, reviewer, decision, opinion=''):
    notice = InternalMessage.objects.filter(event_key=_registration_notice_key(user),
                                            decision=InternalDecision.PENDING).first()
    if notice:
        now = timezone.now()
        notice.decision, notice.decided_at, notice.opinion = decision, now, opinion
        notice.save(update_fields=['decision', 'decided_at', 'opinion'])
        notice.deliveries.update(handled=True, handled_at=now,
                                 handled_by=reviewer, handled_name=reviewer.username)
        notice.deliveries.filter(recipient=reviewer, read_at__isnull=True).update(read_at=now)


@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('password1', 'password2')
def register(request):
    if request.user.is_authenticated:
        return redirect('workspace_home')
    if not settings.ALLOW_SELF_REGISTER:
        messages.error(request, '管理员已关闭自助注册，请联系管理员开通账号')
        return redirect('accounts_login')

    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    user = form.save()
                    admins = User.active_administrators()
                    publish(key=_registration_notice_key(user), title=f'注册待审核：{user.get_full_name()}',
                            body=f'账号：{user.username}\n用户名：{user.login_name}\n申请部门：{user.department}',
                            users=admins.values_list('pk', flat=True), kind=InternalMessageKind.WORKFLOW,
                            decision=InternalDecision.PENDING, source=('registration', user.pk))
            except IntegrityError:
                form.add_error(None, '提交失败，账号或用户名可能已被占用，请核对后重试。')
            else:
                request._audit_registered_username = user.get_username()
                messages.success(request, '注册申请已提交并通知管理员。审批通过后才能登录。')
                return redirect('accounts_login')
    else:
        form = RegisterForm()
    return render(request, 'accounts/register.html', {'form': form})


@login_required
@require_http_methods(['GET', 'POST'])
def registration_review(request, pk):
    if not request.user.can_manage_users():
        raise PermissionDenied('只有管理员可以审核注册申请。')
    requests = User.objects.filter(registration_status__in=RegistrationStatus.values)
    if request.method == 'POST':
        with transaction.atomic():
            _lock_administrators(request.user)
            target = get_object_or_404(requests.select_for_update(), pk=pk)
            if target.registration_status != RegistrationStatus.PENDING:
                messages.info(request, '该注册申请已处理。')
                return redirect('registration_review', pk=pk)
            form = RegistrationReviewForm(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                if data['action'] == 'approve':
                    target.department = data['department']
                    target.role = data['role']
                    target.position = data['position']
                    target.is_active = True
                    target.is_staff = target.is_superuser = (target.role == Role.ADMIN)
                    target.registration_status = RegistrationStatus.APPROVED
                    _set_grants(target, data['grants'])
                    decision = InternalDecision.APPROVED
                else:
                    target.set_unusable_password()
                    target.registration_status = RegistrationStatus.REJECTED
                    decision = InternalDecision.RETURNED
                target.save()
                _audit_grants(request.user, target)
                _close_registration_notice(target, request.user, decision, data['opinion'])
                messages.success(request, f'账号 {target.username} 的注册申请{target.get_registration_status_display()}。')
                return redirect('registration_review', pk=pk)
    else:
        target = get_object_or_404(requests, pk=pk)
        form = RegistrationReviewForm(initial={'department': target.department, 'role': Role.VIEWER,
                                               'position': Position.STAFF})
    notice = InternalMessage.objects.filter(event_key=_registration_notice_key(target)).first()
    return render(request, 'accounts/registration_review.html', {'target': target, 'form': form, 'notice': notice})


# ======================================================================
# 个人资料 / 修改密码
# ======================================================================
@login_required
def profile(request):
    """个人资料 + 修改密码"""
    if request.method == 'POST':
        form = ProfileForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, '个人资料已更新')
            return redirect('profile')
    else:
        form = ProfileForm(instance=request.user)
    return render(request, 'accounts/profile.html', {'form': form})


@login_required
def change_password(request):
    """用户自助修改密码"""
    user = request.user
    if request.method == 'POST':
        old = request.POST.get('old_password', '')
        new1 = request.POST.get('new_password1', '')
        new2 = request.POST.get('new_password2', '')
        errors = []
        if user.has_usable_password() and not user.check_password(old):
            errors.append('当前密码不正确')
        if new1 != new2:
            errors.append('两次输入的新密码不一致')
        if not new1:
            errors.append('新密码不能为空')
        if not errors:
            try:
                validate_password(new1, user)
            except ValidationError as e:
                errors.extend(e.messages)
        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            user.set_password(new1)
            user.save(update_fields=['password'])
            update_session_auth_hash(request, user)
            messages.success(request, '密码已修改')
            return redirect('profile')
    return render(request, 'accounts/change_password.html', {
    })


@login_required
def system_reset(request):
    """Clear inventory/project records; finance is handled separately."""
    if not request.user.is_admin_role:
        messages.error(request, '只有管理员可以清空业务数据')
        return redirect('/dashboard/')

    if request.method == 'POST':
        form = SystemResetForm(request.POST)
        if form.is_valid():
            user = request.user
            data = form.cleaned_data
            valid = user.check_password(data['password'])
            if not valid:
                form.add_error('password', '当前登录用户密码不正确，数据未更改。')
            else:
                counts = _clear_apps_and_audit(
                    request, {'inventory', 'projects'}, 'full_reset')
                messages.success(
                    request,
                    f'物料、库存、出入库及项目数据已清空（{sum(counts.values())} 条）；'
                    '财务记录和所有用户账号均已保留。',
                )
                return redirect('system_reset')
    else:
        form = SystemResetForm()
    return render(request, 'accounts/system_reset.html', {
        'form': form,
        'audits': SystemResetAudit.objects.all()[:25],
        'show_finance_reset': apps.is_installed('finance'),
        'column_targets': [
            {'key': key, 'table': value[3], 'field': value[4]}
            for key, value in COLUMN_ZERO_TARGETS.items()
            if apps.is_installed(value[0])
        ],
    })


@login_required
@require_POST
def finance_reset(request):
    """Clear finance records only, leaving inventory, projects and users intact."""
    if not request.user.is_admin_role:
        messages.error(request, '只有管理员可以清空财务数据')
        return redirect('/dashboard/')
    if not apps.is_installed('finance'):
        messages.error(request, '当前服务器未安装财务模块，未执行清理。')
        return redirect('system_reset')

    form = SystemResetForm(request.POST)
    if not form.is_valid():
        messages.error(request, '请填写当前登录用户密码，财务数据未更改。')
        return redirect('system_reset')
    if not request.user.check_password(form.cleaned_data['password']):
        messages.error(request, '当前登录用户密码不正确，财务数据未更改。')
        return redirect('system_reset')

    counts = _clear_apps_and_audit(request, {'finance'}, 'finance_reset')
    messages.success(
        request, f'财务数据已单独清空（{sum(counts.values())} 条）；其他业务数据未更改。')
    return redirect('system_reset')


@login_required
@require_POST
def zero_business_column(request):
    """Set one reviewed monetary/price column to zero, preserving all rows."""
    if not request.user.is_admin_role:
        messages.error(request, '只有管理员可以清零数据列')
        return redirect('/dashboard/')

    form = ColumnZeroForm(request.POST)
    if not form.is_valid():
        messages.error(request, '清零确认信息不完整或确认文字不正确，未修改数据。')
        return redirect('system_reset')

    target_key = form.cleaned_data['model_field']
    target = COLUMN_ZERO_TARGETS.get(target_key)
    if not target or not apps.is_installed(target[0]):
        messages.error(request, '所选数据列不可清零，未修改数据。')
        return redirect('system_reset')

    user = request.user
    data = form.cleaned_data
    if not user.check_password(data['password']):
        messages.error(request, '当前登录用户密码不正确，数据未更改。')
        return redirect('system_reset')
    actor_name = user.get_full_name().strip() or user.username

    app_label, model_name, field_name, table_label, field_label = target
    model = apps.get_model(app_label, model_name)
    using = user._state.db or 'default'
    with transaction.atomic(using=using):
        queryset = model._base_manager.using(using).all()
        protected_scopes = {
            'Receipt': {'order__purchase_movement__isnull': True},
            'SupplierPayment': {'purchase_order__isnull': True},
            'InboundLine': {'order__purchase_movement__isnull': True},
            'ItemPriceHistory': {'inbound_line__order__purchase_movement__isnull': True},
            'OutboundLine': {'order__purchase_movement__isnull': True},
        }
        if model_name in protected_scopes:
            queryset = queryset.filter(**protected_scopes[model_name])
        affected = queryset.exclude(**{field_name: 0}).count()
        field = model._meta.get_field(field_name)
        if field.null:
            affected += queryset.filter(**{f'{field_name}__isnull': True}).count()
        related_order_ids = set()
        related_project_ids = set()
        related_item_ids = set()
        related_inbound_line_ids = set()
        if model_name == 'Receipt':
            related_order_ids = set(queryset.values_list('order_id', flat=True))
        elif model_name == 'SupplierPayment':
            related_order_ids = set(queryset.values_list('order_id', flat=True))
        elif model_name == 'ProjectInvoice':
            related_project_ids = set(queryset.values_list('project_id', flat=True))
        elif model_name == 'InboundLine':
            related_item_ids = set(queryset.values_list('item_id', flat=True))
            related_inbound_line_ids = set(queryset.values_list('pk', flat=True))
        elif model_name == 'Item':
            related_item_ids = set(queryset.values_list('pk', flat=True))

        queryset.update(**{field_name: 0})

        if model_name == 'Receipt':
            from inventory.models import OutboundOrder
            for order_id in related_order_ids:
                total = model.objects.using(using).filter(order_id=order_id).aggregate(total=Sum('amount'))['total'] or 0
                OutboundOrder.objects.using(using).filter(pk=order_id).update(received_amount=total)
        elif model_name == 'SupplierPayment':
            from inventory.models import InboundOrder
            for order_id in related_order_ids:
                total = model.objects.using(using).filter(order_id=order_id).aggregate(total=Sum('amount'))['total'] or 0
                InboundOrder.objects.using(using).filter(pk=order_id).update(paid_amount=total)
        elif model_name == 'ProjectInvoice':
            from projects.models import Project
            for project_id in related_project_ids:
                total = model.objects.using(using).filter(project_id=project_id).aggregate(total=Sum('amount'))['total'] or 0
                Project.objects.using(using).filter(pk=project_id).update(invoiced_amount=total)
        elif model_name == 'InboundLine':
            from inventory.models import ItemPriceHistory, refresh_item_purchase_price
            ItemPriceHistory.objects.using(using).filter(
                inbound_line_id__in=related_inbound_line_ids
            ).update(unit_price=0)
            for item_id in related_item_ids:
                refresh_item_purchase_price(item_id)
        elif model_name == 'ItemPriceHistory':
            from inventory.models import refresh_item_purchase_price
            for item_id in queryset.values_list('item_id', flat=True).distinct():
                refresh_item_purchase_price(item_id)
        elif model_name == 'Item':
            from inventory.models import ItemPriceHistory
            now = timezone.now()
            effective_date = timezone.localtime(now).date() if timezone.is_aware(now) else now.date()
            for item_id in related_item_ids:
                ItemPriceHistory.objects.using(using).create(
                    item_id=item_id,
                    unit_price=0,
                    effective_date=effective_date,
                    source=ItemPriceHistory.Source.MANUAL,
                    changed_by=user,
                    note='系统管理：物料档案当前采购参考价清零',
                )
                model.objects.using(using).filter(pk=item_id).update(
                    purchase_price=0,
                    purchase_price_date=effective_date,
                )

        SystemResetAudit.objects.using(using).create(
            actor_username=user.username,
            actor_name=actor_name,
            actor_phone=user.phone,
            national_id_last4='',
            source_ip=request.META.get('REMOTE_ADDR') or None,
            operation='column_zero',
            target_model=f'{app_label}.{model_name}',
            target_field=field_name,
            affected_rows=affected,
            deleted_counts={},
        )
    messages.success(request, f'已将“{table_label} - {field_label}”清零，共影响 {affected} 条记录；记录本身和数量字段未删除或修改。')
    return redirect('system_reset')


# ======================================================================
# 用户管理（仅管理员）
# ======================================================================
@login_required
def user_list(request):
    deny = _admin_only(request)
    if deny:
        return deny

    q = request.GET.get('q', '').strip()
    role = request.GET.get('role', '')
    department = request.GET.get('department', '')
    status = request.GET.get('status', '')
    users = User.objects.all()
    if status in RegistrationStatus.values:
        users = users.filter(registration_status=status)
    if q:
        users = users.filter(
            Q(username__icontains=q) | Q(login_name__icontains=q) | Q(first_name__icontains=q) |
            Q(last_name__icontains=q) | Q(department__icontains=q) |
            Q(phone__icontains=q)
        )
    if _parse_role(role):
        users = users.filter(role=role)
    if department in DEPARTMENT_LABELS.values():
        users = users.filter(department=department)

    return render(request, 'accounts/user_list.html', {
        'users': users,
        'keyword': q,
        'role_filter': role,
        'role_choices': ROLE_CHOICES,
        'department_filter': department,
        'department_choices': DEPARTMENT_CHOICES,
        'status_filter': status,
        'pending_count': User.objects.filter(registration_status=RegistrationStatus.PENDING).count(),
    })


@login_required
def user_create(request):
    deny = _admin_only(request)
    if deny:
        return deny

    form = ManagedAccountForm(request.POST if request.method == 'POST' else None)
    grant_form = PermissionGrantForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST':
        password = request.POST.get('password', '').strip() or _gen_password()
        role = _parse_role(request.POST.get('role')) or Role.VIEWER
        department = request.POST.get('department', '').strip()
        errors = []
        valid = form.is_valid()
        grants_valid = grant_form.is_valid()
        if department and department not in DEPARTMENT_LABELS.values():
            errors.append('请选择有效部门')
        try:
            validate_password(password, form.instance)
        except ValidationError as e:
            errors.extend(e.messages)

        if errors:
            for e in errors:
                messages.error(request, e)
        elif valid and grants_valid:
            is_admin = role == Role.ADMIN
            u = form.save(commit=False)
            u.role = role
            u.position = _parse_position(request.POST.get('position')) or Position.STAFF
            u.department = department
            u.is_staff = u.is_superuser = is_admin
            _set_grants(u, grant_form.cleaned_data['grants'])
            u.set_password(password)
            try:
                with transaction.atomic():
                    _lock_administrators(request.user)
                    u.save()
                    _audit_grants(request.user, u)
            except IntegrityError:
                form.add_error(None, '账号或用户名已被占用。')
            else:
                messages.success(request, f'账号 {u.username} 已创建，初始密码：{password}')
                return redirect('user_list')
    return render(request, 'accounts/user_form.html', {
        'role_choices': ROLE_CHOICES,
        'position_choices': POSITION_CHOICES,
        'department_choices': DEPARTMENT_CHOICES,
        'suggested_password': _gen_password(),
        'identity_form': form,
        'grant_form': grant_form,
        'selected_role': request.POST.get('role', Role.VIEWER),
        'selected_position': request.POST.get('position', Position.STAFF),
        'selected_department': request.POST.get('department', ''),
    })


@login_required
@transaction.atomic
def user_edit(request, pk):
    deny = _admin_only(request)
    if deny:
        return deny
    administrators = _lock_administrators(request.user) if request.method == 'POST' else []
    users = User.objects.select_for_update() if request.method == 'POST' else User.objects.all()
    target = get_object_or_404(users, pk=pk)
    if target.registration_status in (RegistrationStatus.PENDING, RegistrationStatus.REJECTED):
        return redirect('registration_review', pk=pk)

    if request.method == 'POST':
        payload = request.POST.copy()
        for field in ('login_name', 'email'):
            if field not in payload:
                payload[field] = getattr(target, field)
        form = ManagedAccountForm(payload, instance=target)
        grant_form = PermissionGrantForm(request.POST)
        new_password = request.POST.get('password', '').strip()
        errors = []
        if not form.is_valid():
            errors.extend(f'{form[field].label if field != "__all__" else "表单"}：{error}'
                          for field, field_errors in form.errors.items() for error in field_errors)
        if not grant_form.is_valid():
            errors.extend(grant_form.errors['grants'])
        if new_password:
            try:
                validate_password(new_password, target)
            except ValidationError as e:
                errors.extend(e.messages)
        if errors:
            for error in errors:
                messages.error(request, error)
            return redirect('user_edit', pk=target.pk)

        role = _parse_role(request.POST.get('role'))
        department = request.POST.get('department', target.department).strip()
        valid_departments = set(DEPARTMENT_LABELS.values())
        if target.department and target.department not in valid_departments:
            valid_departments.add(target.department)
        if department and department not in valid_departments:
            messages.error(request, '请选择有效部门；历史部门未修改时可以保留原值')
            return redirect('user_edit', pk=target.pk)
        if role and role != target.role:
            was_role_admin = target.role == Role.ADMIN
            target.role = role
            if was_role_admin or role == Role.ADMIN:
                target.is_staff = target.is_superuser = (role == Role.ADMIN)
        pos = _parse_position(request.POST.get('position'))
        if pos:
            target.position = pos
        target.department = department
        previous_grants = target.permission_grants
        if 'update_grants' in request.POST or 'grants' in request.POST:
            _set_grants(target, grant_form.cleaned_data['grants'])
        target.is_active = request.POST.get('is_active') == 'on'
        if administrators == [target.pk] and (not target.is_active or not target.is_admin_role):
            messages.error(request, '不能停用或撤销最后一个有效管理员的权限。')
            return redirect('user_edit', pk=pk)
        if new_password:
            target.set_password(new_password)
        try:
            with transaction.atomic():
                target.save()
                _audit_grants(request.user, target, previous_grants)
        except IntegrityError:
            messages.error(request, '账号或用户名已被占用。')
            return redirect('user_edit', pk=pk)
        messages.success(request, f'用户 {target.username} 已更新')
        return redirect('user_list')

    legacy_department = (
        target.department
        if target.department and target.department not in DEPARTMENT_LABELS.values()
        else ''
    )
    return render(request, 'accounts/user_form.html', {
        'role_choices': ROLE_CHOICES,
        'position_choices': POSITION_CHOICES,
        'department_choices': DEPARTMENT_CHOICES,
        'legacy_department': legacy_department,
        'target': target,
        'identity_form': ManagedAccountForm(instance=target),
        'grant_form': PermissionGrantForm(initial={'grants': target.permission_grants}),
        'selected_role': target.role,
        'selected_position': target.position,
        'selected_department': target.department,
    })


@login_required
@require_POST
@transaction.atomic
def user_reset_password(request, pk):
    deny = _admin_only(request)
    if deny:
        return deny
    _lock_administrators(request.user)
    target = get_object_or_404(User.objects.select_for_update(), pk=pk)
    if target.registration_status in (RegistrationStatus.PENDING, RegistrationStatus.REJECTED):
        return redirect('registration_review', pk=pk)
    new = request.POST.get('password', '').strip() or _gen_password()
    try:
        validate_password(new, target)
    except ValidationError as e:
        for msg in e.messages:
            messages.error(request, msg)
        return redirect('user_list')
    target.set_password(new)
    target.save(update_fields=['password'])
    messages.success(request, f'用户 {target.username} 的密码已重置为：{new}')
    return redirect('user_list')


@login_required
@require_POST
def user_delete(request, pk):
    deny = _admin_only(request)
    if deny:
        return deny
    with transaction.atomic():
        administrators = _lock_administrators(request.user)
        target = get_object_or_404(User.objects.select_for_update(), pk=pk)
        if target.pk == request.user.pk:
            messages.error(request, '不能删除自己')
        elif administrators == [target.pk]:
            messages.error(request, '不能删除最后一个管理员')
        else:
            name = target.username
            try:
                with transaction.atomic():
                    _close_registration_notice(target, request.user, InternalDecision.CANCELLED)
                    target.delete()
            except ProtectedError:
                target.is_active = False
                target.save(update_fields=['is_active'])
                messages.success(request, f'用户 {name} 已有关联业务记录，已停用账号并保留历史记录')
            else:
                messages.success(request, f'用户 {name} 已删除')
    return redirect('user_list')
