"""Wrong or lost data found in the 2026-12-23 review: titles, moves, history, widgets, forms."""

import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import main
import pytest
from core import settings_store
from core.storage import GitStorage
from core.validation import InvalidEntry
from fastapi.testclient import TestClient

from tests.test_storage_sync import _git, _on_remote, foreign, remote, store  # noqa: F401 — fixtures


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "settings"))
    import importlib

    importlib.reload(settings_store)
    monkeypatch.setattr(main, "settings_store", settings_store)
    monkeypatch.setattr("core.yaml_io._unreadable", {})


@pytest.fixture()
def client():
    return TestClient(main.app)


def _multi(**stores):
    repos = [{"id": k, "name": k, "permissions": {"read": True, "write": True}} for k in stores]
    return SimpleNamespace(
        _stores=stores,
        _cfg={"repos": repos},
        get_store=stores.get,
        get_categories=lambda: [],
        degraded_repos=lambda: [],
    )


@pytest.fixture()
def second(remote, tmp_path):  # noqa: F811
    _git("clone", "-q", "--bare", str(remote), str(tmp_path / "second.git"), cwd=tmp_path)
    return GitStorage("r2", str(tmp_path / "second.git"), {})


# ── Knowledge ────────────────────────────────────────────────────────────────


def test_entries_with_umlauts_are_listed(store):  # noqa: F811
    """git writes such paths in quotes with octal escapes; the entry was only reachable
    by its direct link and missing in list, search and history."""
    store.save_entry("Küche", "Küche streichen", "needle")
    assert store.get_categories() == ["Küche"]
    assert [e["slug"] for e in store.get_entries()] == ["küche-streichen"]
    assert store.search("needle")
    assert store.get_history()[0]["changes"][0]["title"] == "Küche streichen"


def test_second_entry_of_the_same_title_keeps_the_first(store):  # noqa: F811
    first, second_ = (store.save_entry("Docs", "Setup", text)["slug"] for text in ("old", "new"))
    assert first != second_
    assert store.get_entry("Docs", first)["content"] == "old" and store.get_entry("Docs", second_)["content"] == "new"


def test_foreign_frontmatter_survives_editing_and_pinning(store):  # noqa: F811
    """Tags and author set by other tools were dropped with the first click on the pin."""
    store.save_entry("Docs", "Setup", "x")
    path = store.local_path / "knowledge/Docs/setup.md"
    path.write_text(path.read_text().replace("title:", "tags: [a, b]\nauthor: me\ntitle:"))
    store._commit_and_push("tags")
    store.toggle_pin("Docs", "setup")
    store.update_entry("Docs", "setup", "Setup 2", "y")
    text = path.read_text()
    assert "author: me" in text and "- a" in text and "pinned: true" in text and "Setup 2" in text
    store.toggle_pin("Docs", "setup")
    assert "pinned" not in path.read_text() and "author: me" in path.read_text()


def test_attachment_named_in_gitignore_is_committed(store, remote):  # noqa: F811
    """It was listed in the app but never reached git."""
    (store.local_path / ".gitignore").write_text("*.log\n")
    store._commit_and_push("ignore")
    store.save_attachment("Docs", "setup", "error.log", b"x")
    assert "error.log" in _git("ls-tree", "-r", "--name-only", "main", cwd=remote)


@pytest.mark.parametrize("path", ["/knowledge/entries", "/knowledge/entries/r1/Docs/setup/edit"])
@pytest.mark.parametrize("content", ["", "a long text"])
def test_form_comes_back_with_what_was_typed(client, path, content):
    """After an empty field or a failed push the form was empty and the text gone."""
    from core.storage import GitStorageError

    settings_store.upsert_repo({"id": "r1", "name": "R", "url": "https://a/b", "permissions": {"write": True}})

    def fail(**kwargs):
        raise GitStorageError("push failed")

    st = _multi(r1=SimpleNamespace())
    st.save_entry = st.update_entry = fail
    with patch("modules.knowledge.router.get_storage", return_value=st):
        data = {"repo_id": "r1", "category": "New Cat", "title": "My title", "content": content}
        r = client.post(path, data=data)
    assert r.status_code == (409 if content else 400)
    assert 'value="My title"' in r.text and f">{content}</textarea>" in r.text
    if path.endswith("entries"):
        assert 'const wanted = "New Cat"' in r.text


def test_quick_capture_fills_the_knowledge_form(client):
    with patch("modules.knowledge.router.get_storage", return_value=_multi(r1=SimpleNamespace())):
        html = client.get("/knowledge/new?title=Idea&category=Ops").text
    assert 'value="Idea"' in html and 'const wanted = "Ops"' in html


def test_entry_cannot_be_created_in_a_read_only_repo(client):
    settings_store.upsert_repo({"id": "r1", "name": "R", "url": "https://a/b", "permissions": {"write": False}})
    with patch("modules.knowledge.router.get_storage", return_value=_multi(r1=SimpleNamespace())):
        data = {"repo_id": "r1", "category": "c", "title": "t", "content": "x"}
        assert client.post("/knowledge/entries", data=data).status_code == 403


def test_settings_backup_works_from_the_form(client, store):  # noqa: F811
    """The default path has a folder, and the check for a single name refused it. With
    the path in .gitignore it reported success and committed nothing."""
    from core.crypto import decrypt_export

    _put(store, ".gitignore", "settings-backup/\n")
    with patch("main.get_storage", return_value=_multi(r1=store)):
        r = client.post("/settings/backup-to-repo", data={"backup_password": "long-enough", "backup_repo_id": "r1"})
        for path in ("a/../../x", ".git/config", "/etc/x"):  # .git: the clone's own configuration
            bad = {"backup_password": "long-enough", "backup_repo_id": "r1", "backup_path": path}
            assert client.post("/settings/backup-to-repo", data=bad).status_code == 400, path
    assert r.status_code == 200, r.text
    raw = store.read_committed("settings-backup/settings.dhbak")
    assert "repos" in json.loads(decrypt_export(raw, "long-enough"))


# ── Copy and move ────────────────────────────────────────────────────────────


def _ops(src, dst, kind, ids, action):
    from modules.operations.router import _do_copy_move

    return _do_copy_move(_multi(r1=src, r2=dst), "r1", "r2", kind, ids, action)


def test_moving_knowledge_takes_the_attachments_along(store, second):  # noqa: F811
    store.save_entry("Docs", "Setup", "x")
    store.save_attachment("Docs", "setup", "plan.pdf", b"pdf")
    assert _ops(store, second, "knowledge", ["Docs/setup"], "move") == (1, [])
    assert second.get_attachment("Docs", "setup", "plan.pdf") == b"pdf"
    assert store.list_attachments("Docs", "setup") == [] and store.get_entries() == []


@pytest.mark.parametrize("action", ["copy", "move"])
def test_other_entry_of_the_same_name_is_not_replaced(store, second, action):  # noqa: F811
    store.save_entry("Docs", "Setup", "mine")
    second.save_entry("Docs", "Setup", "theirs")
    done, errors = _ops(store, second, "knowledge", ["Docs/setup"], action)
    assert done == 0 and "Already exists" in errors[0]
    assert second.get_entry("Docs", "setup")["content"] == "theirs"
    assert store.get_entry("Docs", "setup")["content"] == "mine"


def test_move_takes_files_named_in_the_targets_gitignore(store, second):  # noqa: F811
    """`git add -A` left them out, the source was deleted: gone from both repos."""
    store.save_entry("logs", "Setup", "text")
    store.save_attachment("logs", "setup", "error.log", b"log")
    _put(second, ".gitignore", "*.log\nlogs/\n")
    assert _ops(store, second, "knowledge", ["logs/setup"], "move") == (1, [])
    for path in ("knowledge/logs/setup.md", "knowledge/logs/setup/error.log"):
        assert second.read_committed(path) and store.read_committed(path) is None


@pytest.mark.parametrize("name", ["knowledge/Docs/setup/plan.txt", "knowledge/Docs/setup.md"])
def test_move_copies_what_another_device_just_pushed(store, second, foreign, name):  # noqa: F811
    """The old state was copied, then the pull brought the new one and it was deleted."""
    store.save_entry("Docs", "Setup", "text")
    foreign.push(name, "newer")
    store._last_pull = float("-inf")
    assert _ops(store, second, "knowledge", ["Docs/setup"], "move") == (1, [])
    assert second.read_committed(name) == b"newer"


def test_change_during_the_move_keeps_the_source(store, second, foreign):  # noqa: F811
    store.save_entry("Docs", "Setup", "text")
    commit = second._commit_and_push

    def meanwhile(*args, **kwargs):
        commit(*args, **kwargs)
        foreign.push("knowledge/Docs/setup/plan.txt", "newer")
        store._last_pull = float("-inf")

    with patch.object(second, "_commit_and_push", meanwhile):
        _, errors = _ops(store, second, "knowledge", ["Docs/setup"], "move")
    assert "Changed during the move" in errors[0]
    assert store.read_committed("knowledge/Docs/setup.md") and store.read_committed("knowledge/Docs/setup/plan.txt")


def test_task_finished_in_the_target_is_not_copied_again(store, second):  # noqa: F811
    from modules.tasks.storage import TaskStorage

    task = TaskStorage(store).create_task({"title": "t"})
    _ops(store, second, "tasks", [task["id"]], "copy")
    TaskStorage(second).toggle_done(task["id"])
    assert _ops(store, second, "tasks", [task["id"]], "copy")[0] == 0
    assert len(TaskStorage(second).list_tasks()) == 1


def test_ignored_file_does_not_stay_behind_after_a_refused_save(store):  # noqa: F811
    """`git clean` spares ignored files; the attachment was listed although saving failed."""
    from core.storage import GitStorageError

    store.save_entry("Docs", "Setup", "x")
    _put(store, ".gitignore", "*.log\n")
    with patch.object(store, "_push", side_effect=GitStorageError("no")), pytest.raises(GitStorageError):
        store.save_attachment("Docs", "setup", "error.log", b"log")
    assert store.list_attachments("Docs", "setup") == []


def test_finished_task_can_be_moved(store, second):  # noqa: F811
    """It was offered in the list and then "not found"."""
    from modules.tasks.storage import TaskStorage

    ts = TaskStorage(store)
    task = ts.create_task({"title": "t"})
    ts.toggle_done(task["id"])
    assert _ops(store, second, "tasks", [task["id"]], "move") == (1, [])
    assert TaskStorage(second).get_task(task["id"])["done"] and ts.get_task(task["id"]) is None


# ── History ──────────────────────────────────────────────────────────────────


def test_history_shows_finishing_archiving_and_template_names(store):  # noqa: F811
    """git reports a moved file as a rename, and the filter threw those away."""
    from modules.mail_templates.storage import MailTemplateStorage
    from modules.notes.storage import NoteStorage
    from modules.tasks.storage import TaskStorage

    task = TaskStorage(store).create_task({"title": "Pay rent", "description": "a longer text " * 5})
    TaskStorage(store).toggle_done(task["id"])
    note = NoteStorage(store).create_note({"subject": "Ideas", "body": "b"})
    NoteStorage(store).archive_note(note["id"])
    MailTemplateStorage(store).create_template({"name": "Out of office"})
    shown = {c["subject"]: c["changes"][0]["title"] for c in store.get_history()}
    assert shown["tasks: complete 'Pay rent'"] == "Pay rent"
    assert shown["notes: archive 'Ideas'"] == "Ideas"
    assert "Out of office" in shown.values()


# ── Broken files ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("folder", ["tasks", "notes", "links/default", "vacations/entries"])
def test_one_broken_file_does_not_take_the_list_down(store, caplog, folder):  # noqa: F811
    from modules.links.storage import LinkStorage
    from modules.notes.storage import NoteStorage
    from modules.tasks.storage import TaskStorage
    from modules.vacations.storage import VacationStorage

    target = store.local_path / folder
    target.mkdir(parents=True)
    good = "id: ok\ntitle: Good\nsubject: Good\nstart_date: '2026-01-01'\nend_date: '2026-01-02'\n"
    (target / "ok.yaml").write_text(good)
    (target / "bad.yaml").write_text("title: 'open\n<<<<<<< HEAD\n")
    store._commit_and_push("x")
    listed = {
        "tasks": lambda: TaskStorage(store).list_tasks(),
        "notes": lambda: NoteStorage(store).list_notes(),
        "links/default": lambda: LinkStorage(store, "default").list_links(),
        "vacations/entries": lambda: VacationStorage(store).list_entries(),
    }[folder]()
    assert [e["id"] for e in listed] == ["ok"] and "bad.yaml" in caplog.text


def _put(git, path, text):
    (git.local_path / path).parent.mkdir(parents=True, exist_ok=True)
    (git.local_path / path).write_text(text)
    git._commit_and_push(f"put {path}")


@pytest.mark.parametrize("due", ["2026-02-30", "2026-12-24"])
def test_date_typed_without_quotes_does_not_break_the_list(store, due):  # noqa: F811
    """The first is no date at all, the second became a date object that cannot be
    sorted next to text. Both answered every task page with an error."""
    from modules.tasks.storage import TaskStorage

    TaskStorage(store).create_task({"title": "good", "due_date": "2026-01-01"})
    _put(store, "tasks/hand.yaml", f"id: hand\ntitle: Hand\ndue_date: {due}\n")
    listed = {t["id"]: t for t in TaskStorage(store).list_tasks()}
    assert len(listed) == (1 if due == "2026-02-30" else 2)
    assert listed.get("hand", {"due_date": due})["due_date"] == due


@pytest.mark.parametrize("text", ["", "- a\n", "start_date: 2026-02-30\n", "a: 'open\n"])
def test_calendar_tools_do_not_compute_without_a_broken_vacation(store, text):  # noqa: F811
    """An empty file passed the strict reading: the sprint looked fully staffed."""
    from modules.vacations.storage import VacationStorage

    _put(store, "vacations/entries/bad.yaml", text)
    with pytest.raises(InvalidEntry, match="bad.yaml"):
        VacationStorage(store).list_entries(strict=True)


def test_skipped_file_is_named_until_it_is_repaired(store, client):  # noqa: F811
    """A vacation left out raises the days that remain; only the log said so."""
    from modules.vacations.storage import VacationStorage

    from tests.test_mcp_server import call

    _put(store, "vacations/entries/bad.yaml", "a: 'open\n")
    _put(store, "tasks/bad.yaml", "a: 'open\n")
    VacationStorage(store).list_entries()
    with (
        patch("main.get_storage", return_value=_multi(r1=store)),
        patch("core.mcp_server.get_storage", return_value=_multi(r1=store)),
    ):
        assert "vacations/entries/bad.yaml" in client.get("/api/repos-status-banner").text
        assert call("list_tasks", {})[1] == {"tasks": [], "unreadable_files": ["tasks/bad.yaml"]}
        _put(store, "vacations/entries/bad.yaml", "id: bad\nstart_date: '2026-01-01'\n")
        _put(store, "tasks/bad.yaml", "id: bad\ntitle: t\n")
        assert client.get("/api/repos-status-banner").text == ""
        assert "unreadable_files" not in call("list_tasks", {})[1]


def test_opening_a_broken_entry_says_why(store):  # noqa: F811
    from modules.tasks.storage import TaskStorage

    _put(store, "tasks/bad.yaml", "a: 'open\n")
    with pytest.raises(InvalidEntry, match="tasks/bad.yaml is unreadable"):
        TaskStorage(store).get_task("bad")
    assert TaskStorage(store).bulk_delete_tasks(["bad"]) == 1


def test_broken_knowledge_header_keeps_the_typed_text(client, store):  # noqa: F811
    _put(store, "knowledge/Docs/bad.md", "---\ntitle: Setup: draft\n---\nx\n")
    multi = _multi(r1=store)
    multi.update_entry = lambda repo_id, **kw: store.update_entry(**kw)
    with (
        patch("modules.knowledge.router.get_storage", return_value=multi),
        patch("core.settings_store.get_repo", return_value={"permissions": {"write": True}}),
    ):
        r = client.post("/knowledge/entries/r1/Docs/bad/edit", data={"title": "T", "content": "typed text"})
    assert r.status_code == 409 and "typed text" in r.text and "unreadable" in r.text
    assert store.delete_entry("Docs", "bad")


def test_vacation_without_end_can_be_deleted(store):  # noqa: F811
    from modules.vacations.storage import VacationStorage

    _put(store, "vacations/entries/old.yaml", "id: old\nstart_date: '2020-01-01'\n")
    assert VacationStorage(store).delete_entry("old")


# ── All repos ────────────────────────────────────────────────────────────────


def test_calendar_and_search_see_every_repo_and_no_copy_twice(store, second):  # noqa: F811
    """They read the primary repo only, while the module pages and MCP read all."""
    from core.global_search import run_global_search
    from modules.calendar.router import _load_entries
    from modules.notes.storage import NoteStorage
    from modules.vacations.storage import VacationStorage

    VacationStorage(second).create_entry({"start_date": "2026-07-01", "end_date": "2026-07-02"})
    NoteStorage(second).create_note({"subject": "needle in second", "body": ""})
    NoteStorage(store).create_note({"subject": "needle in first", "body": ""})
    (name,) = [p.name for p in (second.local_path / "notes").glob("*.yaml")]
    (store.local_path / "notes" / name).write_text((second.local_path / "notes" / name).read_text())
    store._commit_and_push("copy")
    NoteStorage(second).create_note({"subject": "needle only in second", "body": ""})

    st = _multi(r1=store, r2=second)
    vac, _, _ = _load_entries({}, st, 2026)
    assert len(vac) == 1
    groups = {g["module"]: g["results"] for g in run_global_search("needle", "", "", {}, st)}
    assert sorted(r["title"] for r in groups["notes"]) == [
        "needle in first",
        "needle in second",
        "needle only in second",
    ]


# ── Tasks, vacations, dates ──────────────────────────────────────────────────


def test_recurring_task_gets_one_follow_up(store):  # noqa: F811
    """Ticked off, undone, ticked off again: two identical next tasks."""
    from modules.tasks.storage import TaskStorage

    ts = TaskStorage(store)
    task = ts.create_task({"title": "Bins", "recurring": "weekly", "due_date": "2026-01-05"})
    for _ in range(3):
        ts.toggle_done(task["id"])
    assert sum(not t.get("done") for t in ts.list_tasks()) == 1


@pytest.mark.parametrize(
    ("module", "data"),
    [
        ("tasks", {"title": "  "}),
        ("tasks", {"title": "t", "due_date": "31.12.2026"}),
        ("tasks", {"title": "t", "priority": "urgent"}),
        ("vacations", {"start_date": "2026-02-30", "end_date": "2026-03-01"}),
        ("vacations", {"start_date": "2026-03-02", "end_date": "2026-03-01"}),
        ("appointments", {"title": " ", "start_date": "2026-03-01", "end_date": "2026-03-01"}),
        ("appointments", {"title": "a", "start_date": "tomorrow", "end_date": "2026-03-01"}),
    ],
)
def test_storage_refuses_what_would_break_a_page(store, client, module, data):  # noqa: F811
    """The form accepted it and the page answered with an error from then on; the MCP
    tools had their own check."""
    from modules.appointments.storage import AppointmentStorage
    from modules.tasks.storage import TaskStorage
    from modules.vacations.storage import VacationStorage

    cls = {"tasks": TaskStorage, "vacations": VacationStorage, "appointments": AppointmentStorage}[module]
    with pytest.raises(InvalidEntry):
        (cls(store).create_task if module == "tasks" else cls(store).create_entry)(data)
    prefix = f"modules.{module}.router."
    with patch(prefix + "get_storage", return_value=_multi(r1=store)):
        r = client.post(f"/{module}", data={"type": "other", **data}, follow_redirects=False)
    assert r.status_code == 400 and "detail" in r.json()


def test_title_cannot_be_emptied_later(store):  # noqa: F811
    from modules.appointments.storage import AppointmentStorage
    from modules.notes.storage import NoteStorage

    day = {"start_date": "2026-07-01", "end_date": "2026-07-02"}
    appt = AppointmentStorage(store).create_entry({"title": "a", **day})
    note = NoteStorage(store).create_note({"subject": "s"})
    store.save_entry("Docs", "Setup", "x")
    for change in (
        lambda: AppointmentStorage(store).update_entry(appt["id"], {"title": " "}),
        lambda: NoteStorage(store).update_note(note["id"], {"subject": " "}),
        lambda: store.update_entry("Docs", "setup", " ", "x"),
    ):
        with pytest.raises(InvalidEntry):
            change()


def test_unknown_vacation_status_is_refused(store):  # noqa: F811
    from modules.vacations.storage import VacationStorage

    vs = VacationStorage(store)
    entry = vs.create_entry({"start_date": "2026-07-01", "end_date": "2026-07-02"})
    with pytest.raises(InvalidEntry):
        vs.update_status(entry["id"], "nonsense")


def test_next_vacation_skips_rejected_and_counts_from_a_saturday():
    """A rejected request was announced, and on the Saturday before it said "today"."""
    from modules.vacations.router import _days_until_next_vacation as nxt

    monday = {"start_date": "2026-07-13", "status": "approved"}
    rejected = {"start_date": "2026-07-08", "status": "rejected"}
    assert nxt([rejected, monday], "BY", date(2026, 7, 11)) == (1, monday)
    assert nxt([monday], "BY", date(2026, 7, 13)) == (0, monday)


def test_status_change_keeps_the_mail_button(client, store):  # noqa: F811
    from modules.vacations.storage import VacationStorage

    cfg = settings_store.load()
    cfg["vacation_mail_to"] = "boss@example.com"
    settings_store.save(cfg)
    entry = VacationStorage(store).create_entry({"start_date": "2026-07-01", "end_date": "2026-07-02"})
    with patch("modules.vacations.router.get_storage", return_value=_multi(r1=store)):
        html = client.post(f"/vacations/{entry['id']}/status", data={"status": "approved"}).text
    assert f"/vacations/{entry['id']}/mail" in html


@pytest.mark.parametrize("query", ["month=13", "month=-1", "year=99999", "year=-5&month=2"])
def test_calendar_with_an_impossible_date_shows_today(client, query):
    with patch("modules.calendar.router.get_storage", return_value=None):
        assert client.get(f"/calendar?{query}").status_code == 200


def test_month_names_follow_the_language_setting():
    """The setting is "en_US", the check looked for "en"."""
    from modules.vacations.holidays_helper import get_calendar_data

    assert "July" in str(get_calendar_data(2026, 7, "BY", [], language="en_US")["month_name"])


# ── ICS ──────────────────────────────────────────────────────────────────────


def test_every_ics_profile_makes_its_own_event():
    """Same UID: the calendar takes the own blocker for an update of the team entry."""
    from modules.appointments.ics_generator import generate_ics as appointment_ics
    from modules.vacations.ics_generator import generate_holiday_ics, generate_ics

    entry = {"id": "e1", "title": "a", "start_date": "2026-07-01", "end_date": "2026-07-01"}

    def uids(make):
        return {re.search(r"UID:(.*)", make({"id": p, "name": p, "all_day": True})).group(1) for p in ("team", "own")}

    assert len(uids(lambda p: generate_ics(entry, p, "BY"))) == 2
    assert len(uids(lambda p: generate_holiday_ics("Neujahr", "2026-01-01", p))) == 2
    assert len(uids(lambda p: appointment_ics(entry, p))) == 2


# ── Widgets and settings ─────────────────────────────────────────────────────


def test_every_settings_key_that_is_read_exists():
    """Four widget loaders asked for keys nobody writes ("locale", "sprint_prefix",
    "sprint_blocked_appt_types", "push_token") and quietly used the fallback."""
    known = set(settings_store.DEFAULTS) | set(settings_store.REPO_DEFAULTS)
    app = Path(main.__file__).parent
    unknown = {
        f"{p.relative_to(app)}: {key}"
        for p in app.rglob("*.py")
        if "tests" not in p.parts
        for key in re.findall(r"""\bcfg\.get\(["'](\w+)["']""", p.read_text(encoding="utf-8"))
        if key not in known
    }
    assert unknown == set()


def test_message_widget_follows_the_next_button():
    """The call did not exist on the cache module, and the error was swallowed."""
    from modules.widgets import loaders

    entries = [{"id": str(i), "text": f"m{i}", "active": True} for i in range(3)]
    texts = []
    for offset in (b"0", b"1"):
        with (
            patch("modules.widgets.loaders.get_module_stores", return_value=[object()]),
            patch("modules.motd.storage.MotdStorage", return_value=SimpleNamespace(list_entries=lambda: entries)),
            patch("core.cache.get_client", return_value=SimpleNamespace(get=lambda k, o=offset: o)),
        ):
            texts.append(loaders._load_motd(SimpleNamespace(_stores={"r": 1})))
    assert texts[0] and texts[0] != texts[1]


def test_new_installation_starts_with_the_default_dashboard():
    from modules.widgets.router import _get_layout

    assert any(w.get("enabled") for w in _get_layout())
    cfg = settings_store.load()
    cfg["dashboard_widgets"] = []  # emptied on purpose
    settings_store.save(cfg)
    assert _get_layout() == []


def test_eol_without_a_date_counts_as_over(store, second, client):  # noqa: F811
    """The API also answers just "true". The status was "unknown", and the widget, which
    read the primary repo only, left the product out."""
    from modules.eol.api_client import get_cycle_status
    from modules.eol.storage import EolStorage
    from modules.widgets import loaders

    assert get_cycle_status(True) == "eol"
    EolStorage(second).create_entry("old", "1", "Old 1")
    st = _multi(r1=store, r2=second)
    with patch("modules.eol.api_client.get_product_cycles", return_value=[{"cycle": "1", "eol": True}]):
        (shown,) = loaders._load_eol_expiring({}, st)
        with patch("modules.eol.router.get_storage", return_value=st):
            page = client.get("/eol").text
    assert shown["expired"] and shown["eol_date"] == ""
    assert "Old 1" in page and "EOL: True" not in page


def test_recently_edited_note_comes_first(store):  # noqa: F811
    """The loader sorted by "modified", a field no note has."""
    from modules.notes.storage import NoteStorage
    from modules.widgets import loaders

    ns = NoteStorage(store)
    old, new = (ns.create_note({"subject": s}) for s in ("old", "new"))
    for note, created, updated in ((old, "2026-01-01", "2026-06-01"), (new, "2026-02-01", "2026-02-01")):
        path = store.local_path / "notes" / f"{note['id']}.yaml"
        path.write_text(
            re.sub(r"(created|updated): .*", "", path.read_text()) + f"created: '{created}'\nupdated: '{updated}'\n"
        )
    store._commit_and_push("dates")
    assert [n["subject"] for n in loaders._load_notes_recent({}, _multi(r1=store))] == ["old", "new"]


# ── MCP ──────────────────────────────────────────────────────────────────────


def test_mcp_shows_copies_once_and_readable_snippets(store, second):  # noqa: F811
    from modules.notes.storage import NoteStorage
    from modules.tasks.storage import TaskStorage

    from tests.test_mcp_server import call

    NoteStorage(store).create_note({"subject": "s", "body": "a < b & needle"})
    task = TaskStorage(store).create_task({"title": "t"})
    for folder in ("notes", "tasks"):
        (second.local_path / folder).mkdir(exist_ok=True)
        for f in (store.local_path / folder).glob("*.yaml"):
            (second.local_path / folder / f.name).write_text(f.read_text())
    second._commit_and_push("copy")
    with patch("core.mcp_server.get_storage", return_value=_multi(r1=store, r2=second)):
        assert len(call("list_notes", {})[1]["notes"]) == 1
        assert [t["id"] for t in call("list_tasks", {})[1]["tasks"]] == [task["id"]]
        found = call("search", {"query": "needle"})[1]["groups"][0]["results"]
    assert [r["snippet"] for r in found] == ["a < b & needle"]


# ── Floccus and RSS ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("sent", "category"), [({}, "c"), ({"folders": ["fdeadbee"]}, "c"), ({"folders": [-1]}, "")])
def test_floccus_update_keeps_fields_it_does_not_send(store, sent, category):  # noqa: F811
    """An unknown folder says nothing about the category; only the root folder empties it."""
    from modules.links import floccus_api
    from modules.links.storage import LinkStorage

    ls = LinkStorage(store, "default")
    link = ls.create_link({"title": "t", "url": "https://a", "description": "d", "category": "c"})
    main.app.dependency_overrides[floccus_api._get_section_storage] = lambda: ls
    try:
        r = TestClient(main.app).put(f"{floccus_api._NC_PREFIX}/bookmark/{link['id']}", json={"title": "new", **sent})
    finally:
        main.app.dependency_overrides.clear()
    assert r.status_code == 200
    assert {k: ls.get_link(link["id"])[k] for k in ("title", "url", "description", "category")} == {
        "title": "new",
        "url": "https://a",
        "description": "d",
        "category": category,
    }


@pytest.mark.parametrize(("error", "ttl"), [("timeout", 60), (None, None)])
def test_failed_feed_is_tried_again_soon(error, ttl):
    """One short network failure showed "no entries" for a quarter of an hour."""
    import asyncio

    from modules.rss import router as rss

    kept = []
    redis = SimpleNamespace(get=lambda k: None, setex=lambda k, t, v: kept.append(t))

    async def fetch(url):
        return {"items": [], "error": error, "fetched_at": 0}

    with patch("modules.rss.router.cache.get_client", return_value=redis), patch.object(rss, "_fetch_feed", fetch):
        asyncio.run(rss._get_feed_cached({"id": "f", "url": "https://a"}))
    assert kept == [ttl or rss.CACHE_TTL]


def test_new_feed_address_takes_effect_at_once(client):
    """The articles of the old address stayed for up to a quarter of an hour."""
    feed = {"id": "f", "name": "n", "url": "https://old", "enabled": True}
    rss_store = SimpleNamespace(list_feeds=lambda: [feed], upsert_feed=lambda f: None)
    with (
        patch("modules.rss.router._find_store", return_value=rss_store),
        patch("modules.rss.router._clear_feed_cache") as clear,
    ):
        client.post("/rss/feeds/f/edit", data={"name": "n", "url": "https://new.example"}, follow_redirects=False)
    clear.assert_called_once_with("f")
