"""Tests for extended Asset fields, filters, views, and Leapcodes inventory import."""

import io
import re
from pathlib import Path

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from asset.filters import AssetFilter
from asset.models import Asset, AssetAssignment, AssetCategory, AssetLot
from base.models import Department
from horilla.testkit import make_company, make_employee, make_user

HX = {"HTTP_HX_REQUEST": "true"}


class LeapcodesAssetExtensionTests(TestCase):
    def setUp(self):
        self.company = make_company("Leapcodes")
        self.user = make_user("lc-admin", password="pw", is_superuser=True)
        self.admin_emp = make_employee(
            company=self.company,
            email="admin@leapcodes.com",
            first_name="Admin",
            last_name="User",
            user=self.user,
        )
        self.dept = Department.objects.create(department="Development")
        self.category = AssetCategory.objects.create(asset_category_name="Laptop")
        self.client.force_login(self.user)

    def test_form_and_detail_expose_hardware_and_location_fields(self):
        form_html = self.client.get(reverse("asset-creation-new"), **HX).content.decode()
        self.assertIn("Hardware Specifications", form_html)
        self.assertIn("Location &amp; Bulk Stock", form_html)
        for field_name in (
            "brand",
            "model_name",
            "serial_number",
            "processor",
            "ram",
            "graphics_card",
            "storage",
            "operating_system",
            "os_activation",
            "department",
            "location",
            "quantity",
            "is_bulk",
            "parent_asset",
            "secondary_asset_id",
        ):
            self.assertIn(f'name="{field_name}"', form_html)

        self.client.post(
            reverse("asset-creation-new"),
            {
                "asset_name": "Lenovo IdeaPad Slim 3",
                "asset_tracking_id": "LC/LENOVO/LAP/DEV/099/2026-27",
                "secondary_asset_id": "LC/DEV/LAP/LENOVO/099/2026-27",
                "asset_category_id": str(self.category.pk),
                "asset_status": "Available",
                "asset_purchase_date": "2026-04-01",
                "asset_purchase_cost": "55000",
                "brand": "Lenovo",
                "model_name": "IdeaPad Slim 3",
                "serial_number": "SN-TEST-099",
                "processor": "i5-13420H",
                "ram": "16 GB",
                "graphics_card": "128 MB",
                "storage": "500 GB",
                "operating_system": "Windows 11 Pro",
                "os_activation": "Activated",
                "department": str(self.dept.pk),
                "location": "Leapcodes Office",
                "quantity": "1",
            },
            **HX,
        )
        asset = Asset.objects.get(serial_number="SN-TEST-099")
        detail_html = self.client.get(
            reverse("asset-information", kwargs={"pk": asset.pk}), **HX
        ).content.decode()
        for expected in ("SN-TEST-099", "Lenovo", "i5-13420H", "Development", "Leapcodes Office"):
            self.assertIn(expected, detail_html)

    def test_optional_employee_assignment_on_category_create_and_update(self):
        emp_two = make_employee(
            company=self.company,
            email="emp2@leapcodes.com",
            first_name="Second",
            last_name="Employee",
        )
        create_url = reverse("asset-creation", args=[self.category.pk])
        form_html = self.client.get(create_url, **HX).content.decode()
        self.assertIn('name="assigned_to_employee"', form_html)
        self.assertIn("oh-select-2", form_html)
        self.assertIn("Unassigned / Available Stock", form_html)
        self.assertRegex(form_html, rf'<option[^>]*value="{self.category.pk}"[^>]*selected')
        self.assertNotRegex(
            form_html,
            r'<option[^>]*value=""[^>]*disabled[^>]*>[^<]*Unassigned / Available Stock',
        )

        # 1. Create with employee selected -> In use + active AssetAssignment
        self.client.post(
            create_url,
            {
                "asset_name": "Assigned ThinkPad",
                "asset_tracking_id": "LC/LENOVO/LAP/DEV/777/2026-27",
                "asset_category_id": str(self.category.pk),
                "asset_status": "Available",
                "assigned_to_employee": str(self.admin_emp.pk),
                "asset_purchase_date": "2026-04-01",
                "asset_purchase_cost": "45000",
                "quantity": "1",
            },
            **HX,
        )
        asset = Asset.objects.get(asset_tracking_id="LC/LENOVO/LAP/DEV/777/2026-27")
        self.assertEqual(asset.asset_status, "In use")
        self.assertEqual(asset.owner, self.admin_emp)
        self.assertTrue(
            AssetAssignment.objects.filter(
                asset_id=asset,
                assigned_to_employee_id=self.admin_emp,
                return_date__isnull=True,
            ).exists()
        )

        # 2. Edit modal pre-populates assigned_to_employee, reassigns, then clears to Available
        update_url = reverse("asset-update", kwargs={"pk": asset.pk})
        edit_html = self.client.get(update_url, **HX).content.decode()
        self.assertRegex(edit_html, rf'<option[^>]*value="{self.admin_emp.pk}"[^>]*selected')

        self.client.post(
            update_url,
            {
                "asset_name": "Assigned ThinkPad",
                "asset_tracking_id": "LC/LENOVO/LAP/DEV/777/2026-27",
                "asset_category_id": str(self.category.pk),
                "asset_status": "In use",
                "assigned_to_employee": str(emp_two.pk),
                "asset_purchase_date": "2026-04-01",
                "asset_purchase_cost": "45000",
                "quantity": "1",
            },
            **HX,
        )
        asset.refresh_from_db()
        self.assertEqual(asset.owner, emp_two)
        self.assertEqual(
            AssetAssignment.objects.filter(asset_id=asset, return_date__isnull=True).count(),
            1,
        )
        self.assertEqual(
            AssetAssignment.objects.get(
                asset_id=asset, return_date__isnull=True
            ).assigned_to_employee_id,
            emp_two,
        )

        # 3. Clear assigned_to_employee -> closes assignment and restores Available
        self.client.post(
            update_url,
            {
                "asset_name": "Assigned ThinkPad",
                "asset_tracking_id": "LC/LENOVO/LAP/DEV/777/2026-27",
                "asset_category_id": str(self.category.pk),
                "asset_status": "In use",
                "assigned_to_employee": "",
                "asset_purchase_date": "2026-04-01",
                "asset_purchase_cost": "45000",
                "quantity": "1",
            },
            **HX,
        )
        asset.refresh_from_db()
        self.assertEqual(asset.asset_status, "Available")
        self.assertIsNone(asset.owner)
        self.assertFalse(
            AssetAssignment.objects.filter(asset_id=asset, return_date__isnull=True).exists()
        )

    def test_asset_category_optional_employee_ui_and_asset_prefill(self):
        # 1. Category creation form exposes Employee Name (Optional) and saves blank
        cat_create_url = reverse("asset-category-creation")
        cat_form_html = self.client.get(cat_create_url, **HX).content.decode()
        self.assertIn('name="assigned_to_employee"', cat_form_html)
        self.assertIn("Employee Name (Optional)", cat_form_html)
        self.assertIn("--- Optional: Select Employee ---", cat_form_html)
        self.assertIn("oh-select-2", cat_form_html)

        self.client.post(
            cat_create_url,
            {
                "asset_category_name": "Shared Stock",
                "asset_category_description": "Category without employee",
                "assigned_to_employee": "",
            },
            **HX,
        )
        shared_cat = AssetCategory.objects.get(asset_category_name="Shared Stock")
        self.assertIsNone(shared_cat.assigned_to_employee)

        # 2. Category can be created/updated with an Employee selected
        self.client.post(
            cat_create_url,
            {
                "asset_category_name": "Executive Devices",
                "asset_category_description": "Assigned to Admin",
                "assigned_to_employee": str(self.admin_emp.pk),
            },
            **HX,
        )
        exec_cat = AssetCategory.objects.get(asset_category_name="Executive Devices")
        self.assertEqual(exec_cat.assigned_to_employee, self.admin_emp)

        # 3. Category list displays employee badge (and Unassigned when None)
        Asset.objects.create(
            asset_name="Exec Tablet",
            asset_tracking_id="LC/TAB/001",
            asset_category_id=exec_cat,
            asset_purchase_date="2026-04-01",
            asset_purchase_cost="30000",
        )
        Asset.objects.create(
            asset_name="Spare Cable",
            asset_tracking_id="LC/CAB/001",
            asset_category_id=shared_cat,
            asset_purchase_date="2026-04-01",
            asset_purchase_cost="500",
        )
        list_html = self.client.get(
            reverse("asset-category-list") + "?nested_fields=asset_category_id", **HX
        ).content.decode()
        self.assertIn(self.admin_emp.get_full_name(), list_html)
        self.assertIn("Unassigned", list_html)

        # 4. Opening Asset Creation under Executive Devices pre-fills assigned_to_employee
        asset_modal_html = self.client.get(
            reverse("asset-creation", args=[exec_cat.pk]), **HX
        ).content.decode()
        self.assertRegex(
            asset_modal_html, rf'<option[^>]*value="{self.admin_emp.pk}"[^>]*selected'
        )

        # 5. Category update can clear assigned_to_employee back to None
        self.client.post(
            reverse("asset-category-update", kwargs={"pk": exec_cat.pk}),
            {
                "asset_category_name": "Executive Devices",
                "asset_category_description": "Cleared employee",
                "assigned_to_employee": "",
            },
            **HX,
        )
        exec_cat.refresh_from_db()
        self.assertIsNone(exec_cat.assigned_to_employee)

    def test_quick_assign_modal_and_django_admin_assignment(self):
        emp_two = make_employee(
            company=self.company,
            email="admin-emp2@leapcodes.com",
            first_name="AdminTwo",
            last_name="User",
        )
        asset = Asset.objects.create(
            asset_name="Admin Test Laptop",
            asset_tracking_id="LC/TEST/ADM/001",
            asset_category_id=self.category,
            asset_purchase_date="2026-04-01",
            asset_purchase_cost="40000",
        )

        # 1. Quick-assign modal route opens and assigns / changes user
        assign_url = reverse("asset-assign-employee", kwargs={"pk": asset.pk})
        modal_html = self.client.get(assign_url, **HX).content.decode()
        self.assertIn('name="assigned_to_employee"', modal_html)
        self.assertIn("oh-select-2", modal_html)

        self.client.post(
            assign_url, {"assigned_to_employee": str(emp_two.pk)}, **HX
        )
        asset.refresh_from_db()
        self.assertEqual(asset.owner, emp_two)
        self.assertEqual(asset.asset_status, "In use")
        list_html = self.client.get(
            reverse("asset-category-list") + "?nested_fields=asset_category_id", **HX
        ).content.decode()
        self.assertIn("AdminTwo User", list_html)
        self.assertIn(assign_url, list_html)

        # 2. Django Admin changelist & change views for Asset and AssetCategory
        cat_admin_res = self.client.get(reverse("admin:asset_assetcategory_changelist"))
        self.assertEqual(cat_admin_res.status_code, 200)
        asset_admin_res = self.client.get(reverse("admin:asset_asset_changelist"))
        self.assertEqual(asset_admin_res.status_code, 200)
        asset_change_res = self.client.get(
            reverse("admin:asset_asset_change", args=[asset.pk])
        )
        self.assertEqual(asset_change_res.status_code, 200)
        self.assertIn('name="owner"', asset_change_res.content.decode())

        # Reassign owner via Django Admin change view -> syncs AssetAssignment
        post_data = {
            "asset_name": asset.asset_name,
            "owner": str(self.admin_emp.pk),
            "asset_tracking_id": asset.asset_tracking_id,
            "asset_purchase_date": "2026-04-01",
            "asset_purchase_cost": "40000.00",
            "asset_category_id": str(self.category.pk),
            "asset_status": "In use",
            "quantity": "1",
            "notify_before": "1",
            "os_activation": "N/A",
        }
        admin_post = self.client.post(
            reverse("admin:asset_asset_change", args=[asset.pk]), post_data
        )
        self.assertIn(admin_post.status_code, (200, 302))
        asset.refresh_from_db()
        self.assertEqual(asset.owner, self.admin_emp)
        self.assertTrue(
            AssetAssignment.objects.filter(
                asset_id=asset,
                assigned_to_employee_id=self.admin_emp,
                return_date__isnull=True,
            ).exists()
        )

    def test_asset_filter_supports_serial_brand_department_and_location(self):
        Asset.objects.create(
            asset_name="Acer Monitor",
            asset_tracking_id="LC/MON/TEST/001",
            asset_category_id=self.category,
            asset_purchase_date="2026-04-01",
            asset_purchase_cost="12000",
            brand="Acer",
            serial_number="ACER-SN-1",
            department=self.dept,
            location="Server Rack",
        )
        self.assertEqual(
            AssetFilter({"serial_number": "ACER-SN"}, queryset=Asset.objects.all()).qs.count(),
            1,
        )
        self.assertEqual(
            AssetFilter({"brand": "Acer"}, queryset=Asset.objects.all()).qs.count(),
            1,
        )
        self.assertEqual(
            AssetFilter({"department": str(self.dept.pk)}, queryset=Asset.objects.all()).qs.count(),
            1,
        )
        self.assertEqual(
            AssetFilter({"location": "Rack"}, queryset=Asset.objects.all()).qs.count(),
            1,
        )
        self.assertEqual(
            AssetFilter({"search": "ACER-SN-1"}, queryset=Asset.objects.all()).qs.count(),
            1,
        )


class ImportLeapcodesAssetsCommandTests(TestCase):
    def setUp(self):
        self.company = make_company("Leapcodes")
        admin_user = make_user("import-admin", password="pw", is_superuser=True)
        make_employee(
            company=self.company,
            email="admin@leapcodes.com",
            first_name="Admin",
            last_name="User",
            user=admin_user,
        )
        # Seed a few employees matching email & alias variants
        self.akhil = make_employee(
            company=self.company,
            email="akhil.sudhir@leapcodes.com",
            first_name="Akhil",
            last_name="Sudhir",
        )
        self.jithu = make_employee(
            company=self.company,
            email="jithu@leapcodes.com",
            first_name="Jithu",
            last_name="Jijil",
        )
        self.gopal = make_employee(
            company=self.company,
            email="gopal.krishna@leapcodes.com",
            first_name="A Gopal",
            last_name="Krishna",
        )
        self.harikrishnan = make_employee(
            company=self.company,
            email="harikrishnan@leapcodes.com",
            first_name="Harikrishnan",
            last_name="N R",
        )

    def test_dry_run_rolls_back_all_changes(self):
        out = io.StringIO()
        call_command("import_leapcodes_assets", dry_run=True, stdout=out)
        output = out.getvalue()
        self.assertIn("DRY RUN (ROLLED BACK)", output)
        self.assertEqual(Asset.objects.count(), 0)
        self.assertEqual(AssetCategory.objects.count(), 0)

    def test_live_import_is_idempotent_and_handles_anomalies(self):
        out = io.StringIO()
        call_command("import_leapcodes_assets", stdout=out)
        output = out.getvalue()

        # Categories & Lot created
        self.assertTrue(AssetCategory.objects.filter(asset_category_name="Laptop").exists())
        self.assertTrue(AssetCategory.objects.filter(asset_category_name="CCTV & Surveillance").exists())
        self.assertTrue(AssetLot.objects.filter(lot_number="LOT-2026-27").exists())

        # Canonical Type 1 Asset ID & Type 2 secondary_asset_id & Accer -> Acer normalization
        akhil_laptop = Asset.objects.get(asset_tracking_id="LC/ACER/LAP/SMM/001/2026-27")
        self.assertEqual(akhil_laptop.brand, "Acer")
        self.assertEqual(akhil_laptop.serial_number, "UN34ESI00550501F270700")
        self.assertEqual(akhil_laptop.owner, self.akhil)
        self.assertEqual(akhil_laptop.asset_status, "In use")
        self.assertTrue(
            AssetAssignment.objects.filter(
                asset_id=akhil_laptop,
                assigned_to_employee_id=self.akhil,
                return_date__isnull=True,
            ).exists()
        )

        # Bundled mouse linked to parent laptop & assigned to same employee
        akhil_mouse = Asset.objects.get(asset_tracking_id="LC-MOU-SMM-001-2026")
        self.assertEqual(akhil_mouse.parent_asset, akhil_laptop)
        self.assertEqual(akhil_mouse.owner, self.akhil)

        # Alias matching + conflict resolution prioritizing Asset Register / DESKTOP
        jithu_laptop = Asset.objects.get(asset_tracking_id="LC/LENOVO/LAP/DEV/007/2026-27")
        self.assertEqual(jithu_laptop.owner, self.jithu)

        gopal_laptop = Asset.objects.get(asset_tracking_id="LC/LENOVO/LAP/INF/012/2026-27")
        self.assertEqual(gopal_laptop.serial_number, "PG04XZH9")
        self.assertEqual(gopal_laptop.owner, self.gopal)

        mac_pro = Asset.objects.get(serial_number="GL74502K3H")
        self.assertEqual(mac_pro.owner, self.harikrishnan)
        self.assertIn("GL74502K3H", output)
        self.assertIn("PG04XZH9", output)

        # Facility/stock assets including External Hard Disk both tables & Printer
        printer = Asset.objects.get(serial_number="CNBRT2J5DP")
        self.assertEqual(printer.brand, "HP")
        cctv = Asset.objects.get(asset_tracking_id="LC/CCTV/002/2026-27")
        self.assertTrue(cctv.is_bulk)
        self.assertEqual(cctv.quantity, 8)
        self.assertTrue(Asset.objects.filter(asset_tracking_id="LC/EXT/R07/2026-27").exists())

        first_count = Asset.objects.count()
        # Re-run live import -> strict idempotency (0 new assets created)
        out2 = io.StringIO()
        call_command("import_leapcodes_assets", stdout=out2)
        self.assertEqual(Asset.objects.count(), first_count)
        self.assertIn("Assets created         : 0", out2.getvalue())

    def test_horilla_ui_export_excel_imports_cleanly(self):
        import pandas as pd
        from asset.views import (
            ASSET_EXPORT_COLUMNS,
            ASSET_IMPORT_COLUMNS,
            spreadsheetml_asset_import,
        )

        xlsx_path = Path(settings.BASE_DIR) / "leapcodes_assets_horilla_import.xlsx"
        self.assertTrue(xlsx_path.exists())
        df = pd.read_excel(xlsx_path)
        for col in ASSET_IMPORT_COLUMNS:
            self.assertIn(col, df.columns)
        self.assertEqual(
            list(df.columns), [heading for _field, heading in ASSET_EXPORT_COLUMNS]
        )
        created_count, error_rows = spreadsheetml_asset_import(df)
        self.assertEqual(error_rows, [])
        self.assertEqual(created_count, 115)
        self.assertEqual(Asset.objects.count(), 115)
        laptop = Asset.objects.get(asset_tracking_id="LC/LENOVO/LAP/DEV/001/2026-27")
        self.assertEqual(laptop.brand, "Lenovo")
        self.assertEqual(laptop.serial_number, "PF54XLC5")
        mouse = Asset.objects.get(asset_tracking_id="LC-MOU-DEV-001-2026")
        self.assertEqual(mouse.parent_asset, laptop)

    def test_asset_export_endpoint_includes_all_details_and_reimports(self):
        import pandas as pd
        from asset.views import ASSET_EXPORT_COLUMNS, spreadsheetml_asset_import

        dept = Department.objects.create(department="Engineering")
        cat = AssetCategory.objects.create(asset_category_name="Laptop")
        lot = AssetLot.objects.create(lot_number="LOT-EXPORT")
        parent = Asset.objects.create(
            asset_name="Export Laptop",
            asset_tracking_id="LC/EXP/001",
            secondary_asset_id="LC/EXP/001/B",
            asset_category_id=cat,
            asset_lot_number_id=lot,
            asset_purchase_date="2026-04-01",
            asset_purchase_cost="65000",
            brand="Lenovo",
            model_name="ThinkPad",
            serial_number="SN-EXP-001",
            processor="i7-1365U",
            ram="16 GB",
            graphics_card="Iris Xe",
            storage="512 GB",
            operating_system="Windows 11 Pro",
            os_activation="Activated",
            department=dept,
            location="Leapcodes Office",
            quantity=1,
            is_bulk=False,
            owner=self.akhil,
        )
        Asset.objects.create(
            asset_name="Export Mouse",
            asset_tracking_id="LC/EXP/MOU/001",
            asset_category_id=cat,
            asset_lot_number_id=lot,
            asset_purchase_date="2026-04-01",
            asset_purchase_cost="500",
            parent_asset=parent,
            owner=self.akhil,
            quantity=2,
            is_bulk=True,
        )

        admin_user = make_employee(
            company=self.company,
            email="exp-admin@leapcodes.com",
            first_name="Exp",
            last_name="Admin",
            user=make_user("exp-admin", password="pw", is_superuser=True),
        ).employee_user_id
        self.client.force_login(admin_user)

        resp = self.client.post(reverse("asset-export-excel"), {"ids": "[]"})
        self.assertEqual(resp.status_code, 200)
        df = pd.read_excel(io.BytesIO(resp.content))
        expected_headers = [heading for _f, heading in ASSET_EXPORT_COLUMNS]
        self.assertEqual(list(df.columns), expected_headers)
        row = df[df["Serial No."] == "LC/EXP/001"].iloc[0]
        self.assertEqual(row["Company / Brand"], "Lenovo")
        self.assertEqual(row["Processor"], "i7-1365U")
        self.assertEqual(row["Assigned To"], "Akhil Sudhir")
        self.assertEqual(row["Department"], "Engineering")

        # Wipe and re-import via spreadsheetml_asset_import -> all details restored
        Asset.objects.all().delete()
        # Sort so parent appears before child just like export script
        df = df.sort_values(by="Parent Asset", na_position="first")
        created_count, error_rows = spreadsheetml_asset_import(df)
        self.assertEqual(error_rows, [])
        self.assertEqual(created_count, 2)
        restored = Asset.objects.get(asset_tracking_id="LC/EXP/001")
        self.assertEqual(restored.brand, "Lenovo")
        self.assertEqual(restored.processor, "i7-1365U")
        self.assertEqual(restored.owner, self.akhil)
        self.assertEqual(restored.department.department, "Engineering")
        restored_child = Asset.objects.get(asset_tracking_id="LC/EXP/MOU/001")
        self.assertEqual(restored_child.parent_asset, restored)
        self.assertTrue(restored_child.is_bulk)
        self.assertEqual(restored_child.quantity, 2)
