from django.contrib import admin

from .models import (
    AcknowledgementTemplate,
    ComposeEmailTemplate,
    EmailFooterSetting,
    FilterRule,
)


@admin.register(FilterRule)
class FilterRuleAdmin(admin.ModelAdmin):
    list_display = ("name", "priority", "action", "enabled", "target_printer")
    list_filter = ("enabled", "action", "sender_match", "subject_match")
    search_fields = ("name", "sender_value", "subject_value")
    ordering = ("priority", "id")


@admin.register(AcknowledgementTemplate)
class AcknowledgementTemplateAdmin(admin.ModelAdmin):
    list_display = ("name", "enabled", "is_default", "updated_at")
    list_filter = ("enabled", "is_default")
    search_fields = ("name", "body")


@admin.register(EmailFooterSetting)
class EmailFooterSettingAdmin(admin.ModelAdmin):
    list_display = ("enabled", "updated_at")
    readonly_fields = ("key", "updated_at")

    def has_add_permission(self, request):
        return not EmailFooterSetting.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ComposeEmailTemplate)
class ComposeEmailTemplateAdmin(admin.ModelAdmin):
    list_display = ("enabled", "updated_at")
    readonly_fields = ("key", "updated_at")

    def has_add_permission(self, request):
        return not ComposeEmailTemplate.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False
