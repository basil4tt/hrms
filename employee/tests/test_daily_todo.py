"""Tests for the private employee daily to-do list and daily auto-carryover."""

import json
from datetime import date, timedelta

from django.test import TestCase
from django.urls import reverse

from employee.models import EmployeeDailyTodo
from horilla.testkit import make_company, make_employee


class EmployeeDailyTodoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = make_company("Todo Co")
        cls.emp_a = make_employee(
            company=cls.company,
            email="alice@todo.horilla",
            first_name="Alice",
            last_name="A",
        )
        cls.emp_b = make_employee(
            company=cls.company,
            email="bob@todo.horilla",
            first_name="Bob",
            last_name="B",
        )
        for emp in (cls.emp_a, cls.emp_b):
            emp.employee_user_id.is_new_employee = False
            emp.employee_user_id.save(update_fields=["is_new_employee"])

    def test_create_toggle_update_and_delete_own_todo(self):
        self.client.force_login(self.emp_a.employee_user_id)
        today = date.today().isoformat()

        resp = self.client.post(
            reverse("daily-todo-create"),
            data=json.dumps(
                {
                    "title": "Submit timesheet",
                    "priority": "high",
                    "notes": "Include overtime",
                    "todo_date": today,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        todo_id = resp.json()["item"]["id"]

        toggle_resp = self.client.post(
            reverse("daily-todo-toggle", kwargs={"pk": todo_id}),
            data="{}",
            content_type="application/json",
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertTrue(toggle_resp.json()["item"]["is_completed"])

        update_resp = self.client.post(
            reverse("daily-todo-update", kwargs={"pk": todo_id}),
            data=json.dumps({"title": "Submit weekly timesheet", "priority": "low"}),
            content_type="application/json",
        )
        self.assertEqual(update_resp.status_code, 200)
        self.assertEqual(update_resp.json()["item"]["title"], "Submit weekly timesheet")
        self.assertEqual(update_resp.json()["item"]["priority"], "low")

        delete_resp = self.client.post(
            reverse("daily-todo-delete", kwargs={"pk": todo_id}),
            data="{}",
            content_type="application/json",
        )
        self.assertEqual(delete_resp.status_code, 200)
        self.assertFalse(EmployeeDailyTodo.objects.filter(pk=todo_id).exists())

    def test_todos_are_private_per_employee(self):
        todo = EmployeeDailyTodo.objects.create(
            employee_id=self.emp_a,
            title="Alice secret task",
            todo_date=date.today(),
        )
        self.client.force_login(self.emp_b.employee_user_id)

        list_resp = self.client.get(reverse("daily-todo-items"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()["items"], [])

        for route_name in ("daily-todo-toggle", "daily-todo-update", "daily-todo-delete"):
            resp = self.client.post(
                reverse(route_name, kwargs={"pk": todo.pk}),
                data=json.dumps({"title": "Tampered"}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 404)

    def test_unfinished_past_items_carry_over_to_today(self):
        today = date.today()
        yesterday = today - timedelta(days=1)

        unfinished = EmployeeDailyTodo.objects.create(
            employee_id=self.emp_a,
            title="Carry me over",
            todo_date=yesterday,
            original_date=yesterday,
            is_completed=False,
        )
        finished = EmployeeDailyTodo.objects.create(
            employee_id=self.emp_a,
            title="Done yesterday",
            todo_date=yesterday,
            original_date=yesterday,
            is_completed=True,
        )

        self.client.force_login(self.emp_a.employee_user_id)
        today_resp = self.client.get(
            reverse("daily-todo-items"), {"date": today.isoformat()}
        )
        self.assertEqual(today_resp.status_code, 200)
        payload = today_resp.json()
        self.assertEqual(payload["carried_over_count"], 1)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["id"], unfinished.pk)
        self.assertTrue(payload["items"][0]["carried_over"])
        self.assertEqual(payload["items"][0]["original_date"], yesterday.isoformat())

        unfinished.refresh_from_db()
        finished.refresh_from_db()
        self.assertEqual(unfinished.todo_date, today)
        self.assertEqual(finished.todo_date, yesterday)

    def test_daily_todo_page_and_ess_dashboard_render(self):
        self.client.force_login(self.emp_a.employee_user_id)

        todo_page = self.client.get(reverse("daily-todo-view"))
        self.assertEqual(todo_page.status_code, 200)
        self.assertContains(todo_page, "My Daily To-Do List")

        ess_page = self.client.get(reverse("ess-dashboard"))
        self.assertEqual(ess_page.status_code, 200)
        self.assertContains(ess_page, "essTodoList")
