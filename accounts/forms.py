"""用户相关表单"""
from django import forms
from django.contrib.auth.forms import AuthenticationForm, UsernameField
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db.models import Q

from .departments import DEPARTMENTS
from .identity import national_id_hash, normalize_national_id
from .models import PermissionGrant, Position, RegistrationStatus, Role, User


DEPARTMENT_CHOICES = tuple((label, label) for _, label in DEPARTMENTS)


class LoginNameMixin:
    def clean(self):
        identifier = self.cleaned_data.get('username')
        alias_owner = None
        # Existing account IDs take precedence; aliases never shadow them.
        if identifier and self.cleaned_data.get('password') and not User.objects.filter(username__iexact=identifier).exists():
            accounts = list(User.objects.filter(login_name__iexact=identifier).values_list('pk', 'username')[:2])
            if len(accounts) == 1:
                alias_owner, self.cleaned_data['username'] = accounts[0]
        data = super().clean()
        if alias_owner is not None and self.user_cache.pk != alias_owner:
            raise self.get_invalid_login_error()
        return data


class AppAuthenticationForm(LoginNameMixin, AuthenticationForm):
    pass


class AccountFieldsMixin:
    def clean(self):
        data = super().clean()
        account, alias = data.get('username'), data.get('login_name')
        users = User.objects.exclude(pk=self.instance.pk)
        for field, value in (('username', account), ('login_name', alias)):
            if (value and value != getattr(self.instance, field)
                    and users.filter(Q(username__iexact=value) | Q(login_name__iexact=value)).exists()):
                self.add_error(field, '已被其他账号或用户名占用。')
        if account and alias and account.casefold() == alias.casefold() and 'login_name' in data:
            self.add_error('login_name', '用户名请与账号分开填写。')
        return data


class SystemResetForm(forms.Form):
    password = forms.CharField(label='当前登录用户密码', widget=forms.PasswordInput)


class ColumnZeroForm(forms.Form):
    password = forms.CharField(label='当前登录用户密码', widget=forms.PasswordInput)
    model_field = forms.CharField(widget=forms.HiddenInput)


class RegisterForm(AccountFieldsMixin, forms.ModelForm):
    """Create an inactive account for administrator review."""
    login_name = UsernameField(label='用户名', max_length=150, validators=[UnicodeUsernameValidator()])
    department = forms.ChoiceField(label='申请部门', choices=(('', '请选择部门'), *DEPARTMENT_CHOICES))
    password1 = forms.CharField(label='密码', strip=False, widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}))
    password2 = forms.CharField(label='确认密码', strip=False, widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}))

    class Meta:
        model = User
        fields = ('username', 'login_name', 'first_name', 'department', 'phone')
        field_classes = {'username': UsernameField}
        labels = {'username': '账号', 'first_name': '姓名', 'phone': '联系电话'}
        help_texts = {'username': ''}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['first_name'].required = True

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get('password1'), cleaned.get('password2')
        if p1 and p2 and p1 != p2:
            self.add_error('password2', '两次输入的密码不一致')
        if p1:
            try:
                validate_password(p1, User(username=cleaned.get('username', ''),
                                           first_name=cleaned.get('first_name', '')))
            except ValidationError as e:
                self.add_error('password1', e)
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password1'])
        user.role = Role.VIEWER
        user.is_active = False
        user.registration_status = RegistrationStatus.PENDING
        if commit:
            user.save()
        return user


class ManagedAccountForm(AccountFieldsMixin, forms.ModelForm):
    class Meta:
        model = User
        fields = ('username', 'login_name', 'first_name', 'last_name', 'email', 'phone')
        field_classes = {'username': UsernameField, 'login_name': UsernameField}
        labels = {'username': '账号'}


class PermissionGrantForm(forms.Form):
    grants = forms.MultipleChoiceField(label='额外权限', choices=PermissionGrant.choices,
                                      widget=forms.CheckboxSelectMultiple, required=False)


class RegistrationReviewForm(PermissionGrantForm):
    action = forms.ChoiceField(choices=[('approve', '同意'), ('reject', '拒绝')])
    department = forms.ChoiceField(label='分配部门', choices=DEPARTMENT_CHOICES, required=False)
    role = forms.ChoiceField(label='角色权限', choices=Role.choices, required=False)
    position = forms.ChoiceField(label='职务', choices=Position.choices, required=False)
    opinion = forms.CharField(label='审核备注', required=False, max_length=1000,
                              widget=forms.Textarea(attrs={'rows': 2}))

    def clean(self):
        data = super().clean()
        if data.get('action') == 'approve':
            for name in ('department', 'role', 'position'):
                if name in data and not data[name]:
                    self.add_error(name, '同意注册前请选择此项。')
        return data


class ProfileForm(forms.ModelForm):
    """个人资料"""
    national_id = forms.CharField(
        label='身份证号', required=False,
        validators=[RegexValidator(
            regex=r'^(?:\d{15}|\d{17}[\dX])$',
            message='请输入 15 位或 18 位身份证号码')],
        widget=forms.PasswordInput(attrs={
            'autocomplete': 'new-password',
            'placeholder': '用于系统清零前的管理员身份核验',
        }),
        help_text='仅保存校验值，不保存身份证明文。留空可保留已登记号码。',
    )

    class Meta:
        model = User
        fields = ('first_name', 'last_name', 'email', 'phone')
        labels = {
            'first_name': '名',
            'last_name': '姓',
            'email': '邮箱',
            'phone': '联系电话',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.national_id_hash:
            self.fields['national_id'].help_text = (
                '身份证号已登记并以校验值保存；留空保持不变，输入新号码可更新。')

    def clean_national_id(self):
        return normalize_national_id(self.cleaned_data.get('national_id', ''))

    def save(self, commit=True):
        user = super().save(commit=False)
        national_id = self.cleaned_data.get('national_id')
        if national_id:
            user.national_id_hash = national_id_hash(national_id)
        if commit:
            fields = list(self.Meta.fields)
            if national_id:
                fields.append('national_id_hash')
            user.save(update_fields=fields)
        return user
