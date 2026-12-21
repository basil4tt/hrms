"""
base/cbv/shift_group.py

Views for Admin-managed Shift Groups (e.g. Infra Team), the live On-Call
Support View (active-now cards + By Shift / By Employee tabs), and same-day
assigned-shift-only Shift Swap requests with single approval (opposite
employee OR manager) and immediate FYI notifications to HR and Manager(s).
"""

from datetime import date, timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.http import require_POST

from base.forms import ShiftGroupForm
from base.models import ShiftGroup, ShiftSwapRequest
from base.services.shift_swap import (
    _get_group_allowed_shifts,
    _get_group_managers,
    _get_group_members,
    _get_published_roster_entry,
    build_on_call_data,
    cancel_swap_request,
    create_swap_request,
    format_shift_with_time,
    get_accessible_shift_groups,
    get_eligible_swap_targets,
    get_member_shift_groups,
    get_shift_schedule_map,
    is_hr_or_approver,
    is_shift_group_admin,
    respond_to_swap,
    user_can_access_shift_groups_module,
    user_can_manage_group_swaps,
    user_can_respond_to_swap,
    user_can_view_group,
)
from employee.models import Employee
from horilla.methods import handle_no_permission
from horilla.week import week_start
from horilla_views.cbv_methods import login_required


def _parse_date(value, fallback):
    try:
        return date.fromisoformat(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def _modal_reload_response():
    return HttpResponse(
        "<script>"
        "$('#genericModal').removeClass('oh-modal--show');"
        "window.location.reload();"
        "</script>"
    )


def _decorate_swaps(swaps, user):
    """Attach formatted shift time labels and can_respond / can_cancel flags."""
    emp = getattr(user, "employee_get", None)
    shift_ids = set()
    for s in swaps:
        shift_ids.add(s.requester_shift_id)
        shift_ids.add(s.target_shift_id)
    sched_map = get_shift_schedule_map(shift_ids)
    for s in swaps:
        s.requester_shift_label = format_shift_with_time(
            s.requester_shift, s.swap_date, sched_map=sched_map
        )
        s.target_shift_label = format_shift_with_time(
            s.target_shift, s.swap_date, sched_map=sched_map
        )
        can_resp, resp_role = user_can_respond_to_swap(user, s)
        s.can_respond = can_resp
        s.respond_role = resp_role
        s.can_cancel = bool(
            s.status == ShiftSwapRequest.STATUS_PENDING
            and (user.is_superuser or (emp and emp.pk == s.requester_id))
        )
    return swaps


# ---------------------------------------------------------------------------
# Shift Groups — List & Admin CRUD
# ---------------------------------------------------------------------------


@method_decorator(login_required, name="dispatch")
class ShiftGroupListView(View):
    template_name = "base/shift_group/group_list.html"

    def get(self, request, *args, **kwargs):
        if not user_can_access_shift_groups_module(request.user):
            return handle_no_permission(request)
        groups = list(get_accessible_shift_groups(request.user))
        emp = getattr(request.user, "employee_get", None)
        pending_count = 0
        if emp:
            pending_qs = ShiftSwapRequest._base_manager.filter(
                status=ShiftSwapRequest.STATUS_PENDING
            ).filter(Q(target_employee=emp) | Q(group__managers=emp) | Q(requester__employee_work_info__reporting_manager_id=emp) | Q(target_employee__employee_work_info__reporting_manager_id=emp))
            if is_hr_or_approver(request.user) or is_shift_group_admin(request.user):
                pending_qs = ShiftSwapRequest._base_manager.filter(
                    status=ShiftSwapRequest.STATUS_PENDING
                )
            pending_count = pending_qs.distinct().count()
        elif is_hr_or_approver(request.user) or is_shift_group_admin(request.user):
            pending_count = ShiftSwapRequest._base_manager.filter(
                status=ShiftSwapRequest.STATUS_PENDING
            ).count()

        shift_ids = set()
        for g in groups:
            for sh in _get_group_allowed_shifts(g):
                shift_ids.add(sh.pk)
        sched_map = get_shift_schedule_map(shift_ids)
        today = timezone.localdate()
        for g in groups:
            g.shift_badges = [
                {
                    "name": sh.employee_shift,
                    "label": format_shift_with_time(sh, today, sched_map=sched_map),
                }
                for sh in _get_group_allowed_shifts(g).order_by("id")
            ]
            g.member_count = _get_group_members(g).count()
            g.manager_names = ", ".join(str(m) for m in _get_group_managers(g))
            g.pending_swaps = ShiftSwapRequest._base_manager.filter(
                group=g, status=ShiftSwapRequest.STATUS_PENDING
            ).count()

        return render(
            request,
            self.template_name,
            {
                "groups": groups,
                "can_admin": is_shift_group_admin(request.user),
                "pending_count": pending_count,
            },
        )


@method_decorator(login_required, name="dispatch")
class ShiftGroupFormView(View):
    template_name = "base/shift_group/group_form.html"

    def _get_group(self, pk):
        if not pk:
            return None
        return get_object_or_404(ShiftGroup._base_manager, pk=pk)

    def get(self, request, *args, **kwargs):
        if not is_shift_group_admin(request.user):
            return handle_no_permission(request)
        group = self._get_group(kwargs.get("pk"))
        form = ShiftGroupForm(instance=group)
        return render(
            request,
            self.template_name,
            {"form": form, "group": group},
        )

    def post(self, request, *args, **kwargs):
        if not is_shift_group_admin(request.user):
            return handle_no_permission(request)
        group = self._get_group(kwargs.get("pk"))
        form = ShiftGroupForm(request.POST, instance=group)
        if form.is_valid():
            obj = form.save()
            messages.success(
                request,
                _("Shift group '%(name)s' saved.") % {"name": obj.name},
            )
            if request.headers.get("HX-Request"):
                return _modal_reload_response()
            return redirect("shift-group-detail", pk=obj.pk)
        return render(
            request,
            self.template_name,
            {"form": form, "group": group},
            status=400,
        )


@method_decorator(login_required, name="dispatch")
@method_decorator(require_POST, name="dispatch")
class ShiftGroupDeleteView(View):
    def post(self, request, *args, **kwargs):
        if not is_shift_group_admin(request.user):
            return handle_no_permission(request)
        group = get_object_or_404(ShiftGroup._base_manager, pk=kwargs.get("pk"))
        group.is_active = False
        group.save(update_fields=["is_active"])
        messages.success(
            request, _("Shift group '%(name)s' archived.") % {"name": group.name}
        )
        return redirect("shift-group-list")


# ---------------------------------------------------------------------------
# On-Call Support View & Group Shift Board
# ---------------------------------------------------------------------------


@method_decorator(login_required, name="dispatch")
class ShiftGroupBoardView(View):
    template_name = "base/shift_group/on_call_board.html"

    def get(self, request, *args, **kwargs):
        group = get_object_or_404(ShiftGroup._base_manager, pk=kwargs.get("pk"), is_active=True)
        if not user_can_view_group(request.user, group):
            return handle_no_permission(request)

        today = timezone.localdate()
        default_from = week_start(today)
        from_date = _parse_date(request.GET.get("from_date"), default_from)
        to_date = _parse_date(
            request.GET.get("to_date"), from_date + timedelta(days=6)
        )
        if to_date < from_date:
            to_date = from_date
        if (to_date - from_date).days > 30:
            to_date = from_date + timedelta(days=30)

        view_mode = request.GET.get("view", "shift")
        if view_mode not in ("shift", "employee"):
            view_mode = "shift"

        viewer = getattr(request.user, "employee_get", None)
        board = build_on_call_data(group, from_date, to_date, viewer=viewer)
        pending_swaps = list(
            ShiftSwapRequest._base_manager.filter(
                group=group, status=ShiftSwapRequest.STATUS_PENDING
            )
            .select_related(
                "group",
                "requester",
                "target_employee",
                "requester_shift",
                "target_shift",
            )
            .order_by("swap_date", "-created_at")[:10]
        )
        _decorate_swaps(pending_swaps, request.user)

        prev_from = (from_date - timedelta(days=7)).isoformat()
        prev_to = (from_date - timedelta(days=1)).isoformat()
        next_from = (from_date + timedelta(days=7)).isoformat()
        next_to = (from_date + timedelta(days=13)).isoformat()

        context = {
            **board,
            "view_mode": view_mode,
            "can_admin": is_shift_group_admin(request.user),
            "pending_swaps": pending_swaps,
            "prev_from": prev_from,
            "prev_to": prev_to,
            "next_from": next_from,
            "next_to": next_to,
        }
        return render(request, self.template_name, context)


# ---------------------------------------------------------------------------
# Shift Swaps Hub, Create Modal, Detail Modal, Respond & Cancel
# ---------------------------------------------------------------------------


@method_decorator(login_required, name="dispatch")
class ShiftSwapListView(View):
    template_name = "base/shift_group/swap_list.html"

    def get(self, request, *args, **kwargs):
        if not user_can_access_shift_groups_module(request.user):
            return handle_no_permission(request)

        emp = getattr(request.user, "employee_get", None)
        can_manage = user_can_manage_group_swaps(request.user)
        tab = request.GET.get("tab") or ("incoming" if emp else "approvals")
        if tab == "approvals" and not can_manage:
            tab = "incoming"
        if tab not in ("my", "incoming", "approvals"):
            tab = "incoming"

        base_qs = ShiftSwapRequest._base_manager.select_related(
            "group",
            "requester__employee_work_info__reporting_manager_id",
            "target_employee__employee_work_info__reporting_manager_id",
            "requester_shift",
            "target_shift",
            "responded_by",
        ).order_by("-created_at", "-id")

        my_qs = base_qs.filter(requester=emp) if emp else base_qs.none()
        incoming_qs = base_qs.filter(target_employee=emp) if emp else base_qs.none()

        if can_manage:
            if is_shift_group_admin(request.user) or is_hr_or_approver(request.user):
                approvals_qs = base_qs
            else:
                approvals_qs = base_qs.filter(
                    Q(group__managers=emp)
                    | Q(requester__employee_work_info__reporting_manager_id=emp)
                    | Q(target_employee__employee_work_info__reporting_manager_id=emp)
                ).distinct()
        else:
            approvals_qs = base_qs.none()

        status_filter = request.GET.get("status", "")
        if status_filter in (
            ShiftSwapRequest.STATUS_PENDING,
            ShiftSwapRequest.STATUS_APPROVED,
            ShiftSwapRequest.STATUS_REJECTED,
            ShiftSwapRequest.STATUS_CANCELLED,
        ):
            my_qs = my_qs.filter(status=status_filter)
            incoming_qs = incoming_qs.filter(status=status_filter)
            approvals_qs = approvals_qs.filter(status=status_filter)

        if tab == "my":
            swaps = list(my_qs[:100])
        elif tab == "approvals":
            swaps = list(approvals_qs[:100])
        else:
            swaps = list(incoming_qs[:100])

        _decorate_swaps(swaps, request.user)

        incoming_pending_count = (
            ShiftSwapRequest._base_manager.filter(
                target_employee=emp, status=ShiftSwapRequest.STATUS_PENDING
            ).count()
            if emp
            else 0
        )
        approvals_pending_count = (
            approvals_qs.filter(status=ShiftSwapRequest.STATUS_PENDING).count()
            if can_manage and not status_filter
            else (
                ShiftSwapRequest._base_manager.filter(
                    status=ShiftSwapRequest.STATUS_PENDING
                ).count()
                if (is_shift_group_admin(request.user) or is_hr_or_approver(request.user))
                else 0
            )
        )

        open_swap_id = request.GET.get("open", "")
        groups = list(get_member_shift_groups(emp)) if emp else []

        return render(
            request,
            self.template_name,
            {
                "swaps": swaps,
                "tab": tab,
                "status_filter": status_filter,
                "can_manage": can_manage,
                "incoming_pending_count": incoming_pending_count,
                "approvals_pending_count": approvals_pending_count,
                "member_groups": groups,
                "open_swap_id": open_swap_id if open_swap_id.isdigit() else "",
            },
        )


@method_decorator(login_required, name="dispatch")
class ShiftSwapCreateView(View):
    template_name = "base/shift_group/swap_form.html"

    def _context(self, request, group_id=None, target_id=None, swap_date=None, reason="", error=""):
        emp = getattr(request.user, "employee_get", None)
        groups = list(get_member_shift_groups(emp))
        selected_group = None
        if group_id:
            selected_group = next((g for g in groups if str(g.pk) == str(group_id)), None)
        if not selected_group and groups:
            selected_group = groups[0]

        today = timezone.localdate()
        parsed_date = _parse_date(swap_date, today)
        my_entry = (
            _get_published_roster_entry(emp, parsed_date)
            if emp
            else None
        )
        my_shift_label = (
            format_shift_with_time(my_entry.shift, parsed_date) if my_entry else ""
        )
        allowed_ids = (
            set(_get_group_allowed_shifts(selected_group).values_list("pk", flat=True))
            if selected_group
            else set()
        )
        my_shift_swappable = bool(my_entry and my_entry.shift_id in allowed_ids)
        targets = (
            get_eligible_swap_targets(selected_group, emp, parsed_date)
            if selected_group and emp and my_shift_swappable
            else []
        )
        return {
            "groups": groups,
            "selected_group": selected_group,
            "swap_date": parsed_date,
            "today": today,
            "selected_target_id": str(target_id or ""),
            "my_entry": my_entry,
            "my_shift_label": my_shift_label,
            "my_shift_swappable": my_shift_swappable,
            "targets": targets,
            "reason": reason,
            "error": error,
        }

    def get(self, request, *args, **kwargs):
        emp = getattr(request.user, "employee_get", None)
        if not emp or not get_member_shift_groups(emp).exists():
            return handle_no_permission(request)
        ctx = self._context(
            request,
            group_id=request.GET.get("group"),
            target_id=request.GET.get("target"),
            swap_date=request.GET.get("date"),
        )
        return render(request, self.template_name, ctx)

    def post(self, request, *args, **kwargs):
        emp = getattr(request.user, "employee_get", None)
        if not emp or not get_member_shift_groups(emp).exists():
            return handle_no_permission(request)
        group_id = request.POST.get("group")
        target_id = request.POST.get("target")
        date_str = request.POST.get("swap_date")
        reason = request.POST.get("reason", "")

        try:
            group = get_object_or_404(ShiftGroup._base_manager, pk=group_id, is_active=True)
            target = get_object_or_404(Employee, pk=target_id, is_active=True)
            swap_date = date.fromisoformat(date_str)
            swap = create_swap_request(
                group=group,
                requester=emp,
                target_employee=target,
                swap_date=swap_date,
                reason=reason,
                actor_user=request.user,
            )
        except (ValidationError, ValueError) as exc:
            msg = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            ctx = self._context(
                request,
                group_id=group_id,
                target_id=target_id,
                swap_date=date_str,
                reason=reason,
                error=msg,
            )
            return render(request, self.template_name, ctx, status=400)

        messages.success(
            request,
            _("Swap request #%(id)s sent. Opposite employee, manager(s), and HR have been notified.")
            % {"id": swap.pk},
        )
        if request.headers.get("HX-Request"):
            return _modal_reload_response()
        return redirect("shift-swap-list")


@method_decorator(login_required, name="dispatch")
class ShiftSwapTargetsView(View):
    """HTMX partial returning eligible targets & viewer shift for (group, date)."""

    def get(self, request, *args, **kwargs):
        emp = getattr(request.user, "employee_get", None)
        group = ShiftGroup._base_manager.filter(
            pk=request.GET.get("group"), is_active=True, members=emp
        ).first() if emp else None
        swap_date = _parse_date(request.GET.get("swap_date"), timezone.localdate())
        my_entry = _get_published_roster_entry(emp, swap_date) if emp else None
        allowed_ids = (
            set(_get_group_allowed_shifts(group).values_list("pk", flat=True))
            if group
            else set()
        )
        my_shift_swappable = bool(my_entry and my_entry.shift_id in allowed_ids)
        targets = (
            get_eligible_swap_targets(group, emp, swap_date)
            if group and emp and my_shift_swappable
            else []
        )
        return JsonResponse(
            {
                "my_shift": format_shift_with_time(my_entry.shift, swap_date) if my_entry else "",
                "swappable": my_shift_swappable,
                "targets": [
                    {
                        "id": t["employee"].pk,
                        "name": str(t["employee"]),
                        "shift": t["shift"].employee_shift,
                        "time_label": t["time_label"],
                    }
                    for t in targets
                ],
            }
        )


@method_decorator(login_required, name="dispatch")
class ShiftSwapDetailView(View):
    template_name = "base/shift_group/swap_detail.html"

    def get(self, request, *args, **kwargs):
        swap = get_object_or_404(
            ShiftSwapRequest._base_manager.select_related(
                "group",
                "requester__employee_work_info__reporting_manager_id",
                "target_employee__employee_work_info__reporting_manager_id",
                "requester_shift",
                "target_shift",
                "responded_by",
            ),
            pk=kwargs.get("pk"),
        )
        if not user_can_view_group(request.user, swap.group):
            return handle_no_permission(request)
        _decorate_swaps([swap], request.user)
        return render(request, self.template_name, {"swap": swap})


@method_decorator(login_required, name="dispatch")
@method_decorator(require_POST, name="dispatch")
class ShiftSwapRespondView(View):
    def post(self, request, *args, **kwargs):
        action = request.POST.get("action", "")
        note = request.POST.get("decision_note", "")
        try:
            swap = respond_to_swap(
                swap_id=kwargs.get("pk"), user=request.user, action=action, decision_note=note
            )
        except PermissionDenied as exc:
            messages.error(request, str(exc))
            return redirect("shift-swap-list")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("shift-swap-list")

        if swap.status == ShiftSwapRequest.STATUS_APPROVED:
            messages.success(
                request,
                _("Shift swap #%(id)s approved and applied to the roster.")
                % {"id": swap.pk},
            )
        else:
            messages.info(
                request,
                _("Shift swap #%(id)s rejected.") % {"id": swap.pk},
            )
        if request.headers.get("HX-Request"):
            return _modal_reload_response()
        return redirect("shift-swap-list")


@method_decorator(login_required, name="dispatch")
@method_decorator(require_POST, name="dispatch")
class ShiftSwapCancelView(View):
    def post(self, request, *args, **kwargs):
        try:
            swap = cancel_swap_request(swap_id=kwargs.get("pk"), user=request.user)
        except PermissionDenied as exc:
            messages.error(request, str(exc))
            return redirect("shift-swap-list")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("shift-swap-list")

        messages.success(
            request,
            _("Shift swap #%(id)s cancelled.") % {"id": swap.pk},
        )
        if request.headers.get("HX-Request"):
            return _modal_reload_response()
        return redirect("shift-swap-list")
