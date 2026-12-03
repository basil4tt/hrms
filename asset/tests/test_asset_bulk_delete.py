"""Tests for single/bulk asset deletion and in-use asset warnings for admins."""

import json

from django.contrib.admin.sites import site
from django.test import TestCase
from django.urls import reverse

from asset.models import Asset, AssetAssignment, AssetCategory
from horilla.testkit import make_company, make_employee, make_user

HX = {"HTTP_HX_REQUEST": "true"}


class AssetBulkAndInUseDeleteTests(TestCase):
    def setUp(self):
        self.company = make_company("Delete Test Co")
        self.admin_user = make_user("asset-del-admin", password="pw", is_superuser=True)
        self.admin_emp = make_employee(
            company=self.company,
            email="asset-del-admin@test.horilla",
            first_name="Admin",
            last_name="User",
            user=self.admin_user,
        )
        self.assignee_user = make_user("asset-holder", password="pw", is_superuser=False)
        self.assignee = make_employee(
            company=self.company,
            email="holder@test.horilla",
            first_name="Jithu",
            last_name="Jiji",
            user=self.assignee_user,
        )
        self.category = AssetCategory.objects.create(asset_category_name="Laptops")

        self.free_asset = Asset.objects.create(
            asset_name="Spare Laptop",
            asset_tracking_id="LC-FREE-001",
            asset_purchase_date="2026-01-01",
            asset_purchase_cost=900,
            asset_category_id=self.category,
            asset_status="Available",
            quantity=1,
        )
        self.in_use_asset = Asset.objects.create(
            asset_name="In Use Laptop",
            asset_tracking_id="LC-INUSE-001",
            asset_purchase_date="2026-01-01",
            asset_purchase_cost=1200,
            asset_category_id=self.category,
            asset_status="In use",
            owner=self.assignee,
            quantity=1,
        )
        Asset.objects.filter(pk=self.in_use_asset.pk).update(asset_status="In use")
        self.in_use_asset.refresh_from_db()
        self.assignment = AssetAssignment.objects.create(
            asset_id=self.in_use_asset,
            assigned_to_employee_id=self.assignee,
            assigned_by_employee_id=self.admin_emp,
        )
        self.client.force_login(self.admin_user)

    def test_nav_and_list_expose_bulk_delete_for_admin(self):
        nav_resp = self.client.get(reverse("asset-category-nav"), **HX)
        self.assertEqual(nav_resp.status_code, 200)
        self.assertContains(nav_resp, 'id="bulkDeleteAssets"')
        self.assertContains(nav_resp, "Bulk Delete")

        list_resp = self.client.get(reverse("asset-category-list"), **HX)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'class="d-none quick-bulk-action js-bulk-delete-assets')
        self.assertContains(list_resp, reverse("asset-bulk-delete"))

    def test_single_delete_requires_in_use_confirmation_and_force_deletes(self):
        url = reverse("asset-delete", args=[self.in_use_asset.pk])

        # Without confirm_in_use=true, in-use asset is NOT deleted.
        blocked_resp = self.client.post(url, **HX)
        self.assertEqual(blocked_resp.status_code, 200)
        self.assertTrue(Asset.objects.filter(pk=self.in_use_asset.pk).exists())
        self.assertTrue(AssetAssignment.objects.filter(pk=self.assignment.pk).exists())

        # With confirm_in_use=true, admin deletes the in-use asset and its assignment.
        confirmed_resp = self.client.post(url, {"confirm_in_use": "true"}, **HX)
        self.assertEqual(confirmed_resp.status_code, 200)
        self.assertFalse(Asset.objects.filter(pk=self.in_use_asset.pk).exists())
        self.assertFalse(AssetAssignment.objects.filter(pk=self.assignment.pk).exists())

    def test_action_column_and_detail_modal_contain_in_use_warning(self):
        list_resp = self.client.get(reverse("asset-category-list"), **HX)
        self.assertEqual(list_resp.status_code, 200)
        list_html = list_resp.content.decode()
        self.assertIn('data-in-use="true"', list_html)
        self.assertIn("IN USE", list_html)
        self.assertIn("Jithu", list_html)
        self.assertIn('name="confirm_in_use"', list_html)

        detail_resp = self.client.get(
            reverse("asset-information", args=[self.in_use_asset.pk]), **HX
        )
        self.assertEqual(detail_resp.status_code, 200)
        detail_html = detail_resp.content.decode()
        self.assertIn('data-in-use="true"', detail_html)
        self.assertIn("IN USE", detail_html)
        self.assertIn('name="confirm_in_use"', detail_html)

    def test_bulk_delete_preview_and_confirmed_delete(self):
        ids = [self.free_asset.pk, self.in_use_asset.pk]
        url = reverse("asset-bulk-delete")

        preview_resp = self.client.post(
            url, {"ids": json.dumps(ids), "preview": "1"}
        )
        self.assertEqual(preview_resp.status_code, 200)
        preview = preview_resp.json()
        self.assertEqual(preview["total"], 2)
        self.assertEqual(preview["in_use_count"], 1)
        self.assertEqual(preview["in_use_assets"][0]["tracking_id"], "LC-INUSE-001")
        self.assertTrue(
            any("Jithu" in name for name in preview["in_use_assets"][0]["assignees"])
        )

        # Without confirm_in_use=true, only free_asset deletes; in_use_asset is held back.
        partial_resp = self.client.post(
            url, {"ids": json.dumps(ids), "confirm_in_use": "false"}
        )
        self.assertEqual(partial_resp.status_code, 200)
        partial = partial_resp.json()
        self.assertEqual(partial["deleted"], 1)
        self.assertEqual(partial["failed"], 1)
        self.assertTrue(partial["requires_confirmation"])
        self.assertFalse(Asset.objects.filter(pk=self.free_asset.pk).exists())
        self.assertTrue(Asset.objects.filter(pk=self.in_use_asset.pk).exists())

        # With confirm_in_use=true, remaining in_use_asset + assignment delete cleanly.
        confirm_resp = self.client.post(
            url,
            {"ids": json.dumps([self.in_use_asset.pk]), "confirm_in_use": "true"},
        )
        self.assertEqual(confirm_resp.status_code, 200)
        summary = confirm_resp.json()
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["in_use_deleted"], 1)
        self.assertFalse(Asset.objects.filter(pk=self.in_use_asset.pk).exists())
        self.assertFalse(AssetAssignment.objects.filter(pk=self.assignment.pk).exists())

    def test_non_admin_cannot_delete_or_bulk_delete(self):
        self.client.force_login(self.assignee_user)
        resp_single = self.client.post(
            reverse("asset-delete", args=[self.free_asset.pk]),
            {"confirm_in_use": "true"},
        )
        self.assertNotEqual(resp_single.status_code, 200)
        self.assertTrue(Asset.objects.filter(pk=self.free_asset.pk).exists())

        resp_bulk = self.client.post(
            reverse("asset-bulk-delete"),
            {"ids": json.dumps([self.free_asset.pk]), "confirm_in_use": "true"},
        )
        self.assertNotEqual(resp_bulk.status_code, 200)
        self.assertTrue(Asset.objects.filter(pk=self.free_asset.pk).exists())

    def test_django_admin_single_and_bulk_delete_with_in_use_warning(self):
        self.assertIn(Asset, site._registry)
        changelist_url = reverse("admin:asset_asset_changelist")
        delete_url = reverse("admin:asset_asset_delete", args=[self.in_use_asset.pk])

        # Single delete confirmation shows warning and submit button (not blocked by ProtectedError).
        confirm_page = self.client.get(delete_url)
        self.assertEqual(confirm_page.status_code, 200)
        self.assertContains(confirm_page, "IN USE")
        self.assertContains(confirm_page, "Jithu")
        self.assertContains(confirm_page, 'name="post" value="yes"')

        # Bulk delete confirmation via delete_selected shows in-use warning and deletes on confirm.
        bulk_confirm = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "_selected_action": [str(self.free_asset.pk), str(self.in_use_asset.pk)],
            },
        )
        self.assertEqual(bulk_confirm.status_code, 200)
        self.assertContains(bulk_confirm, "IN USE")
        self.assertContains(bulk_confirm, "LC-INUSE-001")
        self.assertContains(bulk_confirm, 'name="post" value="yes"')

        bulk_exec = self.client.post(
            changelist_url,
            {
                "action": "delete_selected",
                "post": "yes",
                "_selected_action": [str(self.free_asset.pk), str(self.in_use_asset.pk)],
            },
        )
        self.assertIn(bulk_exec.status_code, (200, 302))
        self.assertFalse(Asset.objects.filter(pk=self.free_asset.pk).exists())
        self.assertFalse(Asset.objects.filter(pk=self.in_use_asset.pk).exists())
        self.assertFalse(AssetAssignment.objects.filter(pk=self.assignment.pk).exists())
