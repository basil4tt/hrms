import datetime
from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from base.backends import logger
from horilla.scheduling import register_job
from notifications.signals import notify


def auto_punch_out():
    from attendance.methods.utils import Request
    from attendance.models import Attendance, AttendanceActivity
    from attendance.views.clock_in_out import clock_out
    from base.models import EmployeeShiftSchedule

    automatic_check_out_shifts = EmployeeShiftSchedule.objects.filter(
        is_auto_punch_out_enabled=True
    )

    for shift_schedule in automatic_check_out_shifts:
        activities = AttendanceActivity.objects.filter(
            shift_day=shift_schedule.day,
            clock_out_date=None,
            clock_out=None,
        ).order_by("-created_at")

        for activity in activities:
            attendance = Attendance.objects.filter(
                employee_id=activity.employee_id,
                attendance_clock_out=None,
                attendance_clock_out_date=None,
                shift_id=shift_schedule.shift_id,
                attendance_day=shift_schedule.day,
                attendance_date=activity.attendance_date,
            ).first()

            if attendance:
                date = activity.attendance_date
                if (
                    shift_schedule.is_night_shift
                    and shift_schedule.start_time
                    and shift_schedule.end_time
                    and shift_schedule.start_time > shift_schedule.end_time
                ):
                    date += timedelta(days=1)

                combined_datetime = timezone.make_aware(
                    datetime.datetime.combine(date, shift_schedule.auto_punch_out_time)
                )

                if combined_datetime < timezone.now():
                    try:
                        clock_out(
                            Request(
                                user=attendance.employee_id.employee_user_id,
                                date=date,
                                time=shift_schedule.auto_punch_out_time,
                                datetime=combined_datetime,
                            )
                        )
                    except Exception as e:
                        logger.error(f"auto_punch_out error: {e}")


def create_work_record():
    from attendance.models import WorkRecords
    from employee.models import Employee

    date = datetime.date.today()
    work_records = WorkRecords.objects.filter(date=date).values_list(
        "employee_id", flat=True
    )
    employees = Employee.objects.exclude(id__in=work_records)
    records_to_create = []

    for employee in employees:
        try:
            shift_schedule = employee.get_shift_schedule()
            if shift_schedule is None:
                continue

            shift = employee.get_shift()
            record = WorkRecords(
                employee_id=employee,
                date=date,
                work_record_type="DFT",
                shift_id=shift,
                message="",
            )
            records_to_create.append(record)
        except Exception as e:
            # Employee.__str__ is "Name (BADGE)", so interpolating the
            # object writes a real name into the log. The id is enough to
            # find the row, and logger.exception keeps the traceback.
            logger.exception(
                "Error preparing work record for employee_id=%s",
                getattr(employee, "pk", employee),
            )

    if records_to_create:
        try:
            WorkRecords.objects.bulk_create(records_to_create, ignore_conflicts=True)
        except Exception as e:
            logger.error(f"Failed to bulk create work records: {e}")


MISSED_PUNCH_OUT_HOURS = 12


def _resolve_activity_check_in_dt(activity):
    """Return an aware check-in datetime for ``activity``, or None if incomplete."""
    check_in_dt = activity.in_datetime
    if check_in_dt is None:
        in_date = activity.clock_in_date or activity.attendance_date
        if not in_date or activity.clock_in is None:
            return None
        check_in_dt = datetime.datetime.combine(in_date, activity.clock_in)
    if timezone.is_naive(check_in_dt):
        check_in_dt = timezone.make_aware(
            check_in_dt, timezone.get_current_timezone()
        )
    return check_in_dt


def mark_missed_punch_out_absent(now=None):
    """
    Close check-ins left open for 12+ hours without check-out, mark the
    employee absent for that attendance date, and notify the employee.
    """
    from attendance.models import (
        Attendance,
        AttendanceActivity,
        AttendanceConflictResolution,
        WorkRecords,
    )
    from horilla_auth.models import HorillaUser

    current_time = now or timezone.now()
    if timezone.is_naive(current_time):
        current_time = timezone.make_aware(
            current_time, timezone.get_current_timezone()
        )
    cutoff = current_time - timedelta(hours=MISSED_PUNCH_OUT_HOURS)

    open_activities = (
        AttendanceActivity.objects.filter(clock_out__isnull=True)
        .select_related("employee_id", "employee_id__employee_user_id")
        .order_by("attendance_date", "id")
    )

    sender = (
        HorillaUser.objects.filter(username="Horilla Bot").only("id").first()
        or HorillaUser.objects.filter(is_superuser=True).order_by("id").only("id").first()
    )
    processed_days = set()

    for activity in open_activities:
        check_in_dt = _resolve_activity_check_in_dt(activity)
        if check_in_dt is None or check_in_dt > cutoff:
            continue

        employee = activity.employee_id
        att_date = activity.attendance_date or activity.clock_in_date or check_in_dt.date()
        out_date = activity.clock_in_date or att_date

        try:
            with transaction.atomic():
                activity.clock_out = activity.clock_in
                activity.clock_out_date = out_date
                activity.out_datetime = check_in_dt
                activity.save()

                day_key = (employee.pk, att_date)
                if day_key in processed_days:
                    continue
                processed_days.add(day_key)

                attendance = Attendance.objects.filter(
                    employee_id=employee, attendance_date=att_date
                ).first()
                if attendance is not None:
                    attendance.attendance_clock_out_date = (
                        attendance.attendance_clock_in_date or att_date
                    )
                    attendance.attendance_clock_out = (
                        attendance.attendance_clock_in or activity.clock_in
                    )
                    attendance.attendance_worked_hour = "00:00"
                    attendance.at_work_second = 0
                    attendance.attendance_overtime = "00:00"
                    attendance.overtime_second = 0
                    attendance.attendance_validated = False
                    attendance.save()

                AttendanceConflictResolution.objects.update_or_create(
                    employee_id=employee,
                    date=att_date,
                    defaults={
                        "resolution": "absent",
                        "conflict_type": "missed_punch_out",
                    },
                )
                WorkRecords.objects.filter(
                    employee_id=employee, date=att_date
                ).update(message=str(_("Absent - Missed punch out")))

                recipient = getattr(employee, "employee_user_id", None)
                if recipient is not None:
                    redirect_url = reverse("view-my-attendance")
                    if attendance is not None:
                        redirect_url = f"{redirect_url}?id={attendance.id}"
                    notify.send(
                        sender or recipient,
                        recipient=recipient,
                        verb=gettext_noop(
                            "Missed punch out on %(attendance_date)s: you have been marked absent."
                        ),
                        verb_params={"attendance_date": str(att_date)},
                        redirect=redirect_url,
                        icon="alert-circle",
                    )
        except Exception:
            logger.exception(
                "Error marking missed punch out for employee_id=%s date=%s",
                getattr(employee, "pk", None),
                att_date,
            )


register_job(create_work_record, "interval", minutes=30, misfire_grace_time=3600 * 3)
register_job(
    create_work_record,
    "cron",
    job_id="create_daily_work_record",
    hour=0,
    minute=30,
    misfire_grace_time=3600 * 9,
)
register_job(
    auto_punch_out,
    "interval",
    job_id="auto_punch_out",
    minutes=5,
    misfire_grace_time=600,
)
register_job(
    mark_missed_punch_out_absent,
    "interval",
    job_id="mark_missed_punch_out_absent",
    minutes=5,
    misfire_grace_time=600,
)
