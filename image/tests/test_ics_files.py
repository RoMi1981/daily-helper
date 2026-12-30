"""ICS profiles that cannot work are refused, and the files are read back with an
independent parser instead of comparing lines we wrote ourselves."""

from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main
import pytest
from core import settings_store
from core.validation import InvalidEntry
from fastapi.testclient import TestClient
from icalendar import Calendar
from modules.appointments import ics_generator as appointments
from modules.vacations import ics_generator as vacations

BERLIN = ZoneInfo("Europe/Berlin")
TEXT = "Café Zoë; a, b\\c\nsecond line " + "long " * 40
TIMES = {"all_day": False, "start_time": "08:05", "end_time": "16:35"}
KINDS = {
    "ics_profiles": ("/settings/ics-profiles", settings_store.upsert_ics_profile),
    "appointment_ics_profiles": (
        "/settings/appointment-ics-profiles",
        settings_store.upsert_appointment_ics_profile,
    ),
    "holiday_ics_profiles": ("/settings/holiday-ics-profiles", settings_store.upsert_holiday_ics_profile),
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    importlib.reload(settings_store)
    monkeypatch.setattr(main, "settings_store", settings_store)


def _events(ics: str):
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    return Calendar.from_ical(ics).walk("VEVENT")


def _make(kind, profile, start="2026-07-02", end="2026-07-06"):
    entry = {"id": "e1", "title": TEXT, "note": TEXT, "type": "other", "start_date": start, "end_date": end}
    if kind == "vacations":
        return vacations.generate_ics(entry, {"subject": "{note}", "body": "{note}", **profile}, "BY")
    if kind == "appointments":
        return appointments.generate_ics(entry, {"subject": "{title}", "body": "{note}", **profile})
    return vacations.generate_holiday_ics(TEXT, start, {"subject": "{name}", "body": "{name}", **profile})


@pytest.mark.parametrize("kind", ["vacations", "appointments", "holiday"])
def test_text_with_special_characters_arrives_unchanged(kind):
    for event in _events(_make(kind, {"all_day": True})):
        assert str(event["DESCRIPTION"]) == TEXT


@pytest.mark.parametrize("kind", ["vacations", "appointments", "holiday"])
@pytest.mark.parametrize(("day", "offset"), [("2026-07-02", 2), ("2026-12-03", 1)])
def test_times_are_those_of_berlin_in_summer_and_winter(kind, day, offset):
    event = _events(_make(kind, TIMES, day, day))[0]
    start, end = event["DTSTART"].dt, event["DTEND"].dt
    wanted = datetime.combine(date.fromisoformat(day), datetime.min.time(), BERLIN)
    assert start == wanted.replace(hour=8, minute=5) and end == wanted.replace(hour=16, minute=35)
    assert start.utcoffset() == timedelta(hours=offset)


def test_all_day_event_ends_after_the_last_day():
    """DTEND is exclusive; the last day of the vacation was missing otherwise."""
    events = _events(_make("vacations", {"all_day": True}, "2026-07-06", "2026-07-08"))
    days = {e["DTSTART"].dt + timedelta(n) for e in events for n in range((e["DTEND"].dt - e["DTSTART"].dt).days)}
    assert days == {date(2026, 7, d) for d in (6, 7, 8)}


@pytest.mark.parametrize("key", KINDS)
@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ({"start_time": "16:00", "end_time": "08:00"}, "End time must be after start time"),
        ({"start_time": "08:00", "end_time": "08:00"}, "End time must be after start time"),
        ({"start_time": "18:00"}, "End time must be after start time"),  # the default end is 17:00
        ({"start_time": "late", "end_time": "17:00"}, "HH:MM"),
        ({"subject": "{unknown}"}, "Unknown placeholder {unknown}"),
        ({"body": "50 % {"}, "Only plain placeholders"),
        ({"subject": "{}"}, "Only plain placeholders"),
        ({"body": "{name:%d.%m.%Y}{note:%d.%m.%Y}"}, "placeholder"),
    ],
)
def test_profile_that_cannot_work_is_refused(key, field, reason):
    path, _ = KINDS[key]
    r = TestClient(main.app).post(path, data={"name": "P", **field}, follow_redirects=False)
    assert r.status_code == 303 and settings_store.load()[key] == []
    page = TestClient(main.app).get(r.headers["location"]).text
    assert reason in page


@pytest.mark.parametrize("key", KINDS)
def test_usual_profiles_are_accepted(key):
    client, (path, _) = TestClient(main.app), KINDS[key]
    braces = {"name": "B", "subject": "{{literal}}", "start_time": "08:05", "end_time": "16:35"}
    hidden = {"name": "D", "all_day": "on", "start_time": "17:00", "end_time": "08:00"}  # not used all day
    for form in ({"name": "A"}, braces, hidden):
        assert "saved=1" in client.post(path, data=form, follow_redirects=False).headers["location"]
    assert len(settings_store.load()[key]) == 3


@pytest.mark.parametrize("kind", ["vacations", "appointments", "holiday"])
def test_profile_stored_before_the_check_does_not_make_a_wrong_event(kind):
    """The times fell back to 8 to 17 without a word, or the event ended before it began."""
    for times in ({"start_time": "16:00", "end_time": "08:00"}, {"start_time": "x", "end_time": "y"}):
        with pytest.raises(InvalidEntry):
            _make(kind, {"all_day": False, **times})


@pytest.mark.parametrize("kind", ["vacations", "appointments", "holiday"])
def test_unknown_placeholder_of_an_old_profile_is_named(kind):
    """Vacations and appointments left the place empty without a word."""
    with pytest.raises(InvalidEntry, match="{unknown}"):
        _make(kind, {"all_day": True, "subject": "X {unknown}"})


def test_download_answers_with_the_reason():
    old = {"id": "p1", "name": "P", "all_day": True, "subject": "{unknown}"}
    with patch.object(settings_store, "get_holiday_ics_profile", return_value=old):
        r = TestClient(main.app).get("/calendar/holiday.ics?date=2026-12-25&name=X&profile=p1")
    assert r.status_code == 400 and "{unknown}" in r.json()["detail"]


def _post(path, form):
    return TestClient(main.app).post(path, data=form, follow_redirects=False).headers["location"]


# ── Check and generator agree ────────────────────────────────────────────────

PLACEHOLDERS = {
    "ics_profiles": ("/settings/ics-profiles", "note start_date end_date days"),
    "appointment_ics_profiles": (
        "/settings/appointment-ics-profiles",
        "title type note start_date end_date days",
    ),
    "holiday_ics_profiles": ("/settings/holiday-ics-profiles", "name date"),
}
ENTRY = {"id": "e", "title": "T", "type": "other", "note": "N", "start_date": "2026-07-02", "end_date": "2026-07-03"}


def _file(key, profile):
    if key == "ics_profiles":
        return vacations.generate_ics(ENTRY, profile, "BY")
    if key == "appointment_ics_profiles":
        return appointments.generate_ics(ENTRY, profile)
    return vacations.generate_holiday_ics("N", "2026-07-02", profile)


@pytest.mark.parametrize("key", PLACEHOLDERS)
def test_check_and_generator_know_the_same_placeholders(key):
    """One missing in the check refuses a good profile, one too many fails at the download."""
    path, names = PLACEHOLDERS[key]
    for name in {n for _, known in PLACEHOLDERS.values() for n in known.split()}:
        profile = {"name": name, "all_day": "on", "subject": f"{{{name}}}"}
        accepted = "saved=1" in _post(path, profile)
        assert accepted == (name in names.split()), name
        if accepted:
            assert "BEGIN:VEVENT" in _file(key, {**profile, "all_day": True})
        else:
            with pytest.raises(InvalidEntry):
                _file(key, {**profile, "all_day": True})


@pytest.mark.parametrize("subject", ["{note[0]}", "{note[x]}", "{note.x}"])
def test_access_inside_a_placeholder_is_refused(subject):
    assert "Only+plain+placeholders" in _post("/settings/ics-profiles", {"name": "P", "subject": subject})


@pytest.mark.parametrize("key", PLACEHOLDERS)
def test_end_before_the_default_start_is_refused(key):
    assert "End+time" in _post(PLACEHOLDERS[key][0], {"name": "P", "end_time": "07:00"})


@pytest.mark.parametrize("key", PLACEHOLDERS)
def test_unknown_placeholder_in_the_text_is_named(key):
    with pytest.raises(InvalidEntry, match="{unknown}"):
        _file(key, {"all_day": True, "body": "X {unknown}"})


@pytest.mark.parametrize("key", ["ics_profiles", "appointment_ics_profiles"])
def test_backslash_is_doubled(key, monkeypatch):
    """Compared as raw text: icalendar 6.3.1 reads a single and a doubled one alike."""
    monkeypatch.setitem(ENTRY, "note", "C:\\new")
    assert "DESCRIPTION:C:\\\\new\r\n" in _file(key, {"all_day": True, "body": "{note}"})


@pytest.mark.parametrize("start", ["08:00+01:00", "08:05:30", "8"])
def test_time_is_hours_and_minutes(start):
    """A time zone ended in an error page, seconds in an event without a length."""
    assert "HH%3AMM" in _post("/settings/ics-profiles", {"name": "P", "start_time": start, "end_time": "08:05:50"})
