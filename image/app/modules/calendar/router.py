"""Central calendar module — aggregates vacations, appointments and public holidays."""

import logging
from datetime import date

from core import settings_store
from core.module_repos import get_module_stores, read_all
from core.state import get_storage
from core.templates import templates
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calendar")

_APPT_TYPE_ICONS = {
    "training": "book-open",
    "conference": "mic",
    "team_event": "users",
    "business_trip": "plane",
    "other": "calendar",
}
_APPT_TYPE_LABELS = {
    "training": "Training",
    "conference": "Conference",
    "team_event": "Team Event",
    "business_trip": "Business Trip",
    "other": "Other",
}
ALL_APPT_TYPES = list(_APPT_TYPE_ICONS.keys())


def _sprint_anchor(cfg: dict) -> "date | None":
    raw = cfg.get("sprint_anchor_date", "")
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _load_entries(cfg: dict, storage, year: int | None) -> tuple[list, list, list]:
    """Load vac, appt and task entries (year None: all years). Returns (vac_entries, appt_entries, task_entries)."""
    from modules.appointments.storage import AppointmentStorage
    from modules.tasks.storage import TaskStorage
    from modules.vacations.storage import VacationStorage

    modules = cfg.get("modules_enabled", {})

    def load(module: str, read) -> list[dict]:
        if not storage or not modules.get(module, True):
            return []
        return read_all(get_module_stores(module, storage), read)

    vac_entries = load("vacations", lambda s: VacationStorage(s).list_entries(year))
    appt_entries = load("appointments", lambda s: AppointmentStorage(s).list_entries(year))
    task_entries = load("tasks", lambda s: TaskStorage(s).list_tasks())
    return vac_entries, appt_entries, task_entries


@router.get("", response_class=HTMLResponse)
async def calendar_view(request: Request, year: int = 0, month: int = 0):
    from modules.vacations.holidays_helper import get_calendar_data

    today = date.today()
    # A hand-typed address must not end in an error page.
    if not 1900 <= year <= 2200:
        year = today.year
    if not 1 <= month <= 12:
        month = today.month

    cfg = settings_store.load()
    state = cfg.get("vacation_state", "BY")
    language = cfg.get("holiday_language", "de")
    modules = cfg.get("modules_enabled", {})
    storage = get_storage()

    vac_entries, appt_entries, task_entries = _load_entries(cfg, storage, year)

    anchor = _sprint_anchor(cfg)
    prefix = cfg.get("sprint_name_prefix", "PFM Sprint")
    duration_weeks = int(cfg.get("sprint_duration_weeks", 3))

    show_weekends = cfg.get("calendar_show_weekends", True)
    cal = get_calendar_data(
        year,
        month,
        state,
        vac_entries,
        language,
        appointment_entries=appt_entries,
        task_entries=task_entries,
        sprint_anchor=anchor,
        sprint_prefix=prefix,
        sprint_duration_weeks=duration_weeks,
    )

    # Current sprint info for header
    current_sprint = None
    if anchor:
        from modules.calendar.sprint_helper import get_sprint_for_date

        current_sprint = get_sprint_for_date(today, anchor, prefix, duration_weeks)

    categories = storage.get_categories() if storage else []

    return templates.TemplateResponse(
        request,
        "modules/calendar/index.html",
        {
            "cal": cal,
            "vac_entries": vac_entries,
            "appt_entries": appt_entries,
            "task_entries": task_entries,
            "categories": categories,
            "active_module": "calendar",
            "show_vacations": modules.get("vacations", True),
            "show_appointments": modules.get("appointments", True),
            "sprint_configured": anchor is not None,
            "current_sprint": current_sprint,
            "type_icons": _APPT_TYPE_ICONS,
            "show_weekends": show_weekends,
            "holiday_ics_profiles": settings_store.get_holiday_ics_profiles(),
        },
    )


@router.get("/capacity", response_class=HTMLResponse)
async def capacity_view(request: Request, year: int = 0):
    today = date.today()
    if not year:
        year = today.year

    cfg = settings_store.load()
    anchor = _sprint_anchor(cfg)
    if not anchor:
        return RedirectResponse("/settings?saved=0#sprints", status_code=303)

    prefix = cfg.get("sprint_name_prefix", "PFM Sprint")
    duration_weeks = int(cfg.get("sprint_duration_weeks", 3))
    state = cfg.get("vacation_state", "BY")
    blocked_types = cfg.get("sprint_blocked_appointment_types", [])
    modules = cfg.get("modules_enabled", {})
    storage = get_storage()

    # All years at once: sprints straddle year boundaries, and joining per-year
    # lists would count an entry that touches two years twice.
    all_vac, all_appt, _ = _load_entries(cfg, storage, None)

    from modules.calendar.sprint_helper import capacity_for_sprint, get_sprints_in_year

    sprints_raw = get_sprints_in_year(year, anchor, prefix, duration_weeks)
    sprints = [capacity_for_sprint(sp, all_vac, all_appt, blocked_types, state, today=today) for sp in sprints_raw]

    categories = storage.get_categories() if storage else []

    return templates.TemplateResponse(
        request,
        "modules/calendar/capacity.html",
        {
            "sprints": sprints,
            "year": year,
            "prev_year": year - 1,
            "next_year": year + 1,
            "today": today,
            "blocked_types": blocked_types,
            "type_labels": _APPT_TYPE_LABELS,
            "type_icons": _APPT_TYPE_ICONS,
            "categories": categories,
            "active_module": "calendar",
            "show_vacations": modules.get("vacations", True),
            "show_appointments": modules.get("appointments", True),
        },
    )


@router.get("/holiday.ics")
async def export_holiday_ics(date: str = "", name: str = "", profile: str = ""):
    from datetime import date as _date

    from modules.vacations.ics_generator import generate_holiday_ics, holiday_profile_filename

    if not date or not name:
        raise HTTPException(status_code=400, detail="date and name are required")
    try:
        _date.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from None
    if profile:
        profile_obj = settings_store.get_holiday_ics_profile(profile)
        if not profile_obj:
            raise HTTPException(status_code=404, detail="Holiday ICS profile not found")
    else:
        # Plain download without a profile, like the Outlook button for vacations.
        profile_obj = {"name": "holiday"}
    content = generate_holiday_ics(name, date, profile_obj)
    filename = holiday_profile_filename(profile_obj, date, name)
    return Response(
        content=content,
        media_type="text/calendar",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ── Redirects from old module calendars ────────────────────────────────────


@router.get("/vacations-redirect")
async def vacations_calendar_redirect(year: int = 0, month: int = 0):
    params = []
    if year:
        params.append(f"year={year}")
    if month:
        params.append(f"month={month}")
    qs = "?" + "&".join(params) if params else ""
    return RedirectResponse(f"/calendar{qs}", status_code=301)
