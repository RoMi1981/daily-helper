# ruff: noqa: F811 — the fixtures are imported
"""Gaps found by changing the code of the data fixes on purpose: each change went unnoticed before."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import main
import pytest
from core import settings_store
from core.storage import GitStorageError
from core.validation import InvalidEntry
from fastapi.testclient import TestClient

from tests.test_data_fixes import _multi, _ops, _put, client, isolated, second  # noqa: F401
from tests.test_mcp_server import call
from tests.test_storage_sync import _git, foreign, remote, store  # noqa: F401

DAY = {"start_date": "2026-07-01", "end_date": "2026-07-02"}


def test_text_changed_during_the_move_stays(store, second, foreign):
    store.save_entry("Docs", "Setup", "text")
    commit = second._commit_and_push

    def meanwhile(*a, **k):
        commit(*a, **k)
        foreign.push("knowledge/Docs/setup.md", "newer")
        store._last_pull = float("-inf")

    with patch.object(second, "_commit_and_push", meanwhile):
        _ops(store, second, "knowledge", ["Docs/setup"], "move")
    assert store.read_committed("knowledge/Docs/setup.md") == b"newer"


@pytest.mark.parametrize("theirs", [b"other!", b"same12"])
def test_other_attachment_in_the_target_is_not_replaced(store, second, theirs):
    for s in (store, second):
        _put(s, "knowledge/Docs/setup.md", "---\ntitle: Setup\n---\nx\n")
    _put(store, "knowledge/Docs/setup/p.txt", "mine!!")
    _put(second, "knowledge/Docs/setup/p.txt", theirs.decode())
    assert _ops(store, second, "knowledge", ["Docs/setup"], "move")[0] == 0
    assert second.get_attachment("Docs", "setup", "p.txt") == theirs


@pytest.mark.parametrize("kind", ["knowledge", "tasks"])
def test_move_after_a_copy_works(store, second, kind):
    from modules.tasks.storage import TaskStorage

    store.save_entry("Docs", "Setup", "x")
    t = TaskStorage(store).create_task({"title": "t"})["id"]
    ids = ["Docs/setup"] if kind == "knowledge" else [t]
    _ops(store, second, kind, ids, "copy")
    assert _ops(store, second, kind, ids, "move") == (1, [])


def test_attachments_in_subfolders_go_along(store, second):
    store.save_entry("Docs", "Setup", "x")
    _put(store, "knowledge/Docs/setup/img/a.png", "p")
    assert _ops(store, second, "knowledge", ["Docs/setup"], "move") == (1, [])
    assert second.read_committed("knowledge/Docs/setup/img/a.png")


def test_one_changed_entry_does_not_stop_the_others(store, second, foreign):
    for t in ("A", "B"):
        store.save_entry("Docs", t, "x")
    commit = second._commit_and_push

    def meanwhile(*a, **k):
        commit(*a, **k)
        foreign.push("knowledge/Docs/a/p.txt", "n")
        store._last_pull = float("-inf")

    with patch.object(second, "_commit_and_push", meanwhile):
        _ops(store, second, "knowledge", ["Docs/a", "Docs/b"], "move")
    assert [e["slug"] for e in store.get_entries()] == ["a"]


def test_half_a_copy_is_cleaned_up_without_the_targets_own_files(store, second):
    import shutil

    for s in (store, second):
        _put(s, "knowledge/Docs/setup.md", "---\ntitle: Setup\n---\nx\n")
    _put(store, "knowledge/Docs/setup/p.txt", "p")
    real = shutil.copy2

    def copy(a, b):
        if str(a).endswith("p.txt"):
            raise OSError("disk full")
        return real(a, b)

    with patch("shutil.copy2", copy):
        _ops(store, second, "knowledge", ["Docs/setup"], "copy")
    assert (second.local_path / "knowledge/Docs/setup.md").exists()


def test_failed_replacement_keeps_the_old_attachment(store):
    store.save_attachment("Docs", "setup", "p.txt", b"old")
    with patch.object(store, "_push", side_effect=GitStorageError("no")), pytest.raises(GitStorageError):
        store.save_attachment("Docs", "setup", "p.txt", b"new")
    assert store.get_attachment("Docs", "setup", "p.txt") == b"old"


def test_entry_in_an_ignored_category_is_committed(store, remote):
    _put(store, ".gitignore", "logs/\n")
    store.save_entry("logs", "Setup", "x")
    assert "logs/setup.md" in _git("ls-tree", "-r", "--name-only", "main", cwd=remote)


def test_new_entry_needs_a_title(store):
    with pytest.raises(InvalidEntry):
        store.save_entry("Docs", " ", "x")


def test_new_entry_does_not_inherit_orphaned_attachments(store):
    store.save_attachment("Docs", "setup", "p.txt", b"x")
    assert store.save_entry("Docs", "Setup", "x")["slug"] == "setup-1"


def test_editing_changes_the_content_and_keeps_the_date(store):
    _put(store, "knowledge/Docs/s.md", "---\ntitle: S\ncreated: '2020-01-01'\n---\nold\n")
    store.update_entry("Docs", "s", "S", "new")
    e = store.get_entry("Docs", "s")
    assert e["content"] == "new" and e["created"] == "2020-01-01"


def test_history_actions_and_ticket_names(store):
    from modules.tasks.storage import TaskStorage
    from modules.ticket_templates.storage import TicketTemplateStorage

    t = TaskStorage(store).create_task({"title": "t", "description": "long " * 40})
    TaskStorage(store).toggle_done(t["id"])
    TicketTemplateStorage(store).create_template({"name": "Printer"})
    h = store.get_history()
    assert {c["action"] for e in h for c in e["changes"]} <= {"A", "M", "D"}
    assert "Printer" in [c["title"] for e in h for c in e["changes"]]


@pytest.mark.parametrize("op", ["get_entry", "toggle_pin"])
@pytest.mark.parametrize("header", [b"---\ntitle: a: b\n---\nx", b"---\ntitle: \xff\n---\nx"])
def test_broken_header_is_explained(store, op, header):
    p = store.local_path / "knowledge/Docs/b.md"
    p.parent.mkdir(parents=True)
    p.write_bytes(header)
    store._commit_and_push("x")
    with pytest.raises(InvalidEntry):
        getattr(store, op)("Docs", "b")


@pytest.mark.parametrize("bad", ["", "20260701"])
def test_dates_are_required_and_normalised(store, bad):
    from modules.vacations.storage import VacationStorage

    vs = VacationStorage(store)
    if bad:
        assert vs.create_entry({**DAY, "start_date": bad})["start_date"] == "2026-07-01"
    else:
        with pytest.raises(InvalidEntry):
            vs.create_entry({"start_date": "", "end_date": ""})


def test_read_all_skips_a_broken_repo_and_keeps_entries_without_id():
    from core.module_repos import read_all

    def read(s):
        if s == "broken":
            raise OSError
        return [{"slug": "a"}, {"slug": "b"}]

    assert len(read_all(["broken", "r"], read)) == 2


def test_search_reads_all_assigned_repos(store, second):
    from core.global_search import run_global_search
    from modules.links.storage import LinkStorage
    from modules.notes.storage import NoteStorage

    NoteStorage(second).create_note({"subject": "needle"})
    second.save_entry("Docs", "needle", "x")
    LinkStorage(second, "default").create_link({"title": "needle", "url": "https://a"})
    st = _multi(r1=store, r2=second)
    st.search = lambda q: []
    assert {"notes", "knowledge", "links"} <= {g["module"] for g in run_global_search("needle", "", "", {}, st)}
    assert "links" not in {g["module"] for g in run_global_search("needle", "2000-01-01", "2000-01-02", {}, st)}


def test_mcp_names_broken_files_of_every_module_and_repo(store, second):
    st = _multi(r1=store, r2=second)
    _put(second, "tasks/bad.yaml", "a: 'open\n")
    with (
        patch("core.mcp_server.get_storage", return_value=st),
        patch("modules.links.router.get_storage", return_value=st),
    ):
        assert call("list_tasks", {})[1]["unreadable_files"] == ["tasks/bad.yaml"]
        for tool, args, folder in (
            ("list_notes", {}, "notes"),
            ("list_links", {}, "links/default"),
            ("list_snippets", {}, "snippets"),
            ("list_runbooks", {}, "runbooks"),
            ("list_templates", {"kind": "mail"}, "mail_templates"),
            ("list_appointments", {}, "appointments/entries"),
        ):
            _put(store, f"{folder}/bad.yaml", "a: 'open\n")
            assert call(tool, args)[1].get("unreadable_files") == [f"{folder}/bad.yaml"], tool


def test_mcp_capacity_refuses_a_broken_appointment(store):
    cfg = settings_store.load()
    cfg["sprint_anchor_date"] = "2026-01-05"
    settings_store.save(cfg)
    _put(store, "appointments/entries/bad.yaml", "a: 'open\n")
    with patch("core.mcp_server.get_storage", return_value=_multi(r1=store)):
        err, text = call("sprint_capacity", {"year": 2026})
    assert err and "Could not read appointments" in text


def test_mcp_filters(store, second):
    from modules.notes.storage import NoteStorage
    from modules.tasks.storage import TaskStorage

    for t in ("one", "two"):
        TaskStorage(store).create_task({"title": t})
        NoteStorage(store).create_note({"subject": t})
        store.save_entry(t, "Title " + t, "same")
    with patch("core.mcp_server.get_storage", return_value=_multi(r1=store)):
        assert len(call("list_tasks", {"query": "one"})[1]["tasks"]) == 1
        assert len(call("list_notes", {"query": "one"})[1]["notes"]) == 1
        assert len(call("list_knowledge", {"category": "one"})[1]["entries"]) == 1
        assert len(call("list_knowledge", {"query": "same", "category": "one"})[1]["entries"]) == 1
        assert len(call("list_knowledge", {"query": "same"})[1]["entries"]) == 2


@pytest.mark.parametrize("name", ["<img src=x>.yaml"])
def test_banner_names_repo_and_files_escaped(client, store, name):
    from modules.tasks.storage import TaskStorage

    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "r1", "name": "Private", "url": "https://a/b"})
    _put(store, f"tasks/{name}", "a: 'open\n")
    for i in range(5):
        _put(store, f"tasks/b{i}.yaml", "a: 'open\n")
    TaskStorage(store).list_tasks()
    with patch("main.get_storage", return_value=_multi(r1=store)):
        html = client.get("/api/repos-status-banner").text
        assert (
            "<img" not in html
            and "&lt;img" in html
            and "Private: tasks/" in html
            and "…" in html
            and "b4.yaml" not in html
            and "6" in html
        )
        for p in list((store.local_path / "tasks").glob("*.yaml")):
            p.unlink()
        store._commit_and_push("gone")
        assert client.get("/api/repos-status-banner").text == ""


def test_banner_survives_an_impossible_date(client, store):
    from modules.tasks.storage import TaskStorage

    _put(store, "tasks/b.yaml", "due_date: 2026-02-30\n")
    TaskStorage(store).list_tasks()
    with patch("main.get_storage", return_value=_multi(r1=store)):
        assert "tasks/b.yaml" in client.get("/api/repos-status-banner").text


def test_form_keeps_repo_category_and_message(client):
    for r in ("r1", "r2"):
        settings_store.upsert_repo({"id": r, "name": r, "url": f"https://a/{r}", "permissions": {"write": True}})
    with patch("modules.knowledge.router.get_storage", return_value=_multi(r1=SimpleNamespace(), r2=SimpleNamespace())):
        base = {"repo_id": "r2", "title": "t", "content": ""}
        html = client.post("/knowledge/entries", data={**base, "category": "old", "new_category": "new"}).text
        r = client.post("/knowledge/entries", data={**base, "content": "x", "category": "__new__"})
        e = client.post("/knowledge/entries/r1/Docs/s/edit", data={"title": "t", "content": ""}).text
    assert (
        re.search(r'value="r2"[^>]*selected', html)
        and 'const wanted = "new"' in html
        and "Content must not be empty" in html
    )
    assert r.status_code == 400 and "Content must not be empty" in e


def test_editing_checks_the_same_as_creating(store):
    from modules.appointments.storage import AppointmentStorage
    from modules.tasks.storage import TaskStorage
    from modules.vacations.storage import VacationStorage

    t = TaskStorage(store).create_task({"title": "t"})["id"]
    v = VacationStorage(store).create_entry(DAY)["id"]
    a = AppointmentStorage(store).create_entry({"title": "a", **DAY})["id"]
    cases = [
        lambda c=c: TaskStorage(store).update_task(t, c)
        for c in ({"title": " "}, {"due_date": "31.12.2026"}, {"priority": "x"}, {"recurring": "x"})
    ]
    cases += [
        lambda s=s, i=i: s(store).update_entry(i, {"end_date": "2026-06-01"})
        for s, i in ((VacationStorage, v), (AppointmentStorage, a))
    ]
    from modules.notes.storage import NoteStorage

    cases += [
        lambda: TaskStorage(store).create_task({"title": "t", "recurring": "x"}),
        lambda: VacationStorage(store).create_entry({**DAY, "status": "x"}),
        lambda: NoteStorage(store).create_note({"subject": " "}),
    ]
    for n, f in enumerate(cases):
        try:
            f()
        except InvalidEntry:
            continue
        pytest.fail(f"case {n} was accepted")


def test_appointment_without_end_lasts_one_day(store):
    from modules.appointments.storage import AppointmentStorage

    assert (
        AppointmentStorage(store).create_entry({"title": "a", "start_date": "2026-07-01", "end_date": ""})["end_date"]
        == "2026-07-01"
    )


@pytest.mark.parametrize("m", ["vacations", "appointments"])
def test_empty_date_in_a_file(store, m):
    from modules.appointments.storage import AppointmentStorage
    from modules.vacations.storage import VacationStorage

    _put(store, f"{m}/entries/a.yaml", "id: a\nstart_date:\n")
    _put(store, f"{m}/entries/b.yaml", "id: b\nstart_date: '2026-01-01'\n")
    s = {"vacations": VacationStorage, "appointments": AppointmentStorage}[m](store)
    assert len(s.list_entries()) == 2
    if m == "vacations":
        assert s.update_status("a", "approved")


@pytest.mark.parametrize("folder", ["notes/archive", "motd", "rss", "snippets"])
def test_one_broken_file_in_the_other_folders(store, folder):
    from modules.motd.storage import MotdStorage
    from modules.notes.storage import NoteStorage
    from modules.rss.storage import RssStorage
    from modules.snippets.storage import SnippetStorage

    _put(store, f"{folder}/bad.yaml", "a: 'open\n")
    assert {
        "notes/archive": lambda: NoteStorage(store).list_archived_notes(),
        "motd": lambda: MotdStorage(store).list_entries(),
        "rss": lambda: RssStorage(store).list_feeds(),
        "snippets": lambda: SnippetStorage(store).list_snippets(),
    }[folder]() == []


def test_deleted_follow_up_is_made_again(store):
    from modules.tasks.storage import TaskStorage

    ts = TaskStorage(store)
    t = ts.create_task({"title": "B", "recurring": "weekly", "due_date": "2026-01-05"})["id"]
    f = ts.toggle_done(t)["followup_id"]
    ts.delete_task(f)
    ts.toggle_done(t)
    ts.toggle_done(t)
    assert sum(not x.get("done") for x in ts.list_tasks()) == 1
    assert ts.bulk_delete_tasks([t]) == 1


def test_floccus_update_checks_the_url(store):
    from modules.links import floccus_api
    from modules.links.storage import LinkStorage

    ls = LinkStorage(store, "default")
    i = ls.create_link({"title": "t", "url": "https://a"})["id"]
    main.app.dependency_overrides[floccus_api._get_section_storage] = lambda: ls
    try:
        r = TestClient(main.app).put(f"{floccus_api._NC_PREFIX}/bookmark/{i}", json={"url": "javascript:alert(1)"})
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code >= 400 and ls.get_link(i)["url"] == "https://a"


def test_eol_true_is_never_shown(client, store):
    from modules.eol.storage import EolStorage

    EolStorage(store).create_entry("old", "1", "Old 1")
    with (
        patch("modules.eol.api_client.get_product_cycles", return_value=[{"cycle": "1", "eol": True}]),
        patch("modules.eol.router.get_storage", return_value=_multi(r1=store)),
    ):
        pages = client.get("/eol").text + client.get("/eol/product/old").text
    assert "EOL: True" not in pages and ">True<" not in pages and "Ended" in pages


def test_calendar_without_a_switched_off_module(store):
    from modules.calendar.router import _load_entries
    from modules.vacations.storage import VacationStorage

    VacationStorage(store).create_entry(DAY)
    assert _load_entries({"modules_enabled": {"vacations": False}}, _multi(r1=store), 2026)[0] == []


def test_repo_widget_shows_the_write_permission():
    from modules.widgets.loaders import _load_repos_widget

    st = SimpleNamespace(
        _stores={
            "a": SimpleNamespace(_settings={"permissions": {"write": True}}),
            "b": SimpleNamespace(_settings={"permissions": None}),
        }
    )
    assert [r["write"] for r in _load_repos_widget(st)] == [True, False]


def test_category_is_a_single_folder(client):
    settings_store.upsert_repo({"id": "r1", "name": "r1", "url": "https://a/r1", "permissions": {"write": True}})
    with patch("modules.knowledge.router.get_storage", return_value=_multi(r1=SimpleNamespace())):
        data = {"repo_id": "r1", "title": "t", "content": "x", "new_category": "a/b"}
        assert client.post("/knowledge/entries", data=data).status_code == 400


def _storages(git):
    from modules.appointments.storage import AppointmentStorage
    from modules.eol.storage import EolStorage
    from modules.links.storage import LinkStorage
    from modules.motd.storage import MotdStorage
    from modules.notes.storage import NoteStorage
    from modules.runbooks.storage import RunbookStorage
    from modules.vacations.storage import VacationStorage

    return {
        "appointments/entries": [AppointmentStorage(git).get_entry],
        "vacations/entries": [VacationStorage(git).get_entry],
        "eol": [EolStorage(git).get_entry],
        "motd": [MotdStorage(git).get_entry],
        "links/default": [LinkStorage(git, "default").get_link],
        "runbooks": [RunbookStorage(git).get_entry],
        "notes": [
            NoteStorage(git).get_note,
            lambda i: NoteStorage(git).update_note(i, {"subject": "s"}),
            NoteStorage(git).archive_note,
        ],
        "notes/archive": [NoteStorage(git).get_archived_note, NoteStorage(git).restore_note],
    }


@pytest.mark.parametrize("folder", _storages(SimpleNamespace(local_path=".")))
def test_broken_entry_of_every_module_says_why(store, folder):
    """ "Not found" sent the user looking for a file that is there."""
    _put(store, f"{folder}/bad.yaml", "a: 'open\n")
    for call_ in _storages(store)[folder]:
        with pytest.raises(InvalidEntry, match=f"{folder}/bad.yaml is unreadable"):
            call_("bad")


@pytest.mark.parametrize("tool", ["list_tasks", "list_notes", "list_snippets", "list_appointments"])
def test_mcp_reports_a_repo_that_cannot_be_read(store, tool):
    with (
        patch("core.mcp_server.get_storage", return_value=_multi(r1=store)),
        patch.object(store, "list_committed", side_effect=OSError("disk")),
    ):
        assert call(tool)[0]


def test_mcp_says_what_is_wrong_with_the_entry(store):
    with patch("core.mcp_server.get_storage", return_value=_multi(r1=store)):
        error, text = call("create_task", {"title": "t", "due_date": "31.12.2026"})
    assert error and "YYYY-MM-DD" in text


def test_floccus_without_folders_keeps_the_category(store):
    """An empty list of tags says nothing about the folder."""
    from modules.links import floccus_api
    from modules.links.storage import LinkStorage

    ls = LinkStorage(store, "default")
    link = ls.create_link({"title": "t", "url": "https://a", "category": "c"})
    main.app.dependency_overrides[floccus_api._get_section_storage] = lambda: ls
    try:
        TestClient(main.app).put(f"{floccus_api._NC_PREFIX}/bookmark/{link['id']}", json={"tags": []})
    finally:
        main.app.dependency_overrides.clear()
    assert ls.get_link(link["id"])["category"] == "c"


def test_earlier_messages_survive_a_failed_commit(store, second):
    store.save_entry("Docs", "Setup", "x")
    with patch.object(second, "_commit_and_push", side_effect=GitStorageError("denied")):
        count, errors = _ops(store, second, "knowledge", ["Docs/setup", "Docs/nope"], "copy")
    assert count == 0 and "Docs/nope" in errors[0] and "denied" in errors[1]


def test_bulk_delete_does_not_leave_the_folder(store):
    from modules.tasks.storage import TaskStorage

    _put(store, "notes/n.yaml", "id: n\n")
    _put(store, "tasks/t.yaml", "id: t\n")
    assert TaskStorage(store).bulk_delete_tasks(["../notes/n"]) == 0
    assert (store.local_path / "notes/n.yaml").exists()


# ── Search, lists and forms ──────────────────────────────────────────────────

NEEDLE = {
    "tasks": ("modules.tasks.storage", "TaskStorage", "create_task", {"title": "needle"}),
    "notes": ("modules.notes.storage", "NoteStorage", "create_note", {"subject": "needle"}),
    "runbooks": ("modules.runbooks.storage", "RunbookStorage", "create_runbook", {"title": "needle"}),
    "snippets": ("modules.snippets.storage", "SnippetStorage", "create_snippet", {"title": "needle"}),
    "vacations": ("modules.vacations.storage", "VacationStorage", "create_entry", {**DAY, "note": "needle"}),
    "appointments": ("modules.appointments.storage", "AppointmentStorage", "create_entry", {**DAY, "title": "needle"}),
}


@pytest.mark.parametrize("module", [*NEEDLE, "eol", "knowledge"])
def test_search_asks_the_repos_of_the_module_itself(store, second, module):
    """With another module's name the search read the wrong repos, unnoticed as long as
    all modules share one."""
    import importlib

    from core.global_search import run_global_search

    if module == "eol":
        from modules.eol.storage import EolStorage

        EolStorage(second).create_entry("needle", "1", "needle")
    elif module == "knowledge":
        second.save_entry("Docs", "needle", "x")
    else:
        path, cls, method, data = NEEDLE[module]
        getattr(getattr(importlib.import_module(path), cls)(second), method)(data)
    others = {m: {"repos": ["r1"], "primary": "r1"} for m in settings_store.DEFAULTS["modules_enabled"]}
    settings_store.set_module_repos({**others, module: {"repos": ["r2"], "primary": "r2"}})
    groups = run_global_search("needle", "", "", {}, _multi(r1=store, r2=second))
    assert [g["module"] for g in groups] == [module]


def test_mcp_knowledge_keeps_to_the_assigned_repos(store, second):
    store.save_entry("Docs", "Mine", "same")
    second.save_entry("Docs", "Other", "same")
    settings_store.set_module_repos({"knowledge": {"repos": ["r1"], "primary": "r1"}})
    with patch("core.mcp_server.get_storage", return_value=_multi(r1=store, r2=second)):
        for args in ({}, {"query": "same"}):
            assert [e["title"] for e in call("list_knowledge", args)[1]["entries"]] == ["Mine"]


def test_mcp_appointments_of_the_asked_year(store):
    from modules.appointments.storage import AppointmentStorage

    for year in ("2024", "2025"):
        day = f"{year}-03-01"
        AppointmentStorage(store).create_entry({"title": year, "start_date": day, "end_date": day})
    with patch("core.mcp_server.get_storage", return_value=_multi(r1=store)):
        assert [a["title"] for a in call("list_appointments", {"year": 2024})[1]["appointments"]] == ["2024"]


def test_mcp_new_knowledge_names_its_title(store):
    st = _multi(r1=store)
    st.save_entry = lambda repo_id, *a: store.save_entry(*a)
    settings_store.upsert_repo({"id": "r1", "name": "r1", "url": "https://a/r1", "permissions": {"write": True}})
    with patch("core.mcp_server.get_storage", return_value=st):
        error, result = call("create_knowledge", {"category": "Docs", "title": " T ", "content": "x"})
    assert not error and (result["title"], result["slug"]) == ("T", "t")


def test_sprint_widgets_use_name_and_blocked_types(store):
    from datetime import date

    from modules.appointments.storage import AppointmentStorage
    from modules.widgets import loaders

    monday = date(2026, 7, 6)
    AppointmentStorage(store).create_entry(
        {"title": "t", "type": "training", "start_date": "2026-07-07", "end_date": "2026-07-07"}
    )
    cfg = {
        "sprint_anchor_date": monday.isoformat(),
        "sprint_duration_weeks": 2,
        "sprint_name_prefix": "Iteration",
        "vacation_state": "BY",
    }
    st = _multi(r1=store)
    with patch.object(loaders, "date", wraps=date) as today:
        today.today.return_value = monday
        today.fromisoformat = date.fromisoformat
        free = loaders._load_sprint(cfg, st)
        blocked = loaders._load_sprint({**cfg, "sprint_blocked_appointment_types": ["training"]}, st)
    assert free["name"].startswith("Iteration")
    assert free["remaining_days"] - blocked["remaining_days"] == 1
    month = loaders._load_calendar_widget(2026, 7, cfg, st)
    assert "Iteration" in str(month)


def test_note_without_change_date_is_sorted_by_its_creation(store):
    from modules.widgets.loaders import _load_notes_recent

    _put(store, "notes/a.yaml", "id: a\nsubject: a\ncreated: '2026-03-01'\n")
    _put(store, "notes/b.yaml", "id: b\nsubject: b\ncreated: '2026-01-01'\nupdated: '2026-02-01'\n")
    _put(store, "notes/c.yaml", "id: c\nsubject: c\ncreated: '2026-01-15'\nupdated:\n")
    assert [n["id"] for n in _load_notes_recent({}, _multi(r1=store))] == ["a", "b", "c"]


@pytest.mark.parametrize("module", ["tasks", "notes", "links/default", "snippets", "runbooks", "mail_templates", "eol"])
def test_fields_left_empty_or_typed_as_number(store, module):
    """`updated:` without a value or `title: 2026` answered the whole list with an error."""
    from modules.eol.storage import EolStorage
    from modules.links.storage import LinkStorage
    from modules.mail_templates.storage import MailTemplateStorage
    from modules.notes.storage import NoteStorage
    from modules.runbooks.storage import RunbookStorage
    from modules.snippets.storage import SnippetStorage
    from modules.tasks.storage import TaskStorage

    fields = ("title", "subject", "name", "description", "updated", "created", "category", "product", "cycle")
    for name, value in (("a", ""), ("b", " 2026"), ("c", " 'text'")):
        _put(store, f"{module}/{name}.yaml", f"id: {name}\n" + "".join(f"{f}:{value}\n" for f in fields))
    listed = {
        "tasks": lambda: TaskStorage(store).search_tasks("2026"),
        "notes": lambda: NoteStorage(store).list_notes("2026"),
        "links/default": lambda: LinkStorage(store, "default").list_links("2026"),
        "snippets": lambda: SnippetStorage(store).list_snippets("2026"),
        "runbooks": lambda: RunbookStorage(store).list_runbooks("2026"),
        "mail_templates": lambda: MailTemplateStorage(store).list_templates()[1:2],
        "eol": lambda: EolStorage(store).list_entries()[1:2],
    }[module]()
    assert [e["id"] for e in listed] == ["b"]


def test_status_change_without_a_year_shows_the_year_of_the_entry(client, store):
    from modules.vacations.storage import VacationStorage

    entry = VacationStorage(store).create_entry({"start_date": "2020-07-01", "end_date": "2020-07-02"})
    with patch("modules.vacations.router.get_storage", return_value=_multi(r1=store)):
        page = client.post(f"/vacations/{entry['id']}/status", data={"status": "approved"}).text
    assert entry["id"] in page


def test_editing_fills_in_what_a_file_lacks(store):
    _put(store, "knowledge/Docs/s.md", "old\n")
    store.update_entry("Docs", "s", "New", "text")
    text = store.read_committed("knowledge/Docs/s.md").decode()
    assert "title: New" in text and "category: Docs" in text and re.search(r"created: .?20\d\d-", text)


def test_dates_may_have_spaces_and_the_note_survives(store):
    from modules.vacations.storage import VacationStorage

    vs = VacationStorage(store)
    entry = vs.create_entry({"start_date": " 2026-07-01 ", "end_date": "2026-07-02", "note": "old"})
    assert entry["start_date"] == "2026-07-01"
    assert vs.update_entry(entry["id"], {"end_date": "2026-07-03"})["note"] == "old"
    assert vs.update_entry(entry["id"], {"note": "new"})["note"] == "new"
    assert vs.get_entry(entry["id"])["end_date"] == "2026-07-03"


def test_new_form_offers_the_primary_repo_and_its_categories(client, store, second):
    store.save_entry("First", "a", "x")
    second.save_entry("Second", "b", "x")
    for repo in ("r1", "r2"):
        settings_store.upsert_repo(
            {"id": repo, "name": repo, "url": f"https://a/{repo}", "permissions": {"write": True}}
        )
    settings_store.set_module_repos({"knowledge": {"repos": ["r1", "r2"], "primary": "r2"}})
    with patch("modules.knowledge.router.get_storage", return_value=_multi(r1=store, r2=second)):
        page = client.get("/knowledge/new").text
    assert re.search(r'value="r2"[^>]*selected', page) and not re.search(r'value="r1"[^>]*selected', page)
    for repo, category in (("r1", "First"), ("r2", "Second")):
        option = re.search(rf'<option[^>]*value="{category}"[^>]*>', page).group()
        assert f'data-repo="{repo}"' in option


def _writers(git):
    """Every way of changing one entry that a file with an empty field goes through."""
    from modules.eol.storage import EolStorage
    from modules.links.storage import LinkStorage
    from modules.mail_templates.storage import MailTemplateStorage
    from modules.motd.storage import MotdStorage
    from modules.notes.storage import NoteStorage
    from modules.runbooks.storage import RunbookStorage
    from modules.snippets.storage import SnippetStorage
    from modules.tasks.storage import TaskStorage
    from modules.ticket_templates.storage import TicketTemplateStorage

    return {
        "tasks": (lambda: TaskStorage(git).toggle_done("a"), lambda: TaskStorage(git).update_task("a", {"title": "T"})),
        "notes": (
            lambda: NoteStorage(git).update_note("a", {"subject": "T"}),
            lambda: NoteStorage(git).archive_note("a"),
        ),
        "links/default": (
            lambda: LinkStorage(git, "default").update_link("a", {"title": "T"}),
            lambda: LinkStorage(git, "default").delete_link("a"),
        ),
        "runbooks": (
            lambda: RunbookStorage(git).update_runbook("a", {"title": "T"}),
            lambda: RunbookStorage(git).delete_runbook("a"),
        ),
        "snippets": (
            lambda: SnippetStorage(git).update_snippet("a", {"title": "T"}),
            lambda: SnippetStorage(git).delete_snippet("a"),
        ),
        "mail_templates": (
            lambda: MailTemplateStorage(git).update_template("a", {"name": "T"}),
            lambda: MailTemplateStorage(git).delete_template("a"),
        ),
        "ticket_templates": (
            lambda: TicketTemplateStorage(git).update_template("a", {"name": "T"}),
            lambda: TicketTemplateStorage(git).delete_template("a"),
        ),
        "motd": (lambda: MotdStorage(git).update_entry("a", {"text": "T"}), lambda: MotdStorage(git).delete_entry("a")),
        "eol": (lambda: EolStorage(git).update_notes("a", "T"), lambda: EolStorage(git).delete_entry("a")),
    }


@pytest.mark.parametrize("folder", _writers(SimpleNamespace(local_path=".")))
def test_entry_with_empty_fields_can_be_corrected(store, folder):
    """Leaving empty fields out ended in a KeyError in the middle of the change: the
    task was already moved and went out with the next commit of somebody else."""
    fields = ("title", "subject", "name", "text", "url", "description", "category", "product", "cycle", "label", "body")
    _put(store, f"{folder}/a.yaml", "id: a\n" + "".join(f"{f}:\n" for f in fields))
    for change in _writers(store)[folder]:
        assert change()
        assert _git("status", "--porcelain", cwd=store.local_path) == ""


def test_eol_page_with_an_empty_cycle(client, store):
    _put(store, "eol/a.yaml", "id: a\nproduct: python\ncycle:\n")
    with (
        patch("modules.eol.router.get_storage", return_value=_multi(r1=store)),
        patch("modules.eol.api_client.get_product_cycles", return_value=[]),
    ):
        assert client.get("/eol").status_code == 200


def test_yes_and_no_written_as_numbers(store):
    from modules.tasks.storage import TaskStorage

    for name, value in (("a", "0"), ("b", "1"), ("c", "")):
        _put(store, f"tasks/{name}.yaml", f"id: {name}\ntitle: t\ndone: {value}\n")
    assert {t["id"]: bool(t["done"]) for t in TaskStorage(store).list_tasks()} == {"a": False, "b": True, "c": False}


@pytest.mark.parametrize(("value", "text"), [("2026", "2026"), ("1.5", "1.5"), ("2026-01-02", "2026-01-02")])
def test_unquoted_values_are_read_as_text(value, text):
    from core.yaml_io import load_entry

    assert load_entry(None, "x.yaml", f"title: {value}\npinned: false\nempty:\n") == {
        "title": text,
        "pinned": False,
        "empty": "",
    }


@pytest.mark.parametrize("module", ["links", "mail_templates", "ticket_templates"])
def test_search_asks_the_repos_of_the_other_modules_too(store, second, module):
    from datetime import date

    from core.global_search import run_global_search

    folder = "links/default" if module == "links" else module
    today = date.today().isoformat()
    _put(second, f"{folder}/n.yaml", f"id: n\ntitle: needle\nname: needle\ncreated: '{today}'\n")
    others = {m: {"repos": ["r1"], "primary": "r1"} for m in settings_store.DEFAULTS["modules_enabled"]}
    settings_store.set_module_repos({**others, module: {"repos": ["r2"], "primary": "r2"}})
    groups = run_global_search("needle", "", "", {}, _multi(r1=store, r2=second))
    assert [g["module"] for g in groups] == [module]


def test_steps_typed_by_hand_do_not_break_the_search(store):
    """The same values one level deeper, in the steps of a runbook or snippet."""
    from modules.runbooks.storage import RunbookStorage
    from modules.snippets.storage import SnippetStorage

    _put(store, "runbooks/a.yaml", "id: a\ntitle: a\nsteps:\n- title: 2026\n  body:\n")
    _put(store, "snippets/a.yaml", "id: a\ntitle: a\nsteps:\n- description: 2026\n  command:\n")
    assert [r["id"] for r in RunbookStorage(store).list_runbooks("2026")] == ["a"]
    assert [s["id"] for s in SnippetStorage(store).list_snippets("2026")] == ["a"]
