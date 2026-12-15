"""
Private daily to-do list views and JSON endpoints for employees.
"""

import json
from datetime import date

from django.core.exceptions import ValidationError
from django.db.models import Case, IntegerField, Value, When
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from employee.models import EmployeeDailyTodo
from horilla.decorators import login_required

VALID_PRIORITIES = {"low", "medium", "high"}


def _get_employee(request):
    """Return the Employee linked to the logged-in user, or None."""
    return getattr(request.user, "employee_get", None)


def _parse_date(raw_value, fallback=None):
    """Parse an ISO YYYY-MM-DD date string or return fallback (today by default)."""
    if fallback is None:
        fallback = date.today()
    if not raw_value:
        return fallback
    try:
        return date.fromisoformat(str(raw_value).strip())
    except (ValueError, TypeError):
        return fallback


def _parse_payload(request):
    """Read JSON body if sent as JSON, otherwise fall back to request.POST."""
    content_type = request.content_type or ""
    if "application/json" in content_type:
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
    return request.POST


def carry_over_unfinished_todos(employee, target_date=None):
    """
    Move unfinished active to-do items from earlier dates to ``target_date``.

    ``original_date`` is preserved so the UI can show when an item originated.
    Returns the number of carried-over items updated.
    """
    if target_date is None:
        target_date = date.today()
    return EmployeeDailyTodo.objects.filter(
        employee_id=employee,
        is_active=True,
        is_completed=False,
        todo_date__lt=target_date,
    ).update(
        original_date=Coalesce("original_date", "todo_date"),
        todo_date=target_date,
    )


def _priority_rank_annotation():
    return Case(
        When(priority="high", then=Value(0)),
        When(priority="medium", then=Value(1)),
        default=Value(2),
        output_field=IntegerField(),
    )


def _serialize_todo(todo):
    orig = todo.original_date or todo.todo_date
    return {
        "id": todo.id,
        "title": todo.title,
        "notes": todo.notes or "",
        "priority": todo.priority,
        "todo_date": todo.todo_date.isoformat(),
        "original_date": orig.isoformat(),
        "carried_over": orig < todo.todo_date,
        "is_completed": todo.is_completed,
        "completed_at": (
            timezone.localtime(todo.completed_at).strftime("%I:%M %p")
            if todo.completed_at
            else None
        ),
    }


def _build_day_summary(employee, selected_date):
    """Carry over unfinished past items when viewing today, then return day data."""
    today = date.today()
    carried_count = 0
    if selected_date == today:
        carried_count = carry_over_unfinished_todos(employee, target_date=today)

    todos = list(
        EmployeeDailyTodo.objects.filter(
            employee_id=employee,
            is_active=True,
            todo_date=selected_date,
        )
        .annotate(priority_rank=_priority_rank_annotation())
        .order_by("is_completed", "priority_rank", "-created_at")
    )
    items = [_serialize_todo(item) for item in todos]
    completed_count = sum(1 for item in items if item["is_completed"])
    total_count = len(items)
    return {
        "date": selected_date.isoformat(),
        "is_today": selected_date == today,
        "carried_over_count": carried_count,
        "total": total_count,
        "completed": completed_count,
        "pending": total_count - completed_count,
        "items": items,
    }


@login_required
def daily_todo_view(request):
    """Render the employee's private daily to-do list page."""
    employee = _get_employee(request)
    today = date.today()
    selected_date = _parse_date(request.GET.get("date"), fallback=today)
    return render(
        request,
        "employee/daily_todo.html",
        {
            "employee": employee,
            "today": today.isoformat(),
            "selected_date": selected_date.isoformat(),
        },
    )


@login_required
@require_GET
def daily_todo_items(request):
    """Return the logged-in employee's to-do items for the requested date."""
    employee = _get_employee(request)
    if not employee:
        return JsonResponse(
            {"error": _("Your account is not linked to an employee record.")},
            status=403,
        )
    selected_date = _parse_date(request.GET.get("date"), fallback=date.today())
    return JsonResponse(_build_day_summary(employee, selected_date))


@login_required
@require_POST
def daily_todo_create(request):
    """Create a new private daily to-do item for the logged-in employee."""
    employee = _get_employee(request)
    if not employee:
        return JsonResponse(
            {"error": _("Your account is not linked to an employee record.")},
            status=403,
        )

    payload = _parse_payload(request)
    title = str(payload.get("title", "")).strip()
    if not title:
        return JsonResponse({"error": _("Task title is required.")}, status=400)
    if len(title) > 255:
        return JsonResponse(
            {"error": _("Task title cannot exceed 255 characters.")}, status=400
        )

    notes = str(payload.get("notes", "") or "").strip()
    priority = str(payload.get("priority", "medium")).strip().lower()
    if priority not in VALID_PRIORITIES:
        priority = "medium"
    todo_date = _parse_date(payload.get("todo_date"), fallback=date.today())

    todo = EmployeeDailyTodo(
        employee_id=employee,
        title=title,
        notes=notes,
        priority=priority,
        todo_date=todo_date,
        original_date=todo_date,
    )
    try:
        todo.save()
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=400)

    return JsonResponse({"item": _serialize_todo(todo)}, status=201)


@login_required
@require_POST
def daily_todo_toggle(request, pk):
    """Toggle completion status on an employee-owned daily to-do item."""
    employee = _get_employee(request)
    if not employee:
        return JsonResponse(
            {"error": _("Your account is not linked to an employee record.")},
            status=403,
        )

    todo = get_object_or_404(
        EmployeeDailyTodo, pk=pk, employee_id=employee, is_active=True
    )
    todo.is_completed = not todo.is_completed
    todo.save()
    return JsonResponse({"item": _serialize_todo(todo)})


@login_required
@require_POST
def daily_todo_update(request, pk):
    """Update title, notes, priority, or date on an employee-owned to-do item."""
    employee = _get_employee(request)
    if not employee:
        return JsonResponse(
            {"error": _("Your account is not linked to an employee record.")},
            status=403,
        )

    todo = get_object_or_404(
        EmployeeDailyTodo, pk=pk, employee_id=employee, is_active=True
    )
    payload = _parse_payload(request)

    if "title" in payload:
        title = str(payload.get("title", "")).strip()
        if not title:
            return JsonResponse({"error": _("Task title is required.")}, status=400)
        if len(title) > 255:
            return JsonResponse(
                {"error": _("Task title cannot exceed 255 characters.")}, status=400
            )
        todo.title = title

    if "notes" in payload:
        todo.notes = str(payload.get("notes", "") or "").strip()

    if "priority" in payload:
        priority = str(payload.get("priority", "")).strip().lower()
        if priority in VALID_PRIORITIES:
            todo.priority = priority

    if "todo_date" in payload:
        todo.todo_date = _parse_date(payload.get("todo_date"), fallback=todo.todo_date)

    try:
        todo.save()
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=400)

    return JsonResponse({"item": _serialize_todo(todo)})


@login_required
@require_POST
def daily_todo_delete(request, pk):
    """Delete an employee-owned daily to-do item."""
    employee = _get_employee(request)
    if not employee:
        return JsonResponse(
            {"error": _("Your account is not linked to an employee record.")},
            status=403,
        )

    todo = get_object_or_404(
        EmployeeDailyTodo, pk=pk, employee_id=employee, is_active=True
    )
    todo_id = todo.id
    todo.delete()
    return JsonResponse({"deleted": todo_id})
