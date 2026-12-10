from copy import copy

from accounts.admin_guards import PostedRecordReadOnly
from django.conf import settings
from django.contrib import admin
from django.db import transaction
from django.utils.html import format_html

from .models import (
    AssemblyOrder, BomLine, Category, Customer, DocSequence, InboundOrder,
    InboundLine, Item, ItemKind, OutboundKind, OutboundLine, OutboundOrder, Receipt,
    StockLedger, Supplier, SupplierPayment,
)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'kind', 'parent', 'sort_order', 'item_count')
    list_filter = ('kind', 'parent')
    search_fields = ('name',)

    @admin.display(description='档案数')
    def item_count(self, obj):
        return obj.items.count()


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ('name', 'short_name', 'contact_person', 'phone',
                    'mobile', 'email', 'item_count', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('name', 'short_name', 'contact_person',
                     'phone', 'mobile', 'email', 'address')
    list_editable = ('is_active',)
    fieldsets = (
        ('基本信息', {'fields': ('code', 'name', 'short_name', 'is_active')}),
        ('联系人', {'fields': ('contact_person', 'phone', 'mobile', 'email')}),
        ('地址与其他', {'fields': ('address', 'website', 'bank_info', 'tax_no')}),
        ('备注', {'fields': ('note',)}),
    )

    @admin.display(description='供应物料数')
    def item_count(self, obj):
        return obj.items.count()


class BomLineInline(admin.TabularInline):
    model = BomLine
    fk_name = 'product'
    extra = 1
    fields = ('component', 'quantity', 'remark')


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'kind', 'category', 'model_no', 'brand',
                    'unit', 'supplier_display', 'stock_display',
                    'min_stock', 'is_active')
    list_filter = ('kind', 'category', 'is_active', 'brand', 'supplier')
    search_fields = ('code', 'name', 'model_no', 'size_spec', 'thermal_conductivity', 'brand', 'manufacturer', 'spec',
                     'supplier__name', 'supplier__contact_person')
    list_editable = ('is_active',)
    list_select_related = ('category', 'supplier')
    inlines = [BomLineInline]
    fieldsets = (
        ('基本', {'fields': ('kind', 'category', 'code', 'name')}),
        ('规格', {'fields': ('model_no', 'size_spec', 'thermal_conductivity', 'brand', 'manufacturer', 'unit', 'spec')}),
        ('供应与库存', {'fields': ('supplier', 'min_stock', 'is_active')}),
        ('其他', {'fields': ('note',)}),
    )

    def get_form(self, request, obj=None, change=False, **kwargs):
        base = super().get_form(request, obj, change=change, **kwargs)
        if getattr(settings, 'DEPLOY_SITE_ID', '') != 'factory':
            return base
        from .item_duplicates import duplicate_check, lock_identity

        class ConfirmedItemForm(base):
            def _post_clean(self):
                original = copy(self.instance) if self.instance.pk else None
                super()._post_clean()
                if self._errors:
                    return
                lock_identity(self.instance)
                result = duplicate_check(request, self.instance, original=original, scope='admin')
                if result.get('token'):
                    self.variant_confirmation = result
                    self.add_error(None, result['message'])
                elif result.get('duplicate'):
                    self.add_error('name', f"{result['message']} {result['duplicate']}")

        return ConfirmedItemForm

    def get_readonly_fields(self, request, obj=None):
        if obj is not None and getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory':
            return (*super().get_readonly_fields(request, obj), 'kind')
        return super().get_readonly_fields(request, obj)

    def get_inlines(self, request, obj=None):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and (obj is None or obj.kind != ItemKind.FINISHED):
            return ()
        return super().get_inlines(request, obj)

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        if getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory' and request.method == 'POST' and object_id and object_id.isdecimal():
            # Serialize master edits with the dedicated conversion endpoint.
            with transaction.atomic():
                list(Item.objects.select_for_update().filter(pk=int(object_id)).values_list('pk', flat=True))
                return super().changeform_view(request, object_id, form_url, extra_context)
        return super().changeform_view(request, object_id, form_url, extra_context)

    @admin.display(description='供应商', ordering='supplier__name')
    def supplier_display(self, obj):
        if not obj.supplier:
            return '-'
        s = obj.supplier
        if s.contact_person or s.phone:
            return format_html(
                '<b>{}</b><br><span style="color:#666;font-size:11px">{} / {}</span>',
                s.name, s.contact_person or '-', s.phone or '-'
            )
        return s.name

    @admin.display(description='当前库存')
    def stock_display(self, obj):
        s = obj.current_stock
        if s <= obj.min_stock:
            return format_html(
                '<b style="color:#c00">{}</b>', s
            )
        return s


class InboundLineInline(admin.TabularInline):
    model = InboundLine
    extra = 1
    fields = ('item', 'quantity', 'unit_price', 'remark')

    def get_readonly_fields(self, request, obj=None):
        """
        已入账的明细：物料和数量锁定，单价和备注仍可改（忘了填价格时补上）。
        要改数量请到前台「物料入库 → 编辑单据」，那里会按差额补记库存流水。
        """
        if obj is None:
            return ()
        return ('item', 'quantity')


@admin.register(InboundOrder)
class InboundOrderAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('order_no', 'inbound_date', 'supplier',
                    'supplier_contact', 'operator', 'line_count', 'total_qty',
                    'pay_state')
    list_filter = ('inbound_date', 'supplier')
    search_fields = ('order_no', 'supplier__name',
                     'supplier__contact_person', 'note')
    date_hierarchy = 'inbound_date'
    inlines = [InboundLineInline]
    readonly_fields = ('order_no', 'paid_amount')
    list_select_related = ('supplier', 'operator')
    fieldsets = (
        ('单据', {'fields': ('order_no', 'supplier', 'purchase_no',
                             'receipt_no', 'inbound_date', 'operator', 'note')}),
        ('付款给供应商', {'fields': ('due_date', 'paid_amount'),
                          'description': '已付金额由「供应商付款」记录自动汇总；'
                                         '在下面登记付款后会自动更新。'}),
    )

    @admin.display(description='付款状态')
    def pay_state(self, obj):
        label = obj.payment_status_label
        if obj.is_overdue:
            return f'{label}（逾期 {obj.overdue_days} 天）'
        return label or '-'

    @admin.display(description='供应商联系人')
    def supplier_contact(self, obj):
        if not obj.supplier:
            return '-'
        s = obj.supplier
        parts = [p for p in [s.contact_person, s.phone] if p]
        return ' / '.join(parts) if parts else '-'

    @admin.display(description='明细数')
    def line_count(self, obj):
        return obj.lines.count()

    def save_model(self, request, obj, form, change):
        if not obj.order_no:
            from .models import DocSequence
            obj.order_no = DocSequence.next_no('RK')
        super().save_model(request, obj, form, change)

    def save_formset(self, request, form, formset, change):
        """
        保存明细后写库存台账。

        新建时整单入库。改单时明细的物料/数量是只读的（见 InboundLineInline），
        只能改单价和备注，不涉及库存，所以不再记流水。
        要改数量请到前台「物料入库 → 编辑单据」，那里会按差额补记「入库更正」。
        """
        from .models import StockLedger

        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for inst in instances:
            inst.save()
        formset.save_m2m()

        if not change and formset.instances:
            StockLedger.apply_inbound(
                form.instance, formset.instances, operator=request.user
            )


class OutboundLineInline(admin.TabularInline):
    model = OutboundLine
    extra = 1
    fields = ('item', 'quantity', 'unit_price', 'remark')


@admin.register(OutboundOrder)
class OutboundOrderAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('order_no', 'outbound_type', 'outbound_date', 'project',
                    'customer', 'delivery_no', 'total_qty', 'total_amount')
    list_filter = ('outbound_type', 'outbound_date', 'project', 'customer')
    search_fields = ('order_no', 'usage_note', 'project__name',
                     'customer__name', 'delivery_no')
    date_hierarchy = 'outbound_date'
    inlines = [OutboundLineInline]
    readonly_fields = ('order_no',)
    fieldsets = (
        ('单据', {'fields': ('order_no', 'outbound_type', 'outbound_date', 'operator')}),
        ('领料出库（项目、客户均可选填）', {
            'fields': ('project', 'customer', 'device', 'receiver', 'usage_note'),
            'description': '领料时知道用在哪就填，临时领用可以留空；'
                           '销售出库请用「销售 → 送货单」开单。',
        }),
    )

    def has_add_permission(self, request):
        # 销售送货单请走前台「销售 → 新建送货单」，避免在旧后台开出没金额的单
        return super().has_add_permission(request)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # 设备下拉框限定为所选项目下的设备
        if db_field.name == 'device':
            kwargs['queryset'] = __import__(
                'projects.models', fromlist=['ProjectDevice']
            ).ProjectDevice.objects.select_related('project').all()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not obj.order_no:
            from .models import DocSequence
            obj.order_no = DocSequence.next_no('CK')
        obj.outbound_type = OutboundKind.PROJECT
        if not obj.operator_id:
            obj.operator = request.user
        super().save_model(request, obj, form, change)

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for inst in instances:
            inst.save()
        formset.save_m2m()

        if not change and formset.instances:
            from .models import StockLedger
            StockLedger.apply_outbound(
                form.instance, formset.instances, operator=request.user
            )


@admin.register(StockLedger)
class StockLedgerAdmin(admin.ModelAdmin):
    list_display = ('id', 'item', 'change_qty', 'balance_after',
                    'ledger_type', 'ref_no', 'operator', 'created_at')
    list_filter = ('ledger_type', 'created_at')
    search_fields = ('item__name', 'item__code', 'ref_no', 'note')
    date_hierarchy = 'created_at'
    readonly_fields = ('item', 'change_qty', 'balance_after', 'ledger_type',
                       'ref_type', 'ref_id', 'ref_no', 'operator', 'created_at')

    def has_add_permission(self, request):
        # 台账只能由单据产生，禁止手工新增
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        # 禁止删除台账，保证账实一致
        return False


@admin.register(DocSequence)
class DocSequenceAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('prefix', 'day', 'last_no')


# ======================================================================
# 客户 / 成品配方 / 组装单 / 收款
# ======================================================================
@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ('name', 'short_name', 'contact_person', 'phone',
                    'mobile', 'payment_terms', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('name', 'short_name', 'contact_person', 'phone',
                     'mobile', 'address')
    fieldsets = (
        ('基本信息', {'fields': ('code', 'name', 'short_name', 'is_active')}),
        ('联系人', {'fields': ('contact_person', 'phone', 'mobile', 'email')}),
        ('收货与结算', {'fields': ('address', 'delivery_address', 'payment_terms',
                                   'bank_info', 'tax_no')}),
        ('备注', {'fields': ('note',)}),
    )

@admin.register(AssemblyOrder)
class AssemblyOrderAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('order_no', 'assemble_date', 'product', 'quantity',
                    'project', 'unit_cost', 'operator')
    list_filter = ('assemble_date', 'product')
    search_fields = ('order_no', 'product__name', 'note')
    date_hierarchy = 'assemble_date'
    readonly_fields = ('order_no',)
    fields = ('order_no', 'product', 'quantity', 'project', 'assemble_date',
              'unit_cost', 'operator', 'note')
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if not obj.order_no:
            obj.order_no = DocSequence.next_no('ZZ')
        if not obj.operator_id:
            obj.operator = request.user
        if obj.unit_cost is None:
            obj.unit_cost = obj.calc_unit_cost()
        super().save_model(request, obj, form, change)

@admin.register(Receipt)
class ReceiptAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('order', 'receipt_date', 'amount', 'method', 'operator')
    list_filter = ('receipt_date', 'method')
    search_fields = ('order__delivery_no', 'order__customer__name', 'note')


@admin.register(SupplierPayment)
class SupplierPaymentAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('id', 'order', 'pay_date', 'amount', 'method',
                    'operator', 'created_at')
    list_filter = ('pay_date', 'method')
    search_fields = ('order__order_no', 'order__supplier__name', 'note')
    date_hierarchy = 'pay_date'
    list_select_related = ('order', 'order__supplier', 'operator')
    autocomplete_fields = ()

    def save_model(self, request, obj, form, change):
        if not obj.operator_id:
            obj.operator = request.user
        super().save_model(request, obj, form, change)
        # 保存后重算该入库单的已付金额
        from django.db.models import Sum
        from .models import SupplierPayment as SP
        total = (SP.objects.filter(order=obj.order)
                 .aggregate(s=Sum('amount'))['s'] or 0)
        obj.order.paid_amount = total
        obj.order.save(update_fields=['paid_amount'])

    def delete_model(self, request, obj):
        order = obj.order
        super().delete_model(request, obj)
        from django.db.models import Sum
        from .models import SupplierPayment as SP
        total = (SP.objects.filter(order=order)
                 .aggregate(s=Sum('amount'))['s'] or 0)
        order.paid_amount = total
        order.save(update_fields=['paid_amount'])
