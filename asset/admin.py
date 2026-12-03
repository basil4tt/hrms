"""
admin.py

Django admin configuration for Asset Management models, including
employee assignment support on Asset and AssetCategory.
"""

from django.contrib import admin
from django.contrib.admin import actions as admin_actions
from django.contrib.admin.utils import NestedObjects, unquote
from django.db import router
from django.db.models import Q
from django.template.response import TemplateResponse
from django.utils.translation import gettext_lazy as _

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
    force_delete_assets,
)


def _build_in_use_warning_context(assets):
    """Build warning metadata for Django admin delete confirmation pages."""
    warnings = []
    for asset in assets:
        if asset.has_active_usage() or asset.has_allocations():
            warnings.append(
                {
                    "asset": asset,
                    "in_use": asset.has_active_usage(),
                    "assignees": asset.get_active_assignee_names(),
                    "has_allocations": asset.has_allocations(),
                }
            )
    return {
        "in_use_warnings": warnings,
        "in_use_count": sum(1 for item in warnings if item["in_use"]),
    }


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
    delete_confirmation_template = "admin/asset/asset/delete_confirmation.html"
    delete_selected_confirmation_template = (
        "admin/asset/asset/delete_selected_confirmation.html"
    )

    def get_actions(self, request):
        actions = super().get_actions(request)
        if "delete_selected" in actions:
            _, name, desc = actions["delete_selected"]
            actions["delete_selected"] = (
                self.delete_selected_assets,
                name,
                desc,
            )
        return actions

    @staticmethod
    def delete_selected_assets(modeladmin, request, queryset):
        response = admin_actions.delete_selected(modeladmin, request, queryset)
        if isinstance(response, TemplateResponse) and response.context_data is not None:
            response.context_data.update(_build_in_use_warning_context(list(queryset)))
        return response

    def get_deleted_objects(self, objs, request):
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        if protected and (request.user.is_superuser or self.has_delete_permission(request)):
            asset_ids = [obj.pk for obj in objs]
            using = router.db_for_write(Asset)
            collector = NestedObjects(using=using, origin=objs)
            collector.collect(objs)
            linked_assignment_pks = set(
                AssetAssignment.objects.filter(
                    Q(asset_id_id__in=asset_ids)
                    | Q(asset_item_id__asset_id_id__in=asset_ids)
                ).values_list("pk", flat=True)
            )
            remaining_protected = [
                obj
                for obj in collector.protected
                if not (
                    isinstance(obj, AssetAssignment) and obj.pk in linked_assignment_pks
                )
            ]
            if not remaining_protected:
                protected = []
                perms_needed.discard(AssetAssignment._meta.verbose_name)
                if linked_assignment_pks:
                    key = AssetAssignment._meta.verbose_name_plural
                    model_count[key] = model_count.get(key, 0) + len(
                        linked_assignment_pks
                    )
                    to_delete = list(to_delete) + [
                        f"{AssetAssignment._meta.verbose_name}: {assignment}"
                        for assignment in AssetAssignment.objects.filter(
                            pk__in=linked_assignment_pks
                        )
                    ]
        return to_delete, model_count, perms_needed, protected

    def delete_view(self, request, object_id, extra_context=None):
        obj = self.get_object(request, unquote(object_id))
        context = dict(extra_context or {})
        if obj is not None:
            context.update(_build_in_use_warning_context([obj]))
        return super().delete_view(request, object_id, extra_context=context)

    def delete_model(self, request, obj):
        force_delete_assets([obj])

    def delete_queryset(self, request, queryset):
        force_delete_assets(queryset)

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
