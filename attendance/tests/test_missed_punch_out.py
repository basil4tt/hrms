"""Tests for marking missed punch-outs after 12 hours as absent and notifying employees."""

from datetime import datetime, time, timedelta

from django.test import TestCase
from django.utils import timezone

from attendance.models import (
    Attendance,
    AttendanceActivity,
    AttendanceConflictResolution,
    WorkRecords,
)
from attendance.scheduler import mark_missed_punch_out_absent
from attendance.templatetags.attendancefilters import is_clocked_in
from attendance.views.clock_in_out import (
    clock_in_attendance_and_activity,
    clock_out_attendance_and_activity,
)
from attendance.views.summary import build_monthly_summary
from base.models import EmployeeShift, EmployeeShiftDay, EmployeeShiftSchedule
from employee.models import Employee
from horilla.testkit.factories import make_company, make_employee, make_user
from notifications.models import Notification


class TestMissedPunchOut(TestCase):
    """Verify 12-hour missed punch-out marks absent and notifies the employee."""

    @classmethod
    def setUpTestData(cls):
        company = make_company("Missed Punch Out Co")
        shift = EmployeeShift.objects.create(employee_shift="Day Shift")
        shift.company_id.add(company)
        for day_name in (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        ):
            EmployeeShiftSchedule.objects.create(
                shift_id=shift,
                day=EmployeeShiftDay.objects.get(day=day_name),
                start_time=time(9, 0),
                end_time=time(18, 0),
                minimum_working_hour="08:00",
            )

        cls.shift = shift
        cls.user = make_user("emp_missed", is_superuser=False)
        cls.employee = make_employee(
            company=company,
            email="emp_missed@example.com",
            first_name="Missed",
            last_name="Punch",
            shift=shift,
            user=cls.user,
        )

    def _clock_in_at(self, check_in_dt):
        day = EmployeeShiftDay.objects.get(day=check_in_dt.strftime("%A").lower())
        return clock_in_attendance_and_activity(
            employee=self.employee,
            date_today=check_in_dt.date(),
            attendance_date=check_in_dt.date(),
            day=day,
            now=check_in_dt.strftime("%H:%M"),
            shift=self.shift,
            minimum_hour="08:00",
            start_time=9 * 3600,
            end_time=18 * 3600,
            in_datetime=check_in_dt,
        )

    def test_before_12_hours_stays_checked_in_and_no_notification(self):
        check_in_dt = timezone.make_aware(datetime(2026, 12, 14, 9, 0))
        self._clock_in_at(check_in_dt)

        mark_missed_punch_out_absent(now=check_in_dt + timedelta(hours=11, minutes=59))

        activity = AttendanceActivity.objects.get(employee_id=self.employee)
        self.assertIsNone(activity.clock_out)
        self.assertFalse(
            AttendanceConflictResolution.objects.filter(
                employee_id=self.employee, date=check_in_dt.date()
            ).exists()
        )
        self.assertEqual(
            Notification.objects.filter(recipient=self.user).count(), 0
        )

    def test_after_12_hours_marks_absent_closes_activity_and_notifies_once(self):
        check_in_dt = timezone.make_aware(datetime(2026, 12, 14, 9, 0))
        self._clock_in_at(check_in_dt)

        mark_missed_punch_out_absent(now=check_in_dt + timedelta(hours=12, minutes=1))

        activity = AttendanceActivity.objects.get(employee_id=self.employee)
        self.assertIsNotNone(activity.clock_out)
        self.assertEqual(activity.clock_out_date, check_in_dt.date())

        attendance = Attendance.objects.get(
            employee_id=self.employee, attendance_date=check_in_dt.date()
        )
        self.assertIsNotNone(attendance.attendance_clock_out_date)
        self.assertEqual(attendance.attendance_worked_hour, "00:00")
        self.assertEqual(attendance.at_work_second, 0)
        self.assertFalse(attendance.attendance_validated)

        resolution = AttendanceConflictResolution.objects.get(
            employee_id=self.employee, date=check_in_dt.date()
        )
        self.assertEqual(resolution.resolution, "absent")
        self.assertEqual(resolution.conflict_type, "missed_punch_out")

        work_record = WorkRecords.objects.get(
            employee_id=self.employee, date=check_in_dt.date()
        )
        self.assertEqual(work_record.work_record_type, "DFT")
        self.assertEqual(work_record.day_percentage, 0.0)
        self.assertIn("Missed punch out", work_record.message)

        rows, _total_working, _summary_totals = build_monthly_summary(
            check_in_dt.date(),
            check_in_dt.date(),
            Employee.objects.filter(pk=self.employee.pk),
        )
        row = rows[0]
        self.assertEqual(row["absent"], 1.0)
        self.assertEqual(row["present"], 0.0)

        notifications = Notification.objects.filter(recipient=self.user)
        self.assertEqual(notifications.count(), 1)
        self.assertIn("Missed punch out", notifications.first().verb)

        # Re-running the job must be idempotent (no duplicate notifications).
        mark_missed_punch_out_absent(now=check_in_dt + timedelta(hours=13))
        self.assertEqual(
            Notification.objects.filter(recipient=self.user).count(), 1
        )
        self.assertFalse(is_clocked_in(self.user))

    def test_already_checked_out_before_12_hours_is_untouched(self):
        check_in_dt = timezone.make_aware(datetime(2026, 12, 14, 9, 0))
        check_out_dt = check_in_dt + timedelta(hours=9)
        self._clock_in_at(check_in_dt)
        clock_out_attendance_and_activity(
            employee=self.employee,
            date_today=check_out_dt.date(),
            now=check_out_dt.strftime("%H:%M"),
            out_datetime=check_out_dt,
        )

        mark_missed_punch_out_absent(now=check_in_dt + timedelta(hours=14))

        attendance = Attendance.objects.get(
            employee_id=self.employee, attendance_date=check_in_dt.date()
        )
        self.assertEqual(attendance.attendance_worked_hour, "09:00")
        self.assertFalse(
            AttendanceConflictResolution.objects.filter(
                employee_id=self.employee, date=check_in_dt.date()
            ).exists()
        )
        self.assertEqual(
            Notification.objects.filter(recipient=self.user).count(), 0
        )
