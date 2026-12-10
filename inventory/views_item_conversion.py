"""Factory correction of an unused catalogue record's type."""
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .models import Category, Item, ItemKind, ItemPriceHistory, TableAttachment
from .table_services import audit


KINDS = {ItemKind.PURCHASED: '原料', ItemKind.FINISHED: '产品'}


def item_list_url(kind, code):
    route = 'dashboard' if kind == ItemKind.PURCHASED else 'product_list'
    return reverse(route) + '?' + urlencode({'code': code})


def business_links(item):
    labels = []
    for relation in Item._meta.related_objects:
        model = relation.related_model
        if model is ItemPriceHistory:
            continue
        if model._base_manager.filter(**{relation.field.attname: item.pk}).exists():
            label = {'BomLine': '产品配方', 'PlanningLine': '计划用料或事项',
                     'AssemblyOrder': '生产单'}.get(model.__name__, str(model._meta.verbose_name))
            if label not in labels:
                labels.append(label)
    if TableAttachment.objects.filter(table__in=('items', 'products'), object_id=item.pk).exists():
        labels.append('档案附件')
    return labels


class ConversionForm(forms.Form):
    category = forms.ModelChoiceField(queryset=Category.objects.none(), label='目标分类',
                                      empty_label='请选择目标分类',
                                      error_messages={'invalid_choice': '请选择目标档案类型下的分类。'})
    reason = forms.CharField(label='更正说明（选填）', max_length=240, required=False,
                             widget=forms.TextInput())
    version = forms.CharField(widget=forms.HiddenInput(), max_length=40)

    def __init__(self, *args, target, item, **kwargs):
        self.version = item.updated_at.isoformat()
        super().__init__(*args, initial={'version': self.version}, **kwargs)
        self.fields['category'].queryset = Category.objects.filter(kind=target)

    def clean_version(self):
        if self.cleaned_data['version'] != self.version:
            raise forms.ValidationError('档案已变化，请关闭并重新打开转类窗口。')


@login_required
@require_http_methods(['GET', 'POST'])
def item_convert(request, pk, source):
    if source not in KINDS:
        raise Http404
    if not request.user.is_admin_role:
        raise PermissionDenied('仅管理员可更正档案类别。')
    target = ItemKind.FINISHED if source == ItemKind.PURCHASED else ItemKind.PURCHASED
    ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    posting = request.method == 'POST'

    with transaction.atomic():
        items = Item.objects.select_for_update() if posting else Item.objects.all()
        item = get_object_or_404(items, pk=pk)
        same_kind = item.kind == source
        form = ConversionForm(request.POST if posting else None, target=target, item=item)
        links = business_links(item) if same_kind else []
        blocked = ''
        if not same_kind:
            blocked = '档案已转类，请刷新列表。'
        elif links:
            blocked = '此档案已有以下关联，不能直接转类：' + '、'.join(links) + '。'
        status = 200
        if posting:
            if blocked:
                status = 409
            elif not form.is_valid():
                status = 400
            else:
                category = Category.objects.select_for_update().filter(
                    pk=form.cleaned_data['category'].pk, kind=target).first()
                if category is None:
                    form.add_error('category', '目标分类已变化，请重新选择。')
                    status = 409
                else:
                    before_category = item.category
                    item.kind, item.category = target, category
                    item.save(update_fields=['kind', 'category', 'updated_at'])
                    audit(request.user, 'items' if source == ItemKind.PURCHASED else 'products',
                          '更正档案类型', [item.pk], code=item.code, name=item.name,
                          before_kind=KINDS[source], after_kind=KINDS[target],
                          before_category={'id': before_category.pk, 'name': before_category.name},
                          after_category={'id': category.pk, 'name': category.name},
                          reason=form.cleaned_data['reason'])
                    message = f'「{item.code} {item.name}」已转为{KINDS[target]}。'
                    url = item_list_url(target, item.code)
                    messages.success(request, message)
                    if ajax:
                        return JsonResponse({'ok': True, 'url': url})
                    return redirect(url)

    ctx = {'item': item, 'form': form, 'blocked': blocked, 'title': '转为' + KINDS[target],
           'source_label': KINDS[source], 'target_label': KINDS[target],
           'action_url': reverse('item_convert', args=[pk, source]),
           'back_url': item_list_url(item.kind, item.code)}
    if ajax:
        html = render_to_string('inventory/tables/item_conversion_form.html', ctx, request=request)
        return JsonResponse({'ok': not posting, 'html': html, 'message': blocked}, status=status)
    return render(request, 'inventory/item_conversion.html', ctx, status=status)
