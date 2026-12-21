"""
Tests for ShiftGroup (Infra Team), On-Call Support View, and same-day
assigned-shift-only ShiftSwapRequest with single approval and HR/Manager FYI
notifications.
"""

from datetime import datetime, time, timedelta

from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from base.models import (
    Department,
    EmployeeShift,
    EmployeeShiftDay,
    EmployeeShiftSchedule,
    Roster,
    ShiftGroup,
    ShiftSwapRequest,
)
from base.services.shift_swap import (
    build_on_call_data,
    cancel_swap_request,
    create_swap_request,
    respond_to_swap,
    user_can_access_shift_groups_module,
)
from employee.models import Employee, EmployeeWorkInformation
from horilla_auth.models import HorillaUser
from notifications.models import Notification


def _make_user_employee(username, first_name, last_name="Test", department=None, manager=None, shift=None):
    user = HorillaUser.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="TestPassword123!",
    )
    emp = Employee.objects.create(
        employee_user_id=user,
        employee_first_name=first_name,
        employee_last_name=last_name,
        email=f"{username}@example.com",
        phone="9999999999",
    )
    EmployeeWorkInformation.objects.update_or_create(
        employee_id=emp,
        defaults={
            "department_id": department,
            "reporting_manager_id": manager,
            "shift_id": shift,
            "email": f"{username}@example.com",
        },
    )
    return user, emp


class ShiftGroupAndSwapTests(TestCase):
    def setUp(self):
        # Days
        self.days = {}
        for day_key in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
            obj, _ = EmployeeShiftDay.objects.get_or_create(day=day_key)
            self.days[day_key] = obj

        # Shifts
        self.morning = EmployeeShift.objects.create(employee_shift="Morning")
        self.evening = EmployeeShift.objects.create(employee_shift="Evening")
        self.night = EmployeeShift.objects.create(employee_shift="Night")
        self.regular = EmployeeShift.objects.create(employee_shift="Regular")

        for day_obj in self.days.values():
            EmployeeShiftSchedule.objects.create(
                day=day_obj, shift_id=self.morning, start_time=time(7, 0), end_time=time(16, 0), minimum_working_hour="08:00"
            )
            EmployeeShiftSchedule.objects.create(
                day=day_obj, shift_id=self.evening, start_time=time(14, 0), end_time=time(23, 0), minimum_working_hour="08:00"
            )
            EmployeeShiftSchedule.objects.create(
                day=day_obj, shift_id=self.night, start_time=time(23, 0), end_time=time(7, 0), minimum_working_hour="08:00", is_night_shift=True
            )
            EmployeeShiftSchedule.objects.create(
                day=day_obj, shift_id=self.regular, start_time=time(9, 0), end_time=time(18, 0), minimum_working_hour="08:00"
            )

        self.infra_dept = Department.objects.create(department="Infra")
        self.dev_dept = Department.objects.create(department="Development")

        # HR group + user
        self.hr_group, _ = Group.objects.get_or_create(name="HR Manager")
        self.hr_user, self.hr_emp = _make_user_employee("hr_test", "HR", "User")
        self.hr_user.groups.add(self.hr_group)

        # Manager
        self.mgr_user, self.mgr_emp = _make_user_employee("infra_mgr", "Infra", "Manager", department=self.infra_dept)

        # Infra members
        self.a_user, self.emp_a = _make_user_employee("arun", "Arun", "Infra", department=self.infra_dept, manager=self.mgr_emp, shift=self.morning)
        self.b_user, self.emp_b = _make_user_employee("kiran", "Kiran", "Infra", department=self.infra_dept, manager=self.mgr_emp, shift=self.evening)
        self.c_user, self.emp_c = _make_user_employee("rahul", "Rahul", "Infra", department=self.infra_dept, manager=self.mgr_emp, shift=self.night)

        # Non-infra developer
        self.dev_user, self.dev_emp = _make_user_employee("dev1", "Dev", "User", department=self.dev_dept, shift=self.regular)

        self.group = ShiftGroup.objects.create(name="Infra Team")
        self.group.members.add(self.emp_a, self.emp_b, self.emp_c)
        self.group.managers.add(self.mgr_emp)
        self.group.allowed_shifts.add(self.morning, self.evening, self.night)

        self.today = timezone.localdate()
        self.tomorrow = self.today + timedelta(days=1)

        # Published roster entries for today
        self.r_a = Roster.objects.create(employee=self.emp_a, date=self.today, shift=self.morning, department=self.infra_dept, is_published=True)
        self.r_b = Roster.objects.create(employee=self.emp_b, date=self.today, shift=self.evening, department=self.infra_dept, is_published=True)
        self.r_c = Roster.objects.create(employee=self.emp_c, date=self.today, shift=self.night, department=self.infra_dept, is_published=True)

    def test_access_isolation_blocks_dev_team(self):
        self.assertFalse(user_can_access_shift_groups_module(self.dev_user))
        self.assertTrue(user_can_access_shift_groups_module(self.a_user))
        self.assertTrue(user_can_access_shift_groups_module(self.hr_user))

        self.client.force_login(self.dev_user)
        resp = self.client.get(reverse("shift-group-detail", args=[self.group.pk]))
        self.assertNotEqual(resp.status_code, 200)

        self.client.force_login(self.a_user)
        resp = self.client.get(reverse("shift-group-detail", args=[self.group.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "7:00 AM - 4:00 PM")
        self.assertContains(resp, "2:00 PM - 11:00 PM")
        self.assertContains(resp, "11:00 PM - 7:00 AM")
        self.assertContains(resp, "Arun Infra")
        self.assertContains(resp, "Kiran Infra")
        self.assertContains(resp, "Rahul Infra")

    def test_my_roster_shows_group_only_for_infra(self):
        self.client.force_login(self.a_user)
        resp = self.client.get(reverse("my-roster"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Infra Team")
        self.assertContains(resp, "Kiran Infra")

        self.client.force_login(self.dev_user)
        resp = self.client.get(reverse("my-roster"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Infra Team")
        self.assertNotContains(resp, "Kiran Infra")

    def test_validation_assigned_allowed_same_day_only(self):
        # Unassigned date
        with self.assertRaises(ValidationError):
            create_swap_request(
                group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=self.tomorrow
            )
        # OFF day
        Roster.objects.create(employee=self.emp_a, date=self.tomorrow, shift=self.morning, is_published=True)
        Roster.objects.create(employee=self.emp_b, date=self.tomorrow, is_off=True, is_published=True)
        with self.assertRaises(ValidationError):
            create_swap_request(
                group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=self.tomorrow
            )
        # Same shift
        Roster.objects.filter(employee=self.emp_b, date=self.tomorrow).update(is_off=False, shift=self.morning)
        with self.assertRaises(ValidationError):
            create_swap_request(
                group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=self.tomorrow
            )
        # Disallowed shift (Regular)
        Roster.objects.filter(employee=self.emp_b, date=self.tomorrow).update(shift=self.regular)
        with self.assertRaises(ValidationError):
            create_swap_request(
                group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=self.tomorrow
            )
        # Past date blocked for non-superuser
        yesterday = self.today - timedelta(days=1)
        with self.assertRaises(ValidationError):
            create_swap_request(
                group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=yesterday, actor_user=self.a_user
            )

    def test_peer_approval_swaps_roster_and_notifies_all(self):
        with self.captureOnCommitCallbacks(execute=True):
            swap = create_swap_request(
                group=self.group,
                requester=self.emp_a,
                target_employee=self.emp_b,
                swap_date=self.today,
                reason="Doctor appointment",
                actor_user=self.a_user,
            )

        # Target, Manager, and HR notified immediately on creation
        self.assertTrue(Notification.objects.filter(recipient=self.b_user).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.mgr_user).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.hr_user).exists())

        # Requester cannot self-approve
        with self.assertRaises(PermissionDenied):
            respond_to_swap(swap_id=swap.pk, user=self.a_user, action="approve")

        # Duplicate pending swap blocked
        with self.assertRaises(ValidationError):
            create_swap_request(
                group=self.group, requester=self.emp_a, target_employee=self.emp_c, swap_date=self.today, actor_user=self.a_user
            )

        Notification.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            approved = respond_to_swap(swap_id=swap.pk, user=self.b_user, action="approve")

        self.assertEqual(approved.status, ShiftSwapRequest.STATUS_APPROVED)
        self.assertEqual(approved.responded_role, ShiftSwapRequest.ROLE_PEER)
        self.r_a.refresh_from_db()
        self.r_b.refresh_from_db()
        self.assertEqual(self.r_a.shift_id, self.evening.pk)
        self.assertEqual(self.r_b.shift_id, self.morning.pk)

        # Today's EmployeeWorkInformation.shift_id updated immediately
        self.assertEqual(EmployeeWorkInformation.objects.get(employee_id=self.emp_a).shift_id_id, self.evening.pk)
        self.assertEqual(EmployeeWorkInformation.objects.get(employee_id=self.emp_b).shift_id_id, self.morning.pk)

        # Double-approval fails cleanly
        with self.assertRaises(ValidationError):
            respond_to_swap(swap_id=swap.pk, user=self.mgr_user, action="approve")

        # All parties notified on approval
        for u in (self.a_user, self.b_user, self.mgr_user, self.hr_user):
            self.assertTrue(Notification.objects.filter(recipient=u).exists(), f"Missing notification for {u.username}")

    def test_manager_approval_alone_completes_swap(self):
        swap = create_swap_request(
            group=self.group,
            requester=self.emp_a,
            target_employee=self.emp_c,
            swap_date=self.today,
            actor_user=self.a_user,
        )
        approved = respond_to_swap(swap_id=swap.pk, user=self.mgr_user, action="approve")
        self.assertEqual(approved.status, ShiftSwapRequest.STATUS_APPROVED)
        self.assertEqual(approved.responded_role, ShiftSwapRequest.ROLE_MANAGER)
        self.r_a.refresh_from_db()
        self.r_c.refresh_from_db()
        self.assertEqual(self.r_a.shift_id, self.night.pk)
        self.assertEqual(self.r_c.shift_id, self.morning.pk)

    def test_stale_roster_blocks_approval(self):
        swap = create_swap_request(
            group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=self.today
        )
        # Planner edits roster after request created
        self.r_b.shift = self.night
        self.r_b.save(update_fields=["shift"])
        with self.assertRaises(ValidationError):
            respond_to_swap(swap_id=swap.pk, user=self.mgr_user, action="approve")

    def test_cancel_swap_by_requester(self):
        swap = create_swap_request(
            group=self.group, requester=self.emp_a, target_employee=self.emp_b, swap_date=self.today
        )
        with self.assertRaises(PermissionDenied):
            cancel_swap_request(swap_id=swap.pk, user=self.b_user)
        cancelled = cancel_swap_request(swap_id=swap.pk, user=self.a_user)
        self.assertEqual(cancelled.status, ShiftSwapRequest.STATUS_CANCELLED)

    def test_live_on_call_overlap_and_overnight_night_shift(self):
        tz = timezone.get_current_timezone()
        # 3:00 PM -> both Morning (7-4) and Evening (2-11) are ON DUTY NOW
        at_3pm = timezone.make_aware(datetime.combine(self.today, time(15, 0)), tz)
        board_3pm = build_on_call_data(self.group, self.today, self.today + timedelta(days=6), viewer=self.emp_a, now=at_3pm)
        active_3pm = {c["shift"].employee_shift for c in board_3pm["live_cards"] if c["is_active_now"]}
        self.assertEqual(active_3pm, {"Morning", "Evening"})

        # 1:00 AM -> yesterday's Night shift (11 PM - 7 AM) is ON DUTY NOW
        yesterday = self.today - timedelta(days=1)
        Roster.objects.create(employee=self.emp_c, date=yesterday, shift=self.night, is_published=True)
        at_1am = timezone.make_aware(datetime.combine(self.today, time(1, 0)), tz)
        board_1am = build_on_call_data(self.group, self.today, self.today + timedelta(days=6), viewer=self.emp_a, now=at_1am)
        night_card = next(c for c in board_1am["live_cards"] if c["shift"].employee_shift == "Night")
        self.assertTrue(night_card["is_active_now"])
        self.assertTrue(night_card["from_yesterday"])
        self.assertEqual([x["employee"].pk for x in night_card["on_duty"]], [self.emp_c.pk])
