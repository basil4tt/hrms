"""Tests verifying admin password resets use the default portal password."""

import json

from django.test import TestCase
from django.urls import reverse

from employee.models import DEFAULT_EMPLOYEE_PASSWORD
from horilla.testkit import make_company, make_employee, make_user


class AdminPasswordResetDefaultTests(TestCase):
    def setUp(self):
        self.company = make_company("Reset Co")
        self.admin_user = make_user("pwd-admin", password="AdminOld@123", is_superuser=True)
        self.admin_emp = make_employee(
            company=self.company,
            email="pwd-admin@test.horilla",
            first_name="Pwd",
            last_name="Admin",
            user=self.admin_user,
        )
        self.user1 = make_user("emp-one", password="OldPassword@1", is_superuser=False)
        self.emp1 = make_employee(
            company=self.company,
            email="emp-one@test.horilla",
            first_name="Emp",
            last_name="One",
            user=self.user1,
        )
        self.user2 = make_user("emp-two", password="OldPassword@2", is_superuser=False)
        self.emp2 = make_employee(
            company=self.company,
            email="emp-two@test.horilla",
            first_name="Emp",
            last_name="Two",
            user=self.user2,
        )
        self.client.force_login(self.admin_user)

    def test_single_admin_reset_sets_default_welcome_password(self):
        resp = self.client.post(
            reverse("employee-reset-password-admin", args=[self.emp1.pk])
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, DEFAULT_EMPLOYEE_PASSWORD)
        self.assertEqual(DEFAULT_EMPLOYEE_PASSWORD, "Welcome@123")
        self.user1.refresh_from_db()
        self.assertTrue(self.user1.check_password("Welcome@123"))
        self.assertTrue(self.user1.is_new_employee)

    def test_single_admin_reset_skips_own_account(self):
        resp = self.client.post(
            reverse("employee-reset-password-admin", args=[self.admin_emp.pk])
        )
        self.assertEqual(resp.status_code, 200)
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.check_password("AdminOld@123"))

    def test_bulk_admin_reset_sets_default_welcome_password_and_skips_self(self):
        resp = self.client.post(
            reverse("employee-bulk-reset-password-admin"),
            {
                "ids": json.dumps([self.admin_emp.pk, self.emp1.pk, self.emp2.pk]),
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Welcome@123")

        self.user1.refresh_from_db()
        self.user2.refresh_from_db()
        self.admin_user.refresh_from_db()
        self.assertTrue(self.user1.check_password("Welcome@123"))
        self.assertTrue(self.user1.is_new_employee)
        self.assertTrue(self.user2.check_password("Welcome@123"))
        self.assertTrue(self.user2.is_new_employee)
        self.assertTrue(self.admin_user.check_password("AdminOld@123"))

    def test_non_admin_cannot_reset_employee_password(self):
        self.client.force_login(self.user1)
        resp = self.client.post(
            reverse("employee-reset-password-admin", args=[self.emp2.pk])
        )
        self.assertNotEqual(resp.status_code, 200)
        self.user2.refresh_from_db()
        self.assertTrue(self.user2.check_password("OldPassword@2"))
