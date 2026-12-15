"""Tests verifying Attendance request_description is optional across forms and API."""

from datetime import date

from django.test import RequestFactory, TestCase

from attendance.forms import (
    AttendanceRequestForm,
    BulkAttendanceRequestForm,
    NewRequestForm,
)
from base.models import EmployeeShift, WorkType
from horilla import horilla_middlewares
from horilla.testkit import make_company, make_employee
from horilla_api.api_serializers.attendance.serializers import (
    AttendanceRequestSerializer,
)


class AttendanceRequestDescriptionOptionalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = make_company("ReqDesc Co")
        cls.shift = EmployeeShift.objects.create(employee_shift="Day Shift")
        cls.shift.company_id.add(cls.company)
        cls.work_type = WorkType.objects.create(work_type="Office")
        cls.work_type.company_id.add(cls.company)
        cls.emp = make_employee(
            company=cls.company,
            email="reqdesc@test.horilla",
            first_name="Req",
            last_name="Desc",
        )
        work_info = cls.emp.employee_work_info
        work_info.shift_id = cls.shift
        work_info.work_type_id = cls.work_type
        work_info.save(update_fields=["shift_id", "work_type_id"])

    def tearDown(self):
        horilla_middlewares._thread_locals.request = None

    def _set_thread_request(self):
        req = RequestFactory().get("/")
        req.session = {}
        req.user = self.emp.employee_user_id
        horilla_middlewares._thread_locals.request = req

    def test_forms_mark_request_description_optional(self):
        self._set_thread_request()
        for form_cls in (
            AttendanceRequestForm,
            NewRequestForm,
            BulkAttendanceRequestForm,
        ):
            with self.subTest(form=form_cls.__name__):
                form = form_cls()
                self.assertFalse(form.fields["request_description"].required)

    def test_new_request_form_valid_without_request_description(self):
        self._set_thread_request()
        today = date.today().isoformat()
        form = NewRequestForm(
            data={
                "employee_id": self.emp.pk,
                "attendance_date": today,
                "shift_id": self.shift.pk,
                "attendance_clock_in_date": today,
                "attendance_clock_in": "09:00",
                "work_type_id": self.work_type.pk,
                "attendance_worked_hour": "08:00",
                "minimum_hour": "08:00",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNotNone(form.new_instance)
        self.assertEqual(form.new_instance.request_description, "")

    def test_api_serializer_accepts_missing_request_description(self):
        today = date.today().isoformat()
        serializer = AttendanceRequestSerializer(
            data={
                "employee_id": self.emp.pk,
                "attendance_date": today,
                "attendance_clock_in_date": today,
                "attendance_clock_in": "09:00",
                "shift_id": self.shift.pk,
                "work_type_id": self.work_type.pk,
                "attendance_worked_hour": "08:00",
                "minimum_hour": "08:00",
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        instance = serializer.save()
        self.assertIn(instance.request_description, ("", None))
