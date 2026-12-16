"""Regression tests ensuring profile viewing and editing do not trigger repeat refresh loops."""

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from horilla.testkit import make_company, make_employee, make_user

HX = {"HTTP_HX_REQUEST": "true"}


class ProfileEditRefreshRegressionTests(TestCase):
    def setUp(self):
        self.company = make_company("Profile Co")
        self.user = make_user("emp-profile", password="pw", is_superuser=False)
        self.emp = make_employee(
            company=self.company,
            email="emp-profile@test.horilla",
            first_name="Emp",
            last_name="Profile",
            user=self.user,
        )
        # Grant self-edit permission so the employee can open /employee/edit-profile/
        for codename in ("view_ownprofile", "change_ownprofile"):
            perm = Permission.objects.filter(codename=codename).first()
            if perm:
                self.user.user_permissions.add(perm)
        self.client.force_login(self.user)

    def test_edit_profile_page_has_no_recursive_tab_click_or_duplicate_photo_submit(self):
        resp = self.client.get(reverse("edit-profile"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("applySelfEditTab", html)
        self.assertNotIn(")[0].click()", html)
        self.assertNotIn('$("#file-form").submit(', html)
        self.assertIn('type="button"', html)

    def test_edit_profile_post_redirects_via_prg(self):
        resp = self.client.post(
            reverse("edit-profile"),
            {
                "employee_first_name": "EmpUpdated",
                "employee_last_name": "Profile",
                "email": "emp-profile@test.horilla",
                "phone": "9999999999",
                "gender": "male",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], reverse("edit-profile"))
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.employee_first_name, "EmpUpdated")

    def test_profile_view_does_not_reload_on_outside_clicks_or_poll_tabs(self):
        resp = self.client.get(reverse("employee-profile", args=[self.emp.pk]), **HX)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("if (open)", html)
        self.assertIn("if (dirty)", html)
        self.assertIn("var fired = false;", html)
        self.assertNotIn('btn.parent().find("span").click()', html)

    def test_admin_employee_update_delete_image_button_is_non_submit(self):
        admin = make_user("emp-upd-admin", password="pw", is_superuser=True)
        make_employee(
            company=self.company,
            email="emp-upd-admin@test.horilla",
            first_name="Upd",
            last_name="Admin",
            user=admin,
        )
        self.client.force_login(admin)
        resp = self.client.get(
            reverse("employee-view-update", args=[self.emp.pk]), **HX
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('type="button" class="oh-btn oh-btn--light-danger', html)
