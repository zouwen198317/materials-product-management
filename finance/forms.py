from django import forms
from pathlib import Path

from .models import FinanceAccount, FinanceEntry

MAX_ATTACHMENT_SIZE = 100 * 1024 * 1024


class FinanceEntryForm(forms.ModelForm):
    class Meta:
        model = FinanceEntry
        fields = ['date', 'voucher_no', 'kind', 'summary', 'amount', 'account', 'purpose',
                  'project', 'operator_name']
        widgets = {
            'date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'summary': forms.TextInput(attrs={'placeholder': '例如：办公用品采购'}),
            'amount': forms.NumberInput(attrs={'min': '0.01', 'step': '0.01'}),
            'purpose': forms.TextInput(attrs={'placeholder': '用途或说明'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['operator_name'].required = True
        self.fields['account'].queryset = FinanceAccount.objects.filter(is_active=True)
        self.fields['account'].required = (
            not self.instance.pk and self.fields['account'].queryset.exists())
        if user and not self.instance.pk and not self.is_bound:
            self.fields['operator_name'].initial = user.get_full_name() or user.username


class FinanceAttachmentForm(forms.Form):
    attachment = forms.FileField(
        label='附件（最大 100MB）', required=False,
        widget=forms.ClearableFileInput(attrs={'accept': '*/*'}),
    )

    def clean_attachment(self):
        attachment = self.cleaned_data.get('attachment')
        if attachment and attachment.size > MAX_ATTACHMENT_SIZE:
            raise forms.ValidationError('单个附件不能超过 100MB')
        return attachment


def save_attachment(entry, uploaded_file, user):
    from .models import FinanceAttachment

    return FinanceAttachment.objects.create(
        entry=entry,
        file=uploaded_file,
        original_name=Path(uploaded_file.name).name,
        uploaded_by=user,
    )
