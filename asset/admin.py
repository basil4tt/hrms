"""
admin.py

Django admin configuration for Asset Management models, including
employee assignment support on Asset and AssetCategory.
"""

from django.contrib import admin

from asset.forms import sync_asset_employee_assignment

from .models import (
    Asset,
    AssetAssignment,
    AssetCategory,
    AssetDocuments,
    AssetItem,
    AssetLot,
    AssetReport,
    AssetRequest,
)


@admin.register(AssetCategory)
class AssetCategoryAdmin(admin.ModelAdmin):
    list_display = (
        "asset_category_name",
        "assigned_to_employee",
        "asset_category_description",
        "is_active",
    )
    list_editable = ("assigned_to_employee",)
    list_filter = ("assigned_to_employee", "is_active")
    search_fields = (
        "asset_category_name",
        "asset_category_description",
        "assigned_to_employee__employee_first_name",
        "assigned_to_employee__employee_last_name",
    )
    autocomplete_fields = ("assigned_to_employee",)


@admin.register(Asset)
class AssetAdmin(admin.ModelAdmin):
    list_display = (
        "asset_tracking_id",
        "asset_name",
        "asset_category_id",
        "owner",
        "asset_status",
        "brand",
        "serial_number",
        "department",
        "location",
    )
    list_editable = ("owner",)
    list_filter = (
        "asset_status",
        "asset_category_id",
        "brand",
        "department",
        "location",
        "is_bulk",
        "os_activation",
    )
    search_fields = (
        "asset_tracking_id",
        "secondary_asset_id",
        "asset_name",
        "serial_number",
        "brand",
        "model_name",
        "owner__employee_first_name",
        "owner__employee_last_name",
        "owner__email",
    )
    autocomplete_fields = ("owner", "asset_category_id", "parent_asset")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.owner_id is not None or "owner" in form.changed_data:
            sync_asset_employee_assignment(
                obj,
                obj.owner,
                assigned_by=getattr(request.user, "employee_get", None),
            )


@admin.register(AssetLot)
class AssetLotAdmin(admin.ModelAdmin):
    list_display = ("lot_number", "lot_description", "is_active")
    search_fields = ("lot_number", "lot_description")


@admin.register(AssetItem)
class AssetItemAdmin(admin.ModelAdmin):
    list_display = ("tracking_id", "asset_id", "status")
    list_filter = ("status",)
    search_fields = ("tracking_id", "asset_id__asset_name", "asset_id__asset_tracking_id")


@admin.register(AssetAssignment)
class AssetAssignmentAdmin(admin.ModelAdmin):
    list_display = (
        "asset_id",
        "assigned_to_employee_id",
        "assigned_date",
        "return_date",
        "return_status",
    )
    list_filter = ("return_status", "assigned_date")
    search_fields = (
        "asset_id__asset_name",
        "asset_id__asset_tracking_id",
        "assigned_to_employee_id__employee_first_name",
        "assigned_to_employee_id__employee_last_name",
    )
    autocomplete_fields = ("asset_id", "assigned_to_employee_id", "assigned_by_employee_id")


admin.site.register(AssetRequest)
admin.site.register(AssetReport)
admin.site.register(AssetDocuments)
