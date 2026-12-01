from datetime import time

from django.db import migrations

DEFAULT_SHIFTS = [
    ("Morning", time(6, 0), time(15, 0), "08:00", False),
    ("Regular", time(9, 0), time(18, 0), "08:00", False),
    ("Evening", time(14, 0), time(23, 0), "08:00", False),
    ("Night", time(22, 0), time(7, 0), "08:00", True),
]

DAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]


def seed_default_shifts(apps, schema_editor):
    EmployeeShift = apps.get_model("base", "EmployeeShift")
    EmployeeShiftDay = apps.get_model("base", "EmployeeShiftDay")
    EmployeeShiftSchedule = apps.get_model("base", "EmployeeShiftSchedule")

    day_objs = {}
    for day_name in DAYS:
        day_obj, _ = EmployeeShiftDay.objects.get_or_create(day=day_name)
        day_objs[day_name] = day_obj

    for name, start_t, end_t, min_hours, is_night in DEFAULT_SHIFTS:
        shift = EmployeeShift.objects.filter(employee_shift__iexact=name).first()
        if not shift:
            shift = EmployeeShift.objects.create(
                employee_shift=name,
                weekly_full_time="40:00",
                full_time="200:00",
            )
        for day_name, day_obj in day_objs.items():
            EmployeeShiftSchedule.objects.get_or_create(
                shift_id=shift,
                day=day_obj,
                defaults={
                    "start_time": start_t,
                    "end_time": end_t,
                    "minimum_working_hour": min_hours,
                    "is_night_shift": is_night,
                },
            )


class Migration(migrations.Migration):

    dependencies = [
        ("base", "0023_alter_roster_department"),
    ]

    operations = [
        migrations.RunPython(seed_default_shifts, migrations.RunPython.noop),
    ]
