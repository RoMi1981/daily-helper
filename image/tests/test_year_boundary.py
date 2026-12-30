"""Vacations and appointments across New Year: shown in both years, charged to each year with its own days."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from modules.appointments.storage import AppointmentStorage
from modules.vacations.storage import VacationStorage

from tests.test_mcp_server import call, git, isolated_settings  # noqa: F401 — fixtures

# Bavaria: 28-31 December are 4 work days; 1 and 6 January are holidays, so
# 4, 5, 7 and 8 January are 4 more.
START, END = "2026-12-28", "2027-01-08"


@pytest.fixture()
def vacation(git):  # noqa: F811
    vs = VacationStorage(git)
    entry = vs.create_entry({"start_date": START, "end_date": END})
    vs.update_status(entry["id"], "approved")
    return vs


@pytest.mark.parametrize("storage_cls", [VacationStorage, AppointmentStorage])
def test_entry_is_listed_in_every_year_it_touches(git, storage_cls):  # noqa: F811
    """Filtering by start date alone hid the January part from the new year's list."""
    st = storage_cls(git)
    st.create_entry({"title": "x", "start_date": START, "end_date": END})
    assert [len(st.list_entries(y)) for y in (2025, 2026, 2027, 2028)] == [0, 1, 1, 0]


def test_entry_without_readable_dates_stays_visible(git):  # noqa: F811
    """A typo in a hand-edited file must not make the entry vanish; a missing end
    date counts as a single day."""
    from core.dates import in_year

    assert in_year({"start_date": "soon"}, 2026)
    assert in_year({"start_date": "2026-12-28", "end_date": ""}, 2026)
    assert not in_year({"start_date": "2026-12-28", "end_date": ""}, 2027)


def test_account_charges_each_year_with_its_own_days(vacation):
    """The whole vacation used to be charged to the year it starts in."""
    old, new = (vacation.get_account(y, 30, "BY") for y in (2026, 2027))
    assert (old["used_days"], new["used_days"]) == (4, 4)
    assert old["entries"][0]["work_days"] == 8


@pytest.mark.parametrize(
    ("start", "end"), [("2026-08-10", "2026-8-21"), ("", "2026-03-10"), ("10.08.2026", "21.08.2026")]
)
def test_unreadable_date_is_not_charged_to_the_account(git, caplog, start, end):  # noqa: F811
    """Clipping to the year compared text, so a typo charged up to 231 invented days."""
    vs = VacationStorage(git)
    # Written by hand: the app itself refuses such dates.
    vs._ensure_dirs()
    entry = {"id": "x", "start_date": start, "end_date": end, "status": "approved"}
    vs._write_yaml(vs._entries_dir / "x.yaml", entry)
    account = vs.get_account(2026, 30, "BY")
    assert account["remaining_days"] == 30
    assert account["entries"][0]["work_days"] is None
    assert "not counted in the account" in caplog.text


def test_january_calendar_shows_the_vacation(vacation):
    """Web calendar and MCP load per year; both lost the vacation in January."""
    _, res = call("calendar_month", {"year": 2027, "month": 1})
    days = {d["date"] for d in res["days"] if d.get("vacation")}
    assert {"2027-01-04", "2027-01-08"} <= days and "2027-01-11" not in days

    from modules.calendar.router import _load_entries

    with (
        patch("modules.calendar.router.get_module_stores", return_value=[vacation._git]),
        patch("modules.tasks.storage.TaskStorage.list_tasks", return_value=[]),
    ):
        vac, _, _ = _load_entries({"modules_enabled": {}}, object(), 2027)
    assert len(vac) == 1


def test_sprint_across_new_year_counts_the_vacation_once(vacation, monkeypatch):
    """Page and widget joined per-year lists; an entry in both years counted twice."""
    from core import settings_store
    from fastapi.testclient import TestClient
    from modules.calendar import router as cal
    from modules.widgets import loaders

    cfg = settings_store.load()
    cfg.update({"sprint_anchor_date": "2026-12-21", "sprint_duration_weeks": 3, "vacation_state": "BY"})
    settings_store.save(cfg)

    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 28)

    monkeypatch.setattr(loaders, "date", FixedDate)
    store = SimpleNamespace(_stores={"r": vacation._git}, get_categories=lambda: [])
    seen = {}

    def spy(request, name, ctx, **kw):
        from fastapi.responses import HTMLResponse

        seen.update(ctx)
        return HTMLResponse("")

    import main

    with (
        patch("modules.calendar.router.get_storage", return_value=store),
        patch("modules.calendar.router.get_module_stores", return_value=[vacation._git]),
        patch.object(cal.templates, "TemplateResponse", spy),
    ):
        TestClient(main.app).get("/calendar/capacity?year=2027")
        page = next(s for s in seen["sprints"] if s["start"] == date(2026, 12, 21))
        widget = loaders._load_sprint(cfg, store)
    assert page["vac_approved_days"] == 8
    assert widget["vac_approved_days"] == 8


def test_old_entry_without_an_end_date_does_not_break_capacity():
    """All years are loaded now, so one hand-edited entry from 2020 without an end
    date reached the calculation and took page, widget and MCP tool down."""
    from modules.calendar.sprint_helper import capacity_for_sprint

    sprint = {"start": date(2026, 7, 6), "end": date(2026, 7, 24), "name": "S", "index": 0}
    entries = [
        {"start_date": "2020-05-04", "status": "approved"},
        {"start_date": "2026-07-14", "status": "approved"},
    ]
    assert capacity_for_sprint(sprint, entries, [], [], "BY")["vac_approved_days"] == 1


def test_list_page_and_csv_name_the_days_of_the_shown_year(vacation):
    """The card says why 8 days cost the account only 4, and changing the status
    keeps the year on screen instead of jumping to the start year."""
    import main
    from fastapi.testclient import TestClient

    entry_id = vacation.list_entries()[0]["id"]
    with (
        patch("modules.vacations.router.get_storage", return_value=None),
        patch("modules.vacations.router.get_primary_store", return_value=vacation._git),
        patch("modules.vacations.router.get_module_stores", return_value=[vacation._git]),
    ):
        client = TestClient(main.app)
        page = client.get("/vacations?year=2027").text
        assert "8 days (4 in 2027)" in page
        assert 'name="year" value="2027"' in page
        after = client.post(f"/vacations/{entry_id}/status", data={"status": "documented", "year": "2027"}).text
        assert "8 days (4 in 2027)" in after
        row = client.get("/vacations/export.csv?year=2027").text.splitlines()[1]
    assert row.split(",")[4] == "8" and row.split(",")[-1] == "4"
