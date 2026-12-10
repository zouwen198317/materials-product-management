"""Supplier return register: workflow data, separate from stock/cash posting."""
from decimal import Decimal
from io import BytesIO

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods
from openpyxl import Workbook

from . import models as m
from .purchase_services import purchase_read, purchase_write
from .table_services import audit
from .views import _today


Return = m.SupplierReturnRecord
Review = Return.Review
Status = Return.Status
DATE = forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')
PAGE_SIZES = (10, 25, 50, 100)
COLUMNS = (
    ('reference', '退货单号', 'reference'), ('date', '退料日期', 'return_date'),
    ('supplier_code', '供应商编码', 'receipt_line__order__supplier__code'),
    ('supplier', '供应商名称', 'receipt_line__order__supplier__name'),
    ('material_name', '物料名称', 'receipt_line__item__name'),
    ('material_spec', '物料规格', 'receipt_line__item__model_no'),
    ('quantity', '数量', 'quantity'), ('returned', '已退', 'returned_quantity'),
    ('status', '退货状态', 'status'), ('created', '创建时间', 'created_at'),
    ('applied', '申请时间', 'applied_at'), ('reviewer', '审核人', 'reviewer__username'),
    ('review_status', '审核状态', 'review_status'), ('reviewed', '审核时间', 'reviewed_at'),
)


def access(user, write=False):
    if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
        raise Http404
    if not (purchase_write(user) if write else purchase_read(user)):
        raise PermissionDenied


def list_url():
    return reverse('table_page', args=['supplier-returns'])


def queryset():
    return Return.objects.select_related('receipt_line__order__supplier', 'receipt_line__item', 'applicant', 'reviewer')


def date_text(value):
    if value is None:
        return None
    if hasattr(value, 'hour'):
        return (timezone.localtime(value) if timezone.is_aware(value) else value).strftime('%Y-%m-%d %H:%M')
    return value.isoformat()


def row_values(row):
    supplier = row.receipt_line.order.supplier
    return (row.reference, date_text(row.return_date), supplier.code if supplier else '', supplier.name if supplier else '',
            row.receipt_line.item.name, row.receipt_line.item.material_specification,
            row.quantity, row.returned_quantity, row.get_status_display(), date_text(row.created_at),
            date_text(row.applied_at), (row.reviewer.get_full_name() or row.reviewer.username) if row.reviewer_id else '',
            row.get_review_status_display() if row.review_status else '', date_text(row.reviewed_at))


class ReturnFilters(forms.Form):
    q = forms.CharField(label='搜索', max_length=150, required=False, widget=forms.TextInput(attrs={'placeholder': '搜索…'}))
    supplier = forms.ModelChoiceField(label='供应商', queryset=m.Supplier.objects.order_by('name'), required=False, empty_label='全部')
    status = forms.ChoiceField(label='退货状态', choices=[('', '全部'), *Status.choices], required=False)
    review = forms.ChoiceField(label='审核状态', choices=[('', '全部'), *Review.choices, ('legacy', '未记录')], required=False)
    receipt = forms.IntegerField(min_value=1, max_value=2**63-1, required=False, widget=forms.HiddenInput)
    start = forms.DateField(label='退料日期起', required=False, widget=DATE)
    end = forms.DateField(label='退料日期止', required=False, widget=DATE)

    def clean(self):
        data = super().clean()
        if data.get('start') and data.get('end') and data['end'] < data['start']:
            self.add_error('end', '不能早于开始日期。')
        return data


def filtered(form):
    qs = queryset()
    if not form.is_valid():
        return qs.none()
    data = form.cleaned_data
    if word := data['q']:
        qs = qs.filter(Q(reference__icontains=word) | Q(receipt_line__order__order_no__icontains=word) |
            Q(receipt_line__order__supplier__name__icontains=word) | Q(receipt_line__order__supplier__code__icontains=word) |
            Q(receipt_line__item__code__icontains=word) | Q(receipt_line__item__name__icontains=word) |
            Q(receipt_line__item__model_no__icontains=word) | Q(receipt_line__item__size_spec__icontains=word) |
            Q(receipt_line__item__spec__icontains=word) | Q(reason__icontains=word))
    for key, lookup in (('supplier', 'receipt_line__order__supplier'), ('status', 'status'), ('receipt', 'receipt_line__order_id'),
                        ('start', 'return_date__gte'), ('end', 'return_date__lte')):
        if data[key]:
            qs = qs.filter(**{lookup: data[key]})
    if data['review']:
        qs = qs.filter(review_status='' if data['review'] == 'legacy' else data['review'])
    return qs


def spreadsheet(qs):
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('供应商退货')
    sheet.append([label for _, label, _ in COLUMNS])
    for row in qs.iterator(chunk_size=300):
        sheet.append(["'" + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@')) else value
                      for value in row_values(row)])
    file = BytesIO()
    workbook.save(file)
    file.seek(0)
    return FileResponse(file, as_attachment=True, filename='供应商退货.xlsx',
                         content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@login_required
@require_GET
def return_list(request):
    access(request.user)
    filters = ReturnFilters(request.GET)
    qs = filtered(filters)
    ordering = request.GET.get('sort', '')
    sort_key = ordering.lstrip('-')
    fields = {key: attr for key, _, attr in COLUMNS}
    if sort_key in fields:
        primary = F(fields[sort_key])
        qs = qs.order_by(primary.desc(nulls_last=True) if ordering.startswith('-') else primary.asc(nulls_last=True), '-pk')
    else:
        qs = qs.order_by('-pk')
    if request.GET.get('format') == 'xlsx' and filters.is_valid():
        return spreadsheet(qs)
    if request.GET.get('format') == 'print' and filters.is_valid():
        return render(request, 'inventory/procurement/return_print.html', {'columns': COLUMNS,
            'rows': map(row_values, qs.iterator(chunk_size=300))})
    size = next((n for n in PAGE_SIZES if str(n) == request.GET.get('size')), 10)
    page = Paginator(qs, size).get_page(request.GET.get('page'))
    params = request.GET.copy()
    for key in ('page', 'format'):
        params.pop(key, None)
    heading_params = params.copy()
    heading_params.pop('sort', None)
    headings = [(label, ('-' if ordering == key else '') + key, 'descending' if ordering == '-' + key else
                 'ascending' if ordering == key else '', heading_params.urlencode()) for key, label, _ in COLUMNS]
    sizes = [(key, value) for key, values in params.lists() if key != 'size' for value in values]
    controls = [None if n == page.paginator.ELLIPSIS else n for n in
                page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1)]
    return render(request, 'inventory/procurement/return_list.html', {
        'filters': filters, 'page': page, 'headings': headings, 'url': list_url(), 'params': params.urlencode(),
        'rows': [(row, zip((item[1] for item in COLUMNS), row_values(row))) for row in page],
        'sizes': PAGE_SIZES, 'size_fields': sizes, 'controls': controls, 'can_write': purchase_write(request.user),
        'advanced_open': bool(filters.errors or any(request.GET.get(key) for key in ('supplier', 'status', 'review', 'start', 'end'))),
    })


class ReturnForm(forms.ModelForm):
    reference = forms.CharField(label='退货单号', max_length=64, required=False, help_text='留空时自动编号。')
    revision = forms.IntegerField(required=False, min_value=1, widget=forms.HiddenInput)

    class Meta:
        model = Return
        fields = ('reference', 'receipt_line', 'return_date', 'quantity', 'reason', 'note')
        widgets = {'return_date': DATE, 'note': forms.Textarea(attrs={'rows': 3})}
        labels = {'return_date': '退料日期', 'quantity': '退货数量'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        receipt = self.fields['receipt_line']
        receipt.queryset = m.InboundLine.objects.filter(order__supplier__isnull=False, item__kind=m.ItemKind.PURCHASED).filter(
            Q(order__purchase_movement__isnull=True) | Q(order__purchase_movement__kind=m.PurchaseMovement.Kind.RECEIVE,
                                                        order__purchase_movement__state=m.PurchaseMovement.State.POSTED)
        ).select_related('order__supplier', 'item').order_by('-order_id', 'pk')
        receipt.label_from_instance = lambda row: f'{row.order.order_no} · {row.order.supplier} · {row.item} × {row.quantity:f}'
        if self.instance.pk:
            self.fields['revision'].initial = self.instance.revision


def editable(row):
    return row.status == Status.PENDING and row.review_status in ('', Review.DRAFT, Review.REJECTED)


def save_form(form, user):
    if not form.is_valid():
        return None
    result = form.save(commit=False)
    requested = form.cleaned_data['receipt_line']
    try:
        with transaction.atomic():
            order = m.InboundOrder.objects.select_for_update().get(pk=requested.order_id)
            source = form.fields['receipt_line'].queryset.get(pk=requested.pk)
            if source.order_id != order.pk:
                raise ValidationError({'receipt_line': '原入库明细已变更，请重新选择。'})
            if result.return_date < order.inbound_date:
                raise ValidationError({'return_date': '退料日期不能早于原入库日期。'})
            if result.pk:
                current = Return.objects.select_for_update().get(pk=result.pk)
                if not editable(current) or current.revision != form.cleaned_data['revision']:
                    raise ValidationError('记录已更新或已提交审核，请重新打开。')
                if source.pk != current.receipt_line_id:
                    raise ValidationError({'receipt_line': '保存后不能更换原入库明细；请取消原单再新建。'})
            used = (Return.objects.filter(receipt_line=source).exclude(status=Status.CANCELLED).exclude(pk=result.pk)
                    .aggregate(total=Sum('quantity'))['total'] or Decimal('0'))
            if used + result.quantity > source.quantity:
                raise ValidationError({'quantity': f'同一原入库明细的非取消退货合计不能超过收货数量；剩余 {max(Decimal(0), source.quantity-used):f}。'})
            if not result.pk:
                if not result.reference:
                    result.reference = m.DocSequence.next_no('TH')
                    while Return.objects.filter(reference=result.reference).exists():
                        result.reference = m.DocSequence.next_no('TH')
                result.created_at = timezone.now()
                result.returned_quantity = Decimal('0')
                result.review_status = Review.DRAFT
            else:
                result.reference = result.reference or current.reference
                result.revision += 1
            is_edit = bool(result.pk)
            result.save()
            audit(user, 'supplier-returns', '修改退货单' if is_edit else '新建退货单', [result.pk], receipt_line=source.pk)
            return result
    except ValidationError as exc:
        for name, errors in (exc.message_dict if hasattr(exc, 'message_dict') else {'__all__': exc.messages}).items():
            form.add_error(name if name in form.fields else None, errors)
    except (IntegrityError, m.InboundOrder.DoesNotExist, m.InboundLine.DoesNotExist, Return.DoesNotExist):
        form.add_error(None, '资料已变化或单号重复，请核对后重试。')
    return None


def form_view(request, row=None, *, json_mode=False):
    access(request.user, write=True)
    if row and not editable(row):
        raise PermissionDenied('只有未提交或已退回的退货单能修改。')
    initial = {'receipt_line': request.GET.get('receipt_line')}
    form = ReturnForm(request.POST if request.method == 'POST' else None, instance=row, initial=initial if not row else None)
    if row:
        form.fields['receipt_line'].disabled = True
    if request.method == 'POST':
        result = save_form(form, request.user)
        if result:
            if json_mode:
                return JsonResponse({'ok': True, 'id': result.pk, 'label': result.reference, 'message': '已保存'})
            messages.success(request, '退货单已保存。')
            return redirect('supplier_return_detail', pk=result.pk)
    if json_mode:
        return JsonResponse({'ok': not form.errors, 'html': render_to_string('inventory/tables/fields.html', {'form': form}, request),
                             'errors': form.errors,
                             'reuse': reverse('record_reuse', args=['supplier-returns']) if not row else None},
                            status=400 if form.errors else 200)
    return render(request, 'inventory/procurement/return_form.html', {'form': form, 'record': row, 'url': list_url()},
                  status=400 if form.errors else 200)


@login_required
@require_http_methods(['GET', 'POST'])
def return_create(request):
    return form_view(request)


@login_required
@require_http_methods(['GET', 'POST'])
def return_legacy_form(request):
    access(request.user, write=True)
    pk = request.GET.get('id')
    if pk and (not pk.isascii() or not pk.isdecimal() or len(pk) > 18):
        raise Http404
    row = get_object_or_404(queryset(), pk=pk) if pk else None
    if request.method == 'POST' and request.POST.get('status') not in ('', None, 'pending'):
        return JsonResponse({'ok': False, 'errors': {'status': ['请在退货单详情办理审核或退料。']}}, status=400)
    return form_view(request, row, json_mode=True)


class ActionForm(forms.Form):
    action = forms.ChoiceField(choices=[(key, key) for key in ('apply', 'approve', 'reject', 'dispatch', 'close', 'cancel', 'delete')])
    revision = forms.IntegerField(min_value=1)
    quantity = forms.DecimalField(required=False, min_value=Decimal('.001'), max_digits=12, decimal_places=3)
    note = forms.CharField(required=False, max_length=240)


def available_actions(user, row):
    if row.status in (Status.CANCELLED, Status.CLOSED):
        return {}
    actions = {}
    if purchase_write(user):
        if row.status in (Status.PENDING, Status.AGREED) and row.review_status in ('', Review.DRAFT, Review.REJECTED):
            actions['apply'] = '提交审核'
        if (row.review_status == Review.APPROVED and row.status in (Status.AGREED, Status.READY, Status.PARTIAL)
                and (row.returned_quantity or 0) < row.quantity):
            actions['dispatch'] = '登记本次已退'
        if row.status == Status.SENT and (row.returned_quantity == row.quantity or not row.review_status):
            actions['close'] = '结案'
        if row.status in (Status.PENDING, Status.AGREED, Status.READY) and not row.returned_quantity:
            actions['cancel'] = '取消退货'
    if user.is_admin_role:
        if row.review_status == Review.PENDING:
            actions.update(approve='审核通过', reject='审核退回')
        if row.review_status == Review.DRAFT and not row.applied_at and row.created_at:
            actions['delete'] = '删除草稿'
    return actions


def apply_action(request, row, data):
    action, note, quantity = data['action'], data['note'], data['quantity']
    actions = available_actions(request.user, row)
    if row.revision != data['revision']:
        raise ValidationError('退货单已更新，请刷新后重试。')
    if action not in actions:
        raise PermissionDenied('无权办理此操作，或单据当前状态不允许。')
    if action in ('reject', 'dispatch', 'cancel', 'close') and not note:
        raise ValidationError('请填写原因、退货凭据或结案说明。')
    if action == 'apply':
        row.review_status = Review.PENDING
        row.applicant, row.applied_at = request.user, timezone.now()
        row.reviewer, row.reviewed_at, row.review_note = None, None, ''
    elif action in ('approve', 'reject'):
        row.review_status = Review.APPROVED if action == 'approve' else Review.REJECTED
        row.reviewer, row.reviewed_at, row.review_note = request.user, timezone.now(), note
        if row.status != Status.AGREED:
            row.status = Status.READY if action == 'approve' else Status.PENDING
    elif action == 'dispatch':
        if quantity is None or quantity + (row.returned_quantity or 0) > row.quantity:
            raise ValidationError('请填写本次实退数量，累计不能超过申请数量。')
        row.returned_quantity = (row.returned_quantity or 0) + quantity
        row.status = Status.SENT if row.returned_quantity == row.quantity else Status.PARTIAL
        m.SupplierReturnShipment.objects.create(return_record=row, date=_today(), quantity=quantity)
    elif action == 'close':
        row.status = Status.CLOSED
    elif action == 'cancel':
        row.status = Status.CANCELLED
    audit(request.user, 'supplier-returns', actions[action], [row.pk], note=note, quantity=str(quantity or ''),
          returned=str(row.returned_quantity) if row.returned_quantity is not None else None, review=row.review_status)
    if action == 'delete':
        if m.TableAttachment.objects.filter(table='supplier-returns', object_id=row.pk).exists():
            raise ValidationError('草稿已上传凭据，请取消退货并保留记录。')
        row.delete()
    else:
        row.revision += 1
        row.save()
    return actions[action]


@login_required
@require_http_methods(['GET', 'POST'])
def return_detail(request, pk):
    access(request.user)
    record = get_object_or_404(queryset(), pk=pk)
    if request.GET.get('edit') == '1':
        return form_view(request, record)
    error = ''
    if request.method == 'POST':
        form = ActionForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    locked = get_object_or_404(Return.objects.select_for_update(), pk=pk)
                    label = apply_action(request, locked, form.cleaned_data)
            except ValidationError as exc:
                error = '；'.join(exc.messages)
            else:
                messages.success(request, f'{label}已保存。')
                if form.cleaned_data['action'] == 'delete':
                    return redirect(list_url())
                return redirect('supplier_return_detail', pk=pk)
        else:
            error = '；'.join(f'{field.label}：{item}' for field in form for item in field.errors)
    move = getattr(record.receipt_line.order, 'purchase_movement', None)
    return render(request, 'inventory/procurement/return_detail.html', {'record': record, 'url': list_url(),
        'values': zip((item[1] for item in COLUMNS), row_values(record)), 'actions': available_actions(request.user, record),
        'can_edit': editable(record) and purchase_write(request.user), 'can_upload': purchase_write(request.user),
        'purchase_id': move.line.order_id if move else None, 'error': error, 'entered': request.POST,
        'history': m.TableOperationAudit.objects.filter(table='supplier-returns', object_id=str(pk)).order_by('-pk')[:25],
        'files': m.TableAttachment.objects.filter(table='supplier-returns', object_id=pk).order_by('-pk'),
    }, status=400 if error else 200)
