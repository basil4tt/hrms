"""
Asset category forms
"""

from typing import Any

from django import forms
from django.contrib import messages
from django.db.models import Count, IntegerField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _

from asset.cbv.asset_batch_no import DynamicCreateBatchNo
from asset.filters import AssetFilter
from asset.forms import (
    AssetAssignEmployeeForm,
    AssetCategoryForm,
    AssetForm,
    AssetReportForm,
    sync_asset_employee_assignment,
)
from asset.models import Asset, AssetCategory, AssetDocuments, AssetItem, AssetReport
from base.methods import has_export_access
from horilla_views.cbv_methods import (
    hx_request_required,
    login_required,
    permission_required,
)
from horilla_views.generic.cbv.views import (
    HorillaFormView,
    HorillaListView,
    HorillaNavView,
)
from horilla_views.views import HorillaDeleteConfirmationView


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.view_assetcategory"), name="dispatch")
class AssetCategoryFormView(HorillaFormView):
    """
    form view for create asset category
    """

    form_class = AssetCategoryForm
    model = AssetCategory
    new_display_title = _("Asset Category Creation")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.form.instance.pk:
            self.form_class.verbose_name = _("Asset Category Update")

        return context

    def form_valid(self, form: AssetCategoryForm) -> HttpResponse:
        if form.is_valid():
            if form.instance.pk:
                message = _("Asset category updated successfully")
            else:
                message = _("Asset category created successfully")
            form.save()
            messages.success(self.request, _(message))
            return HttpResponse(
                "<script>$('#genericModal').removeClass('oh-modal--show');$('.filterButton').click();</script>"
            )
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.add_assetcategory"), name="dispatch")
class DynamicCreateAssetCategory(AssetCategoryFormView):
    """
    Creates a category from inside the asset form ("create new" on the Category
    field). Unlike the category page's own form it must not close the modal or
    reload the list: it hands the new category back to the select it came from.
    """

    is_dynamic_create_view = True
    new_display_title = _("Create Asset Category")

    def form_valid(self, form: AssetCategoryForm) -> HttpResponse:
        if form.is_valid():
            form.save()
            messages.success(self.request, _("Asset category created successfully"))
            return self.HttpResponse()
        return super(AssetCategoryFormView, self).form_valid(form)


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.add_asset"), name="dispatch")
class AssetFormView(HorillaFormView):
    """
    form view for create asset
    """

    form_class = AssetForm
    model = Asset
    new_display_title = _("Asset Creation")
    # Category and batch number each offer "create new" beside the existing ones, so an
    # asset can be added without first leaving the form to make its category.
    dynamic_create_fields = [
        ("asset_category_id", DynamicCreateAssetCategory),
        ("asset_lot_number_id", DynamicCreateBatchNo),
    ]
    template_name = "cbv/asset/asset_form.html"

    def get_initial(self):
        """Opened from a category's own "add asset" action: that category is pre-selected."""
        initial = super().get_initial()
        category_id = self.kwargs.get("asset_category_id")
        if category_id:
            initial["asset_category_id"] = category_id
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.form.instance.pk:
            self.form_class.verbose_name = _("Asset Update")
        self.form.structured = self.form.grouped_structured
        return context

    def form_valid(self, form: AssetForm) -> HttpResponse:
        if form.is_valid():
            if form.instance.pk:
                message = _("Asset updated successfully")
            else:
                message = _("Asset created successfully")
            asset = form.save()
            sync_asset_employee_assignment(
                asset,
                form.cleaned_data.get("assigned_to_employee"),
                assigned_by=getattr(self.request.user, "employee_get", None),
            )
            messages.success(self.request, _(message))
            return HttpResponse(
                "<script>$('#genericModal').removeClass('oh-modal--show');$('.filterButton').click();</script>"
            )
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.view_assetcategory"), name="dispatch")
class AssetCategoryDuplicateFormView(HorillaFormView):
    """
    form view for create duplicate asset category
    """

    form_class = AssetCategoryForm
    model = AssetCategory
    new_display_title = _("Asset Category Duplicate")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        original_object = AssetCategory.find(self.kwargs["obj_id"])
        form = self.form_class(instance=original_object)
        for field_name, field in form.fields.items():
            if isinstance(field, forms.CharField):
                if field.initial:
                    initial_value = field.initial
                else:
                    initial_value = f"{form.initial.get(field_name, '')} (copy)"
                form.initial[field_name] = initial_value
                form.fields[field_name].initial = initial_value
        context["form"] = form
        self.form_class.verbose_name = _("Duplicate")
        return context

    def form_valid(self, form: AssetCategoryForm) -> HttpResponse:
        if form.is_valid():
            message = _("Asset category created successfully")
            form.save()
            messages.success(self.request, _(message))
            return HttpResponse(
                "<script>$('#genericModal').removeClass('oh-modal--show');$('.filterButton').click();</script>"
            )
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.view_asset"), name="dispatch")
class AssetDuplicateFormView(HorillaFormView):
    """
    form view for create duplicate for asset
    """

    form_class = AssetForm
    model = Asset
    new_display_title = _("Asset Duplicate")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        original_object = Asset.find(self.kwargs["obj_id"])
        form = self.form_class(instance=original_object)
        form.fields["asset_category_id"].widget = forms.HiddenInput()
        for field_name, field in form.fields.items():
            if field_name in ("serial_number", "assigned_to_employee"):
                form.initial[field_name] = "" if field_name == "serial_number" else None
                field.initial = form.initial[field_name]
                continue
            if isinstance(field, forms.CharField):
                if field.initial:
                    initial_value = field.initial
                elif field_name in ("asset_name", "asset_tracking_id"):
                    initial_value = f"{form.initial.get(field_name, '')} (copy)"
                else:
                    initial_value = form.initial.get(field_name, "")
                form.initial[field_name] = initial_value
                form.fields[field_name].initial = initial_value
        form.structured = form.grouped_structured
        context["form"] = form
        self.form_class.verbose_name = _("Duplicate")
        return context

    def form_valid(self, form: AssetForm) -> HttpResponse:
        if form.is_valid():
            if form.instance.pk:
                message = _("Asset updated successfully")
            else:
                message = _("Asset created successfully")
            asset = form.save()
            sync_asset_employee_assignment(
                asset,
                form.cleaned_data.get("assigned_to_employee"),
                assigned_by=getattr(self.request.user, "employee_get", None),
            )
            messages.success(self.request, _(message))
            return HttpResponse(
                "<script>$('#genericModal').removeClass('oh-modal--show');$('.filterButton').click();</script>"
            )
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
class AssetReportFormView(HorillaFormView):
    """
    form view for create button
    """

    form_class = AssetReportForm
    model = AssetReport
    new_display_title = _("Add Asset Report")

    def get_initial(self) -> dict:
        initial = super().get_initial()
        initial["asset_id"] = self.kwargs.get("asset_id")
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        asset_id = self.kwargs.get("asset_id")
        asset = Asset.objects.filter(id=asset_id)
        self.form.fields["asset_id"].queryset = asset
        return context

    def form_valid(self, form: AssetReportForm) -> HttpResponse:
        if form.is_valid():
            message = _("Asset report added successfully.")
            asset = form.save()
            uploaded_files = form.cleaned_data.get("files")
            if uploaded_files:
                for file in uploaded_files:
                    AssetDocuments.objects.create(asset_report=asset, file=file)
            messages.success(self.request, message)
            return self.HttpResponse()
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.change_asset"), name="dispatch")
class AssetAssignEmployeeFormView(HorillaFormView):
    """Quick modal form view to assign or change the employee of an Asset."""

    form_class = AssetAssignEmployeeForm
    model = Asset
    new_display_title = _("Assign / Change Employee")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.form.instance.pk:
            self.form_class.verbose_name = _(
                f"Assign / Change Employee — {self.form.instance.asset_name}"
            )
        return context

    def form_valid(self, form: AssetAssignEmployeeForm) -> HttpResponse:
        if form.is_valid():
            asset = form.save()
            emp = form.cleaned_data.get("assigned_to_employee")
            sync_asset_employee_assignment(
                asset,
                emp,
                assigned_by=getattr(self.request.user, "employee_get", None),
            )
            message = (
                _("Asset assigned to employee successfully")
                if emp
                else _("Asset moved to unassigned stock successfully")
            )
            messages.success(self.request, message)
            return HttpResponse(
                "<script>$('#genericModal').removeClass('oh-modal--show');$('.filterButton').click();</script>"
            )
        return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.view_asset"), name="dispatch")
class AssetCategoryListView(HorillaListView):
    """
    Grouped list view for assets on the Asset Category page.

    Lists every Asset (unlike asset.cbv.asset.AssetListView, which is
    hard-filtered to one category for the per-category HTMX refresh used by
    the asset CRUD forms) so the standard HorillaListView group-by engine can
    group it by category.
    """

    model = Asset
    filter_class = AssetFilter
    view_id = "asset-category-grouped-list"
    columns = [
        (_("Asset Name"), "asset_name_display"),
        (_("Category"), "asset_category_id"),
        (_("Assigned To"), "assigned_user_col"),
        (_("Brand"), "brand"),
        (_("Serial Number"), "serial_number"),
        (_("Department"), "department"),
        (_("Location"), "location"),
        (_("Status"), "asset_status_col"),
        "asset_tracking_id",
        "asset_lot_number_id",
    ]
    show_filter_tags = True
    bulk_select_option = True
    quick_export = True
    action_method = "action_column"
    accordian_action = "cbv/asset_category/accordion_actions.html"
    # The standard nested group-by (the "Grouped by 1 Category > 2 ..." bar every list in
    # the app uses), over the plain list of assets. Mirrors AssetCategoryNav's own list --
    # the List and the Nav are separate classes, see leave/cbv/leave_requests.py.
    nested_group_by_fields = [
        ("asset_category_id", _("Category")),
        ("owner", _("Assigned To")),
        ("asset_status", _("Status")),
        ("brand", _("Company / Brand")),
        ("department", _("Department")),
        ("location", _("Location")),
        ("asset_lot_number_id", _("Batch Number")),
    ]
    # No UI control on this page ever sets a plain "field=" param (only
    # the nested "Grouped by" breadcrumb, which uses "nested_fields="), but
    # a stray/cached "field=" value (an old bookmark, a stale saved filter)
    # would otherwise fall back to group_by_table.html's per-group
    # accordions -- each with its own short, independently-scrolling
    # header -- instead of nested_group_by_table.html's one shared sticky
    # header spanning every group, same as every other list in the app
    # (e.g. Employee's). Pinning this explicitly guarantees that behavior
    # regardless of what's in the request.
    group_by_template_name = "generic/nested_group_by_table.html"
    header_attrs = {
        "asset_name": "style='width:200px !important;'",
        "action": "style='width:165px !important;'",
    }

    row_status_indications = [
        (
            "yellow--dot",
            _("Available"),
            """
            onclick="
                $('#applyFilter').closest('form').find('[name=expired]').val('');
                $('#applyFilter').closest('form').find('[name=asset_status]').val('Available');
                $('#applyFilter').click();
            "
            """,
        ),
        (
            "blue--dot",
            _("In Use"),
            """
            onclick="
                $('#applyFilter').closest('form').find('[name=expired]').val('');
                $('#applyFilter').closest('form').find('[name=asset_status]').val('In use');
                $('#applyFilter').click();
            "
            """,
        ),
        (
            "gray--dot",
            _("Not Available"),
            """
            onclick="
                $('#applyFilter').closest('form').find('[name=expired]').val('');
                $('#applyFilter').closest('form').find('[name=asset_status]').val('Not-Available');
                $('#applyFilter').click();
            "
            """,
        ),
        (
            "red--dot",
            _("Expired"),
            """
            onclick="
                $('#applyFilter').closest('form').find('[name=asset_status]').val('');
                $('#applyFilter').closest('form').find('[name=expired]').val('true');
                $('#applyFilter').click();
            "
            """,
        ),
    ]
    row_status_class = "{row_status_class}"

    row_attrs = """
        hx-get='{asset_detail}?instance_ids={ordered_ids}'
        hx-target="#genericModalBody"
        data-target="#genericModal"
        data-toggle="oh-modal-toggle"
    """

    def get_queryset(self, queryset=None, filtered=False, *args, **kwargs):
        """
        Return the filtered asset queryset with its category and batch number
        loaded in the same query.

        Parameters:
            queryset (QuerySet, optional): Base queryset to filter.
            filtered (bool): Whether the queryset is already filtered.

        Returns:
            QuerySet: Assets with related rows joined and the count annotated.
        """
        available_items = (
            AssetItem.objects.filter(asset_id=OuterRef("pk"), status="Available")
            .order_by()
            .values("asset_id")
            .annotate(total=Count("pk"))
            .values("total")
        )
        return (
            super()
            .get_queryset(queryset, filtered, *args, **kwargs)
            .select_related(
                "asset_category_id",
                "asset_category_id__assigned_to_employee",
                "owner",
                "asset_lot_number_id",
                "department",
                "parent_asset",
            )
            .annotate(
                annotated_available_count=Coalesce(
                    Subquery(available_items, output_field=IntegerField()),
                    Value(0),
                )
            )
        )

    def get_context_data(self, **kwargs: Any):
        context = super().get_context_data(**kwargs)
        if self.request.user.has_perm("asset.delete_asset"):
            context["bulk_delete_url"] = reverse("asset-bulk-delete")
        return context


@method_decorator(login_required, name="dispatch")
@method_decorator(permission_required("asset.view_asset"), name="dispatch")
class AssetCategoryNav(HorillaNavView):
    """
    nav bar for asset category
    """

    nav_title = _("Asset")
    filter_body_template = "cbv/asset_category/filter.html"
    filter_instance = AssetFilter()
    filter_form_context_name = "form"
    search_swap_target = "#assetCategoryList"
    # Modern slide-over filter panel (generic/horilla_nav.html's own
    # {% if modern_filter %} branch) -- same treatment as every other
    # panel this session. AssetFilter.ajax_fields carries the
    # AJAX-loaded comboboxes this needs.
    modern_filter = True
    # The page opens as the list of assets grouped by Category with the standard nested
    # group-by: levels can be added, changed or removed from the "Grouped by" bar. It is
    # built from the full asset list (the same rows the dashboard counts), not from
    # per-category loads.
    nested_group_by_fields = [
        ("asset_category_id", _("Category")),
        ("owner", _("Assigned To")),
        ("asset_status", _("Status")),
        ("brand", _("Company / Brand")),
        ("department", _("Department")),
        ("location", _("Location")),
        ("asset_lot_number_id", _("Batch Number")),
    ]
    default_group_by = "asset_category_id"

    # Query parameters that are about how the page is laid out, not about what to show.
    NON_FILTER_PARAMS = {
        "nested_fields",
        "field",
        "page",
        "dashboard",
        "filter_applied",
    }

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.search_url = reverse("asset-category-list")
        self.search_in = [
            ("asset_name", _("Name")),
            ("owner", _("Assigned To")),
            ("serial_number", _("Serial Number")),
            ("brand", _("Brand")),
            ("department", _("Department")),
            ("location", _("Location")),
            ("asset_category_id", _("Category")),
        ]
        # Opened with a filter already in the address (the dashboard's KPI cards and charts
        # link here that way): show just the filtered assets. The default grouping is for
        # opening the page on its own.
        if any(
            self.request.GET.get(key)
            for key in self.request.GET
            if key not in self.NON_FILTER_PARAMS
        ):
            self.default_group_by = ""
        self.actions = []
        if self.request.user.has_perm("asset.add_asset"):
            self.create_attrs = f"""
                            data-toggle="oh-modal-toggle"
                            data-target="#genericModal"
                            hx-get="{reverse('asset-creation-new')}"
                            hx-target="#genericModalBody"
                            """
        if self.request.user.has_perm("asset.add_assetcategory"):
            self.actions.append(
                {
                    "action": _("Create Category"),
                    "attrs": f"""
                            data-toggle="oh-modal-toggle"
                            data-target="#genericModal"
                            hx-get="{reverse('asset-category-creation')}"
                            hx-target="#genericModalBody"
                            style="cursor: pointer;"
                        """,
                },
            )
            self.actions.append(
                {
                    "action": _("Import"),
                    "attrs": f"""
                            onclick="getAssetImportTemplate();"
                            data-toggle="oh-modal-toggle"
                            data-target="#objectCreateModal"
                            hx-get="{reverse('asset-import')}"
                            hx-target="#objectCreateModalTarget"
                            style="cursor: pointer;"
                        """,
                },
            )

        if has_export_access(self.request, Asset):
            self.actions.append(
                {
                    "action": _("Export"),
                    "attrs": f"""
                        data-toggle="oh-modal-toggle"
                        data-target="#objectCreateModal"
                        hx-get="{reverse('asset-export-excel')}"
                        hx-target="#objectCreateModalTarget"
                        style="cursor: pointer;"
                    """,
                }
            )
        if self.request.user.has_perm("asset.delete_asset"):
            self.actions.append(
                {
                    "action": _("Bulk Delete"),
                    "attrs": f"""
                        class="oh-dropdown__link--danger js-bulk-delete-assets"
                        data-action="delete"
                        data-delete-url="{reverse('asset-bulk-delete')}"
                        id="bulkDeleteAssets"
                        style="cursor: pointer; color: #dc2626 !important;"
                    """,
                }
            )


class AssetDeleteConfirmationView(HorillaDeleteConfirmationView):
    generic_delete_url_name = "generic-delete-asset-category"

    def post(self, *args, **kwargs):
        super().post(*args, **kwargs)
        # asset-category-view uses `.filterButton` (theme nav may also have `#applyFilter`)
        return HorillaFormView.HttpResponse(targets_to_reload=[".filterButton"])
