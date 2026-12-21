"""
Service layer for Shift Groups (e.g. Infra Team), On-Call Support View,
and same-day shift swap requests with single approval (opposite employee
OR manager) and immediate FYI notifications to HR and Manager(s).
"""

import logging
from datetime import date, timedelta
from urllib.parse import urlencode

from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from base.models import (
    EmployeeShift,
    EmployeeShiftSchedule,
    Roster,
    ShiftGroup,
    ShiftSwapRequest,
)
from employee.models import Employee, EmployeeWorkInformation
from horilla_auth.models import HorillaUser
from notifications.signals import notify

logger = logging.getLogger(__name__)

HR_GROUP_NAMES = ("HR Manager", "HR")
DEFAULT_SWAP_SHIFT_NAMES = ("morning", "evening", "night")


def _fmt_time(t):
    if not t:
        return ""
    return t.strftime("%I:%M %p").lstrip("0")


def get_shift_schedule_map(shift_ids):
    """
    Return {(shift_id, weekday_lower): dict(start, end, is_night, label)}
    for the given EmployeeShift ids.
    """
    shift_ids = {int(s) for s in shift_ids if s}
    if not shift_ids:
        return {}
    sched_map = {}
    qs = EmployeeShiftSchedule._base_manager.filter(
        shift_id_id__in=shift_ids, is_active=True
    ).select_related("day")
    for s in qs:
        if not s.day or not s.start_time or not s.end_time:
            continue
        is_night = bool(s.is_night_shift or s.end_time <= s.start_time)
        label = f"{_fmt_time(s.start_time)} - {_fmt_time(s.end_time)}"
        sched_map[(s.shift_id_id, s.day.day.lower())] = {
            "start": s.start_time,
            "end": s.end_time,
            "is_night": is_night,
            "label": label,
        }
    return sched_map


def get_shift_time_label(shift, on_date, sched_map=None):
    """Return '7:00 AM - 4:00 PM' for a shift on a given date, or ''."""
    if not shift or not on_date:
        return ""
    if sched_map is None:
        sched_map = get_shift_schedule_map([shift.pk])
    info = sched_map.get((shift.pk, on_date.strftime("%A").lower()))
    return info["label"] if info else ""


def format_shift_with_time(shift, on_date, sched_map=None):
    """Return 'Morning (7:00 AM - 4:00 PM)'."""
    if not shift:
        return ""
    label = get_shift_time_label(shift, on_date, sched_map=sched_map)
    return f"{shift.employee_shift} ({label})" if label else shift.employee_shift


def shift_css_tone(shift_name):
    """Return CSS style dict key matching Morning / Evening / Night / default."""
    name = (shift_name or "").strip().lower()
    if "morning" in name:
        return "morning"
    if "evening" in name:
        return "evening"
    if "night" in name:
        return "night"
    return "default"


def _employee_for_user(user):
    if not user or not user.is_authenticated:
        return None
    return getattr(user, "employee_get", None)


def is_shift_group_admin(user):
    if not user or not user.is_authenticated:
        return False
    return bool(
        user.is_superuser
        or user.has_perm("base.add_shiftgroup")
        or user.has_perm("base.change_shiftgroup")
        or user.has_perm("base.delete_shiftgroup")
    )


def is_hr_or_approver(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or user.has_perm("base.approve_shiftswaprequest"):
        return True
    return user.groups.filter(name__in=HR_GROUP_NAMES).exists()


def _reporting_manager_of(employee):
    work_info = getattr(employee, "employee_work_info", None)
    return getattr(work_info, "reporting_manager_id", None) if work_info else None


def get_accessible_shift_groups(user):
    """
    Active ShiftGroups visible to ``user``.
    Admins/HR/approvers/view_shiftgroup holders see all active groups.
    Regular employees only see groups where they are a member, group manager,
    or reporting manager of at least one member.
    """
    if not user or not user.is_authenticated:
        return ShiftGroup.objects.none()
    base_qs = ShiftGroup._base_manager.filter(is_active=True).prefetch_related(
        "allowed_shifts", "managers", "members"
    )
    if (
        is_shift_group_admin(user)
        or is_hr_or_approver(user)
        or user.has_perm("base.view_shiftgroup")
    ):
        return base_qs.order_by("name")
    emp = _employee_for_user(user)
    if not emp:
        return ShiftGroup.objects.none()
    return (
        base_qs.filter(
            Q(members=emp)
            | Q(managers=emp)
            | Q(members__employee_work_info__reporting_manager_id=emp)
        )
        .distinct()
        .order_by("name")
    )


def get_member_shift_groups(employee):
    """Active ShiftGroups where ``employee`` is a member (for My Roster view)."""
    if not employee:
        return ShiftGroup.objects.none()
    return (
        ShiftGroup._base_manager.filter(is_active=True, members=employee)
        .prefetch_related("allowed_shifts")
        .distinct()
        .order_by("name")
    )


def user_can_view_group(user, group):
    if not user or not user.is_authenticated or not group or not group.is_active:
        return False
    if (
        is_shift_group_admin(user)
        or is_hr_or_approver(user)
        or user.has_perm("base.view_shiftgroup")
    ):
        return True
    emp = _employee_for_user(user)
    if not emp:
        return False
    return (
        _get_group_members(group).filter(pk=emp.pk).exists()
        or _get_group_managers(group).filter(pk=emp.pk).exists()
        or Employee._base_manager.filter(
            shift_groups=group,
            employee_work_info__reporting_manager_id=emp,
        ).exists()
    )


def user_can_access_shift_groups_module(user):
    """Controls sidebar visibility: Infra members, managers, HR, and admins."""
    if not user or not user.is_authenticated:
        return False
    if (
        is_shift_group_admin(user)
        or is_hr_or_approver(user)
        or user.has_perm("base.view_shiftgroup")
    ):
        return True
    return get_accessible_shift_groups(user).exists()


def user_can_manage_group_swaps(user):
    """Whether ``user`` should see the Manager/HR Approvals tab."""
    if not user or not user.is_authenticated:
        return False
    if is_shift_group_admin(user) or is_hr_or_approver(user):
        return True
    emp = _employee_for_user(user)
    if not emp:
        return False
    return (
        ShiftGroup._base_manager.filter(is_active=True)
        .filter(
            Q(managers=emp)
            | Q(members__employee_work_info__reporting_manager_id=emp)
        )
        .exists()
    )


def user_can_respond_to_swap(user, swap):
    """
    Single-approval check: returns ``(allowed, role)``.
    Either the opposite employee (``target_employee``) OR an eligible manager
    (reporting manager of either party, group manager, or HR/approver) can
    approve or reject while ``swap.status == 'pending'``.
    The requester cannot approve their own request (unless superuser).
    """
    if not user or not user.is_authenticated or swap.status != ShiftSwapRequest.STATUS_PENDING:
        return False, ""
    emp = _employee_for_user(user)
    if emp and emp.pk == swap.requester_id and not user.is_superuser:
        return False, ""
    if emp and emp.pk == swap.target_employee_id:
        return True, ShiftSwapRequest.ROLE_PEER
    if emp:
        if _get_group_managers(swap.group).filter(pk=emp.pk).exists():
            return True, ShiftSwapRequest.ROLE_MANAGER
        req_mgr = _reporting_manager_of(swap.requester)
        tgt_mgr = _reporting_manager_of(swap.target_employee)
        if (req_mgr and req_mgr.pk == emp.pk) or (tgt_mgr and tgt_mgr.pk == emp.pk):
            return True, ShiftSwapRequest.ROLE_MANAGER
    if is_hr_or_approver(user):
        return True, ShiftSwapRequest.ROLE_HR_ADMIN
    return False, ""


def _resolve_manager_users(swap):
    """Return deduplicated active HorillaUsers for reporting & group managers."""
    users = {}
    candidates = []
    req_mgr = _reporting_manager_of(swap.requester)
    tgt_mgr = _reporting_manager_of(swap.target_employee)
    if req_mgr:
        candidates.append(req_mgr)
    if tgt_mgr:
        candidates.append(tgt_mgr)
    candidates.extend(
        _get_group_managers(swap.group).select_related("employee_user_id")
    )
    for emp in candidates:
        u = getattr(emp, "employee_user_id", None)
        if u and u.is_active:
            users[u.pk] = u
    return list(users.values())


def _resolve_hr_users():
    """Return deduplicated active HorillaUsers in HR Manager/HR group or with approve_shiftswaprequest."""
    hr_groups = Group.objects.filter(name__in=HR_GROUP_NAMES)
    qs = HorillaUser.objects.filter(is_active=True).filter(
        Q(groups__in=hr_groups)
        | Q(user_permissions__codename="approve_shiftswaprequest")
        | Q(groups__permissions__codename="approve_shiftswaprequest")
    ).distinct()
    return list(qs)


def _send_notification(sender, recipients, verb, redirect_url, icon="swap-horizontal-outline"):
    """Safely send in-app notification to each unique recipient user."""
    if not sender or not recipients:
        return
    seen = set()
    for user in recipients:
        if not user or not getattr(user, "is_active", True):
            continue
        if user.pk in seen:
            continue
        seen.add(user.pk)
        try:
            notify.send(
                sender,
                recipient=user,
                verb=verb,
                redirect=redirect_url,
                icon=icon,
            )
        except Exception:
            logger.exception("Failed sending shift swap notification to user %s", user.pk)


def _swap_redirect_url(swap):
    return f"{reverse('shift-swap-list')}?open={swap.pk}"


def _get_group_members(group):
    """Active members of ``group``, bypassing session company scoping."""
    return Employee._base_manager.filter(shift_groups=group, is_active=True)


def _get_group_managers(group):
    """Active managers of ``group``, bypassing session company scoping."""
    return Employee._base_manager.filter(managed_shift_groups=group, is_active=True)


def _get_group_allowed_shifts(group):
    """Active swappable shifts of ``group``, bypassing session company scoping."""
    return EmployeeShift._base_manager.filter(swap_enabled_groups=group, is_active=True)


def _get_published_roster_entry(employee, on_date, for_update=False):
    qs = Roster._base_manager.filter(
        employee=employee,
        date=on_date,
        is_active=True,
        is_published=True,
        is_off=False,
        shift__isnull=False,
    ).select_related("shift")
    if for_update:
        qs = qs.select_for_update(of=("self",))
    return qs.first()


def _is_swap_pair_eligible(group, viewer, viewer_entry, peer_entry, allowed_ids, today):
    """Return True if viewer can request a swap with peer_entry's employee."""
    if not viewer or not peer_entry or not viewer_entry:
        return False
    if peer_entry.employee_id == viewer.pk:
        return False
    if peer_entry.date < today:
        return False
    if viewer_entry.is_off or peer_entry.is_off:
        return False
    if not viewer_entry.shift_id or not peer_entry.shift_id:
        return False
    if viewer_entry.shift_id not in allowed_ids or peer_entry.shift_id not in allowed_ids:
        return False
    if viewer_entry.shift_id == peer_entry.shift_id:
        return False
    return True


def _swap_create_url(group, target_employee_id, swap_date):
    params = urlencode(
        {
            "group": group.pk,
            "target": target_employee_id,
            "date": swap_date.isoformat(),
        }
    )
    return f"{reverse('shift-swap-create')}?{params}"


def _employee_phone(emp):
    return getattr(emp, "phone", "") or ""


def _employee_email(emp):
    work_info = getattr(emp, "employee_work_info", None)
    return (getattr(work_info, "email", None) if work_info else None) or getattr(emp, "email", "") or ""


def _is_shift_active_now(sched_info, current_time, from_yesterday=False):
    """
    Determine whether a shift schedule is active at ``current_time``.
    Handles daytime shifts (start < end) and overnight shifts (end <= start).
    """
    if not sched_info:
        return False
    start = sched_info["start"]
    end = sched_info["end"]
    if sched_info["is_night"]:
        if from_yesterday:
            # Running past midnight until end time (e.g. 00:00 -> 07:00)
            return current_time < end
        # Evening start until midnight (e.g. 23:00 -> 23:59:59)
        return current_time >= start
    if from_yesterday:
        return False
    return start <= current_time < end


def build_on_call_data(group, from_date, to_date, viewer=None, now=None):
    """
    Build all context data for the On-Call Support View:
      - ``live_cards``: shift cards for right now (highlights ON DUTY NOW,
        handles 2-4 PM overlap & 11 PM-7 AM overnight Night shift)
      - ``date_range``: list of dates
      - ``by_shift_rows``: rows grouped by shift slot (Morning / Evening / Night / OFF)
      - ``by_employee_rows``: rows grouped by employee across ``date_range``
      - ``pending_swap_keys``: set of ``(employee_id, date)`` with pending swaps
    """
    if now is None:
        now = timezone.localtime()
    today = now.date()
    yesterday = today - timedelta(days=1)
    current_time = now.time()

    members = list(
        _get_group_members(group)
        .select_related("employee_work_info__department_id", "employee_work_info__job_position_id")
        .order_by("employee_first_name", "employee_last_name")
    )
    member_ids = [m.pk for m in members]
    allowed_shifts = list(_get_group_allowed_shifts(group).order_by("id"))
    allowed_ids = {s.pk for s in allowed_shifts}
    is_viewer_member = bool(viewer and viewer.pk in member_ids)

    # Fetch roster entries for range + yesterday/today for live on-call cards
    query_start = min(from_date, yesterday)
    query_end = max(to_date, today)
    roster_qs = list(
        Roster._base_manager.filter(
            employee_id__in=member_ids,
            date__range=(query_start, query_end),
            is_active=True,
            is_published=True,
        ).select_related("shift", "employee", "employee__employee_work_info")
    )

    all_shift_ids = set(allowed_ids) | {
        r.shift_id for r in roster_qs if r.shift_id
    }
    sched_map = get_shift_schedule_map(all_shift_ids)

    # Index roster by (employee_id, date)
    entry_map = {(r.employee_id, r.date): r for r in roster_qs}

    # Pending swap indicator
    pending_swaps = ShiftSwapRequest._base_manager.filter(
        group=group,
        status=ShiftSwapRequest.STATUS_PENDING,
        swap_date__range=(query_start, query_end),
    ).values_list("requester_id", "target_employee_id", "swap_date")
    pending_swap_keys = set()
    for req_id, tgt_id, sdate in pending_swaps:
        pending_swap_keys.add((req_id, sdate))
        pending_swap_keys.add((tgt_id, sdate))

    # Order shifts by start time on today (Morning 7 AM -> Evening 2 PM -> Night 11 PM)
    today_day = today.strftime("%A").lower()
    ordered_shifts = sorted(
        allowed_shifts,
        key=lambda s: (
            sched_map.get((s.pk, today_day), {}).get("start")
            or timezone.datetime.min.time(),
            s.pk,
        ),
    )

    # ---- Live "On Shift Now" cards ----
    live_cards = []
    for shift in ordered_shifts:
        sched_today = sched_map.get((shift.pk, today_day))
        sched_yest = sched_map.get((shift.pk, yesterday.strftime("%A").lower()))
        active_today = _is_shift_active_now(sched_today, current_time, from_yesterday=False)
        active_yest = _is_shift_active_now(sched_yest, current_time, from_yesterday=True)
        is_active_now = active_today or active_yest
        card_date = yesterday if (active_yest and not active_today) else today
        viewer_entry = entry_map.get((viewer.pk, card_date)) if is_viewer_member else None

        on_duty = []
        for emp in members:
            entry = entry_map.get((emp.pk, card_date))
            if not entry or entry.is_off or entry.shift_id != shift.pk:
                continue
            can_swap = (
                is_viewer_member
                and _is_swap_pair_eligible(group, viewer, viewer_entry, entry, allowed_ids, today)
                and (viewer.pk, card_date) not in pending_swap_keys
                and (emp.pk, card_date) not in pending_swap_keys
            )
            on_duty.append(
                {
                    "employee": emp,
                    "entry": entry,
                    "date": card_date,
                    "phone": _employee_phone(emp),
                    "email": _employee_email(emp),
                    "is_you": bool(viewer and emp.pk == viewer.pk),
                    "has_pending_swap": (emp.pk, card_date) in pending_swap_keys,
                    "can_swap": can_swap,
                    "swap_url": _swap_create_url(group, emp.pk, card_date) if can_swap else "",
                }
            )
        live_cards.append(
            {
                "shift": shift,
                "tone": shift_css_tone(shift.employee_shift),
                "time_label": (sched_yest if (active_yest and not active_today) else sched_today or {}).get("label", ""),
                "is_night": bool((sched_today or {}).get("is_night")),
                "is_active_now": is_active_now,
                "card_date": card_date,
                "from_yesterday": bool(active_yest and not active_today),
                "on_duty": on_duty,
            }
        )

    # ---- Date range ----
    date_range = [
        from_date + timedelta(days=i) for i in range((to_date - from_date).days + 1)
    ]

    # ---- Button 1: By Shift (On-Call Board) ----
    by_shift_rows = []
    # Keep track of any non-allowed shifts assigned so nothing is hidden
    extra_shift_ids = [
        sid for sid in sorted({r.shift_id for r in roster_qs if r.shift_id})
        if sid not in allowed_ids
    ]
    extra_shifts = list(EmployeeShift._base_manager.filter(pk__in=extra_shift_ids))
    all_row_shifts = ordered_shifts + extra_shifts

    for shift in all_row_shifts:
        day_label_sample = sched_map.get((shift.pk, today_day), {}).get("label", "")
        cells = []
        for d in date_range:
            d_label = sched_map.get((shift.pk, d.strftime("%A").lower()), {}).get("label", "")
            viewer_entry = entry_map.get((viewer.pk, d)) if is_viewer_member else None
            slot_people = []
            for emp in members:
                entry = entry_map.get((emp.pk, d))
                if not entry or entry.is_off or entry.shift_id != shift.pk:
                    continue
                can_swap = (
                    is_viewer_member
                    and _is_swap_pair_eligible(group, viewer, viewer_entry, entry, allowed_ids, today)
                    and (viewer.pk, d) not in pending_swap_keys
                    and (emp.pk, d) not in pending_swap_keys
                )
                slot_people.append(
                    {
                        "employee": emp,
                        "is_you": bool(viewer and emp.pk == viewer.pk),
                        "has_pending_swap": (emp.pk, d) in pending_swap_keys,
                        "can_swap": can_swap,
                        "swap_url": _swap_create_url(group, emp.pk, d) if can_swap else "",
                    }
                )
            cells.append(
                {
                    "date": d,
                    "is_today": d == today,
                    "time_label": d_label,
                    "people": slot_people,
                }
            )
        by_shift_rows.append(
            {
                "kind": "shift",
                "shift": shift,
                "label": shift.employee_shift,
                "time_label": day_label_sample,
                "tone": shift_css_tone(shift.employee_shift),
                "swappable": shift.pk in allowed_ids,
                "cells": cells,
            }
        )

    # OFF row
    off_cells = []
    for d in date_range:
        people = [
            {
                "employee": emp,
                "is_you": bool(viewer and emp.pk == viewer.pk),
                "can_swap": False,
                "swap_url": "",
                "has_pending_swap": False,
            }
            for emp in members
            if (entry_map.get((emp.pk, d)) and entry_map[(emp.pk, d)].is_off)
        ]
        off_cells.append({"date": d, "is_today": d == today, "time_label": "", "people": people})
    by_shift_rows.append(
        {
            "kind": "off",
            "shift": None,
            "label": _("OFF"),
            "time_label": "",
            "tone": "off",
            "swappable": False,
            "cells": off_cells,
        }
    )

    # ---- Button 2: By Employee Matrix ----
    sorted_members = sorted(
        members,
        key=lambda e: (0 if (viewer and e.pk == viewer.pk) else 1, e.employee_first_name.lower(), e.employee_last_name.lower()),
    )
    by_employee_rows = []
    for emp in sorted_members:
        cells = []
        for d in date_range:
            entry = entry_map.get((emp.pk, d))
            viewer_entry = entry_map.get((viewer.pk, d)) if is_viewer_member else None
            if not entry:
                cells.append(
                    {
                        "date": d,
                        "is_today": d == today,
                        "status": "unassigned",
                        "label": _("Unassigned"),
                        "time_label": "",
                        "tone": "unassigned",
                        "can_swap": False,
                        "swap_url": "",
                        "has_pending_swap": False,
                    }
                )
            elif entry.is_off:
                cells.append(
                    {
                        "date": d,
                        "is_today": d == today,
                        "status": "off",
                        "label": _("OFF"),
                        "time_label": "",
                        "tone": "off",
                        "can_swap": False,
                        "swap_url": "",
                        "has_pending_swap": False,
                    }
                )
            else:
                t_label = sched_map.get((entry.shift_id, d.strftime("%A").lower()), {}).get("label", "")
                can_swap = (
                    is_viewer_member
                    and _is_swap_pair_eligible(group, viewer, viewer_entry, entry, allowed_ids, today)
                    and (viewer.pk, d) not in pending_swap_keys
                    and (emp.pk, d) not in pending_swap_keys
                )
                cells.append(
                    {
                        "date": d,
                        "is_today": d == today,
                        "status": "shift",
                        "label": entry.shift.employee_shift if entry.shift else "",
                        "time_label": t_label,
                        "tone": shift_css_tone(entry.shift.employee_shift if entry.shift else ""),
                        "can_swap": can_swap,
                        "swap_url": _swap_create_url(group, emp.pk, d) if can_swap else "",
                        "has_pending_swap": (emp.pk, d) in pending_swap_keys,
                    }
                )
        by_employee_rows.append(
            {
                "employee": emp,
                "is_you": bool(viewer and emp.pk == viewer.pk),
                "department": emp.get_department(),
                "phone": _employee_phone(emp),
                "email": _employee_email(emp),
                "cells": cells,
            }
        )

    return {
        "group": group,
        "now": now,
        "today": today,
        "from_date": from_date,
        "to_date": to_date,
        "date_range": date_range,
        "members": members,
        "allowed_shifts": ordered_shifts,
        "is_viewer_member": is_viewer_member,
        "live_cards": live_cards,
        "by_shift_rows": by_shift_rows,
        "by_employee_rows": by_employee_rows,
    }


def get_eligible_swap_targets(group, requester, swap_date):
    """
    Return list of dicts ``{employee, shift, time_label}`` for members of
    ``group`` who have an assigned, published, non-OFF allowed shift on
    ``swap_date`` different from ``requester``'s shift.
    """
    if not group or not requester or not swap_date:
        return []
    allowed_ids = set(_get_group_allowed_shifts(group).values_list("pk", flat=True))
    req_entry = _get_published_roster_entry(requester, swap_date)
    if not req_entry or req_entry.shift_id not in allowed_ids:
        return []

    member_ids = list(
        _get_group_members(group).exclude(pk=requester.pk).values_list("pk", flat=True)
    )
    entries = list(
        Roster._base_manager.filter(
            employee_id__in=member_ids,
            date=swap_date,
            is_active=True,
            is_published=True,
            is_off=False,
            shift_id__in=allowed_ids,
        )
        .exclude(shift_id=req_entry.shift_id)
        .select_related("employee", "shift")
        .order_by("employee__employee_first_name", "employee__employee_last_name")
    )
    sched_map = get_shift_schedule_map([e.shift_id for e in entries])
    return [
        {
            "employee": e.employee,
            "shift": e.shift,
            "time_label": get_shift_time_label(e.shift, swap_date, sched_map=sched_map),
        }
        for e in entries
    ]


def create_swap_request(*, group, requester, target_employee, swap_date, reason="", actor_user=None):
    """
    Validate and create a same-day ShiftSwapRequest for assigned allowed shifts
    only, then send immediate actionable notifications to opposite employee &
    manager(s) and FYI notification to HR.
    """
    if not group or not group.is_active:
        raise ValidationError(_("Selected shift group is not active."))
    if not requester or not target_employee:
        raise ValidationError(_("Both requester and target employee are required."))
    if requester.pk == target_employee.pk:
        raise ValidationError(_("You cannot swap a shift with yourself."))
    if not _get_group_members(group).filter(pk=requester.pk).exists():
        raise ValidationError(_("You are not an active member of this shift group."))
    if not _get_group_members(group).filter(pk=target_employee.pk).exists():
        raise ValidationError(_("The selected employee is not an active member of this shift group."))
    today = timezone.localdate()
    if swap_date < today and not (actor_user and actor_user.is_superuser):
        raise ValidationError(_("You can only request swaps for today or a future date."))

    allowed_ids = set(_get_group_allowed_shifts(group).values_list("pk", flat=True))
    if not allowed_ids:
        raise ValidationError(_("No swappable shifts are configured for this group."))

    req_entry = _get_published_roster_entry(requester, swap_date)
    if not req_entry:
        raise ValidationError(
            _("You do not have a published working shift assigned on %(date)s.") % {"date": swap_date}
        )
    if req_entry.shift_id not in allowed_ids:
        raise ValidationError(
            _("Your shift (%(shift)s) is not eligible for swapping in %(group)s.")
            % {"shift": req_entry.shift, "group": group.name}
        )

    tgt_entry = _get_published_roster_entry(target_employee, swap_date)
    if not tgt_entry:
        raise ValidationError(
            _("%(emp)s does not have a published working shift assigned on %(date)s.")
            % {"emp": target_employee, "date": swap_date}
        )
    if tgt_entry.shift_id not in allowed_ids:
        raise ValidationError(
            _("%(emp)s's shift (%(shift)s) is not eligible for swapping in %(group)s.")
            % {"emp": target_employee, "shift": tgt_entry.shift, "group": group.name}
        )

    if req_entry.shift_id == tgt_entry.shift_id:
        raise ValidationError(_("Both employees are already assigned the same shift on this date."))

    conflict = ShiftSwapRequest._base_manager.filter(
        swap_date=swap_date,
        status=ShiftSwapRequest.STATUS_PENDING,
    ).filter(
        Q(requester__in=[requester, target_employee])
        | Q(target_employee__in=[requester, target_employee])
    ).first()
    if conflict:
        raise ValidationError(
            _("A pending shift swap already exists for one of these employees on %(date)s.")
            % {"date": swap_date}
        )

    with transaction.atomic():
        swap = ShiftSwapRequest.objects.create(
            group=group,
            requester=requester,
            target_employee=target_employee,
            swap_date=swap_date,
            requester_shift=req_entry.shift,
            target_shift=tgt_entry.shift,
            reason=(reason or "").strip(),
            status=ShiftSwapRequest.STATUS_PENDING,
        )

        sched_map = get_shift_schedule_map([req_entry.shift_id, tgt_entry.shift_id])
        req_label = format_shift_with_time(req_entry.shift, swap_date, sched_map)
        tgt_label = format_shift_with_time(tgt_entry.shift, swap_date, sched_map)
        date_str = swap_date.strftime("%d %b %Y")
        redirect_url = _swap_redirect_url(swap)

        def _dispatch_notifications():
            tgt_user = getattr(target_employee, "employee_user_id", None)
            mgr_users = _resolve_manager_users(swap)
            hr_users = _resolve_hr_users()

            if tgt_user:
                _send_notification(
                    requester,
                    [tgt_user],
                    f"{requester} wants to swap {req_label} with your {tgt_label} on {date_str} ({group.name}). Approve or reject.",
                    redirect_url,
                )

            actionable_pks = {tgt_user.pk} if tgt_user else set()
            mgr_only = [u for u in mgr_users if u.pk not in actionable_pks]
            if mgr_only:
                _send_notification(
                    requester,
                    mgr_only,
                    f"FYI / Approval: {requester} ({req_label}) requested a shift swap with {target_employee} ({tgt_label}) on {date_str} ({group.name}).",
                    redirect_url,
                )
                actionable_pks.update(u.pk for u in mgr_only)

            hr_only = [u for u in hr_users if u.pk not in actionable_pks]
            if hr_only:
                _send_notification(
                    requester,
                    hr_only,
                    f"FYI: {requester} ({req_label}) requested a shift swap with {target_employee} ({tgt_label}) on {date_str} ({group.name}).",
                    redirect_url,
                )

        transaction.on_commit(_dispatch_notifications)

    return swap


def respond_to_swap(*, swap_id, user, action, decision_note=""):
    """
    Approve or reject a pending ShiftSwapRequest.
    Single-approval model: opposite employee OR any eligible manager completes
    the request atomically and updates Roster (+ today's work info shift_id).
    """
    if action not in ("approve", "reject"):
        raise ValidationError(_("Invalid action."))

    actor_emp = _employee_for_user(user)
    with transaction.atomic():
        swap = (
            ShiftSwapRequest._base_manager.select_for_update(of=("self",))
            .select_related(
                "group",
                "requester__employee_user_id",
                "requester__employee_work_info__reporting_manager_id__employee_user_id",
                "target_employee__employee_user_id",
                "target_employee__employee_work_info__reporting_manager_id__employee_user_id",
                "requester_shift",
                "target_shift",
            )
            .get(pk=swap_id)
        )
        if swap.status != ShiftSwapRequest.STATUS_PENDING:
            raise ValidationError(
                _("This swap request has already been %(status)s.")
                % {"status": swap.get_status_display().lower()}
            )
        allowed, role = user_can_respond_to_swap(user, swap)
        if not allowed:
            raise PermissionDenied(_("You are not allowed to respond to this swap request."))

        now = timezone.now()
        note = (decision_note or "").strip()
        swap.responded_by = actor_emp
        swap.responded_role = role
        swap.responded_at = now
        swap.decision_note = note

        sched_map = get_shift_schedule_map([swap.requester_shift_id, swap.target_shift_id])
        req_label = format_shift_with_time(swap.requester_shift, swap.swap_date, sched_map)
        tgt_label = format_shift_with_time(swap.target_shift, swap.swap_date, sched_map)
        date_str = swap.swap_date.strftime("%d %b %Y")
        actor_name = str(actor_emp or user.get_username())
        redirect_url = _swap_redirect_url(swap)

        auto_cancelled = []
        if action == "approve":
            req_entry = _get_published_roster_entry(swap.requester, swap.swap_date, for_update=True)
            tgt_entry = _get_published_roster_entry(swap.target_employee, swap.swap_date, for_update=True)
            if not req_entry or not tgt_entry:
                raise ValidationError(
                    _("Cannot apply swap: one of the published roster shifts for %(date)s no longer exists.")
                    % {"date": swap.swap_date}
                )
            if (
                req_entry.shift_id != swap.requester_shift_id
                or tgt_entry.shift_id != swap.target_shift_id
            ):
                raise ValidationError(
                    _("Cannot apply swap: the assigned roster shifts for %(date)s were changed after this request was created.")
                    % {"date": swap.swap_date}
                )

            # Swap the two Roster rows atomically
            req_old_shift = req_entry.shift
            tgt_old_shift = tgt_entry.shift
            req_entry.shift = tgt_old_shift
            tgt_entry.shift = req_old_shift
            req_note = f"Swapped via #{swap.pk} with {swap.target_employee}"
            tgt_note = f"Swapped via #{swap.pk} with {swap.requester}"
            req_entry.notes = (f"{req_entry.notes} | {req_note}" if req_entry.notes else req_note)[:200]
            tgt_entry.notes = (f"{tgt_entry.notes} | {tgt_note}" if tgt_entry.notes else tgt_note)[:200]
            req_entry.save(update_fields=["shift", "notes"])
            tgt_entry.save(update_fields=["shift", "notes"])

            # If swap date is today, immediately sync EmployeeWorkInformation.shift_id
            if swap.swap_date == timezone.localdate():
                EmployeeWorkInformation._base_manager.filter(employee_id=swap.requester).update(
                    shift_id=tgt_old_shift
                )
                EmployeeWorkInformation._base_manager.filter(employee_id=swap.target_employee).update(
                    shift_id=req_old_shift
                )

            swap.status = ShiftSwapRequest.STATUS_APPROVED
            swap.applied_at = now
            swap.save(
                update_fields=[
                    "status",
                    "responded_by",
                    "responded_role",
                    "responded_at",
                    "decision_note",
                    "applied_at",
                ]
            )

            # Auto-cancel any conflicting pending requests on the same date
            conflicting = (
                ShiftSwapRequest._base_manager.select_for_update(of=("self",))
                .filter(
                    swap_date=swap.swap_date,
                    status=ShiftSwapRequest.STATUS_PENDING,
                )
                .exclude(pk=swap.pk)
                .filter(
                    Q(requester__in=[swap.requester, swap.target_employee])
                    | Q(target_employee__in=[swap.requester, swap.target_employee])
                )
                .select_related("requester__employee_user_id", "target_employee__employee_user_id")
            )
            for other in conflicting:
                other.status = ShiftSwapRequest.STATUS_CANCELLED
                other.decision_note = f"Auto-cancelled because Swap #{swap.pk} was approved."
                other.responded_at = now
                other.save(update_fields=["status", "decision_note", "responded_at"])
                auto_cancelled.append(other)

            msg = (
                f"Shift swap APPROVED by {actor_name} ({swap.get_responded_role_display()}): "
                f"{swap.requester} is now on {tgt_label} and {swap.target_employee} is now on "
                f"{req_label} on {date_str} ({swap.group.name})."
            )
            icon = "checkmark-circle-outline"
        else:
            swap.status = ShiftSwapRequest.STATUS_REJECTED
            swap.save(
                update_fields=[
                    "status",
                    "responded_by",
                    "responded_role",
                    "responded_at",
                    "decision_note",
                ]
            )
            msg = (
                f"Shift swap REJECTED by {actor_name} ({swap.get_responded_role_display()}): "
                f"{swap.requester} ({req_label}) ↔ {swap.target_employee} ({tgt_label}) "
                f"on {date_str} ({swap.group.name})."
            )
            if note:
                msg = f"{msg} Note: {note}"
            icon = "close-circle-outline"

        def _dispatch_notifications():
            sender = actor_emp or swap.requester
            recipients = [
                getattr(swap.requester, "employee_user_id", None),
                getattr(swap.target_employee, "employee_user_id", None),
            ]
            recipients.extend(_resolve_manager_users(swap))
            recipients.extend(_resolve_hr_users())
            _send_notification(sender, recipients, msg, redirect_url, icon=icon)

            for other in auto_cancelled:
                other_recips = [
                    getattr(other.requester, "employee_user_id", None),
                    getattr(other.target_employee, "employee_user_id", None),
                ]
                _send_notification(
                    sender,
                    other_recips,
                    f"Shift swap #{other.pk} on {date_str} was auto-cancelled because Swap #{swap.pk} was approved.",
                    _swap_redirect_url(other),
                    icon="information-circle-outline",
                )

        transaction.on_commit(_dispatch_notifications)

    return swap


def cancel_swap_request(*, swap_id, user):
    """Allow the requester (or superuser) to cancel a pending swap request."""
    actor_emp = _employee_for_user(user)
    with transaction.atomic():
        swap = (
            ShiftSwapRequest._base_manager.select_for_update(of=("self",))
            .select_related(
                "group",
                "requester__employee_user_id",
                "target_employee__employee_user_id",
                "requester_shift",
                "target_shift",
            )
            .get(pk=swap_id)
        )
        if swap.status != ShiftSwapRequest.STATUS_PENDING:
            raise ValidationError(_("Only pending swap requests can be cancelled."))
        if not user.is_superuser and (not actor_emp or actor_emp.pk != swap.requester_id):
            raise PermissionDenied(_("Only the requester can cancel this swap request."))

        swap.status = ShiftSwapRequest.STATUS_CANCELLED
        swap.responded_by = actor_emp
        swap.responded_at = timezone.now()
        swap.save(update_fields=["status", "responded_by", "responded_at"])

        date_str = swap.swap_date.strftime("%d %b %Y")
        redirect_url = _swap_redirect_url(swap)

        def _dispatch_notifications():
            sender = actor_emp or swap.requester
            recipients = [getattr(swap.target_employee, "employee_user_id", None)]
            recipients.extend(_resolve_manager_users(swap))
            recipients.extend(_resolve_hr_users())
            _send_notification(
                sender,
                recipients,
                f"Shift swap #{swap.pk} on {date_str} ({swap.group.name}) was cancelled by {swap.requester}.",
                redirect_url,
                icon="close-outline",
            )

        transaction.on_commit(_dispatch_notifications)

    return swap
