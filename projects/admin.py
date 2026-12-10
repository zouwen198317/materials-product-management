from accounts.admin_guards import PostedRecordReadOnly
from django.contrib import admin
from django.db.models import Sum

from .models import (Project, ProjectDevice, ProjectDocument,
                     ProjectInvoice)


class ProjectDeviceInline(admin.TabularInline):
    model = ProjectDevice
    extra = 0
    fields = ('code', 'name', 'model', 'location', 'note')


class ProjectInvoiceInline(PostedRecordReadOnly, admin.TabularInline):
    model = ProjectInvoice
    extra = 0
    fields = ('invoice_date', 'amount', 'invoice_no', 'invoice_type', 'note')


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ('kind', 'code', 'name', 'customer', 'manager', 'status',
                    'contract_amount', 'paid_amount', 'invoiced_amount',
                    'start_date', 'end_date', 'device_count')
    list_filter = ('kind', 'status', 'customer')
    search_fields = ('code', 'name', 'description', 'customer__name')
    filter_horizontal = ('members',)
    inlines = [ProjectDeviceInline, ProjectInvoiceInline]
    fieldsets = (
        ('基本信息', {'fields': ('kind', 'code', 'name', 'description',
                                 'customer')}),
        ('人员', {'fields': ('manager', 'members')}),
        ('进度', {'fields': ('status', 'start_date', 'end_date')}),
        ('合同与回款（金额敏感）', {
            'fields': ('contract_amount', 'paid_amount', 'invoiced_amount'),
            'description': '已开票金额由下面的开票记录自动汇总；'
                           '已收金额在项目详情页登记收款后更新。',
        }),
        ('其他', {'fields': ('note',)}),
    )

    @admin.display(description='设备数')
    def device_count(self, obj):
        return obj.devices.count()

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        if formset.model is ProjectInvoice:
            total = (form.instance.invoices.aggregate(s=Sum('amount'))['s']
                     or 0)
            form.instance.invoiced_amount = total
            form.instance.save(update_fields=['invoiced_amount'])


@admin.register(ProjectDevice)
class ProjectDeviceAdmin(admin.ModelAdmin):
    list_display = ('project', 'code', 'name', 'model', 'location')
    list_filter = ('project',)
    search_fields = ('code', 'name', 'model')


@admin.register(ProjectInvoice)
class ProjectInvoiceAdmin(PostedRecordReadOnly, admin.ModelAdmin):
    list_display = ('project', 'invoice_date', 'amount', 'invoice_no',
                    'invoice_type', 'operator')
    list_filter = ('invoice_date', 'invoice_type')
    search_fields = ('project__code', 'project__name', 'invoice_no', 'note')
    date_hierarchy = 'invoice_date'
    list_select_related = ('project', 'operator')

    def save_model(self, request, obj, form, change):
        if not obj.operator_id:
            obj.operator = request.user
        super().save_model(request, obj, form, change)
        total = obj.project.invoices.aggregate(s=Sum('amount'))['s'] or 0
        obj.project.invoiced_amount = total
        obj.project.save(update_fields=['invoiced_amount'])

    def delete_model(self, request, obj):
        project = obj.project
        super().delete_model(request, obj)
        total = project.invoices.aggregate(s=Sum('amount'))['s'] or 0
        project.invoiced_amount = total
        project.save(update_fields=['invoiced_amount'])


@admin.register(ProjectDocument)
class ProjectDocumentAdmin(admin.ModelAdmin):
    list_display = ('project', 'doc_type', 'display_title', 'version',
                    'uploaded_by', 'uploaded_at')
    list_filter = ('doc_type', 'uploaded_at')
    search_fields = ('project__code', 'project__name', 'title', 'note')
    date_hierarchy = 'uploaded_at'
    list_select_related = ('project', 'uploaded_by')
    readonly_fields = ('uploaded_at',)
