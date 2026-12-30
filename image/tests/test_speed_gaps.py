# ruff: noqa: F811 — the fixtures are imported
"""Gaps found by changing the code of the speed work on purpose: each test here
turns red for a change that all other tests let pass."""

import os
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import patch

import core.storage as storage_module
import httpx
import pytest
from core.storage import GitStorage
from modules.eol import api_client

from tests.test_speed import _commit, client_storage, eol, git_calls  # noqa: F401
from tests.test_storage_sync import _git, client, foreign, remote, store  # noqa: F401

# ── Reading ──────────────────────────────────────────────────────────────────


def _object_file(store, path):
    oid = _git("rev-parse", f"HEAD:{path}", cwd=store.local_path).strip()
    file = store.local_path / ".git/objects" / oid[:2] / oid[2:]
    file.chmod(0o644)
    return file


def test_object_cut_off_in_the_middle_does_not_hide_the_folder(store, caplog):
    """The size is still readable, so the listing looks fine and only reading fails."""
    _commit(store, **{"tasks__a.yaml": b"id: a", "tasks__b.yaml": os.urandom(20_000), "tasks__c.yaml": b"id: c"})
    damaged = _object_file(store, "tasks/b.yaml")
    damaged.write_bytes(damaged.read_bytes()[:10_000])
    assert [store.read_committed(f"tasks/{n}.yaml") for n in "abc"] == [b"id: a", None, b"id: c"]
    assert "reading its files one by one" in caplog.text


@pytest.mark.parametrize("verb", ["ls-tree", "cat-file"])
def test_failed_git_call_is_not_an_empty_folder(store, monkeypatch, caplog, verb):
    """An empty answer would show the module without a single entry."""
    _commit(store, **{"tasks__a.yaml": b"id: a"})
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if cmd[1] == verb:
            return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: out of memory")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(storage_module.subprocess, "run", run)
    assert store.read_committed("tasks/a.yaml") == b"id: a"
    assert "out of memory" in caplog.text


@pytest.mark.parametrize("answer", ["{oid} missing\n", "{other} blob 5\nid: x\n"])
def test_unexpected_answer_for_an_object_is_not_used(store, monkeypatch, answer):
    _commit(store, **{"tasks__a.yaml": b"id: a"})
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if cmd[1] == "cat-file":
            out = answer.format(oid=kwargs["input"].decode().strip(), other="0" * 40)
            return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(storage_module.subprocess, "run", run)
    assert store.read_committed("tasks/a.yaml") == b"id: a"
    assert "tasks" not in store._folders  # tried again on the next read


def test_failure_is_forgotten_with_the_next_read(store):
    _commit(store, **{"notes__a.yaml": b"a"})
    with patch.object(GitStorage, "_read_folder", return_value=None):
        store.read_committed("notes/a.yaml")
    _commit(store, **{"notes__a.yaml": b"new"})
    assert store.read_committed("notes/a.yaml") == b"new"
    assert store._folders["notes"][1]["a.yaml"][1] == b"new"


def test_folder_named_like_an_entry_is_not_an_entry(store, caplog):
    _commit(store, **{"notes__a.yaml": b"a", "notes__old.md__x.yaml": b"x"})
    assert store.read_committed("notes/a.yaml") == b"a"
    assert store.read_committed("notes/old.md") is None and "damaged" not in caplog.text


def test_file_name_that_is_not_utf8_does_not_break_the_folder(store, foreign):
    """Such a name comes from another device, the app itself never writes one."""
    foreign.push("notes/a.yaml", "a")
    with open(os.path.join(os.fsencode(foreign.path), b"notes", b"k\xfcche.yaml"), "wb") as f:
        f.write(b"k")
    foreign.push("notes/b.yaml", "b")
    store.sync()
    assert [store.read_committed(f"notes/{n}.yaml") for n in "ab"] == [b"a", b"b"]


def test_only_large_files_stay_out_of_memory(store):
    _commit(store, **{"notes__big.md": b"x" * 300_000, "notes__usual.md": b"y" * 200_000})
    store.read_committed("notes/usual.md")
    kept = {name: content and len(content) for name, (_, content) in store._folders["notes"][1].items()}
    assert kept == {"big.md": None, "usual.md": 200_000}


def test_missing_file_costs_no_process(store, git_calls):
    """A done task is looked for in tasks/ first, in every repo."""
    _commit(store, **{"tasks__a.yaml": b"id: a"})
    store.read_committed("tasks/a.yaml")
    git_calls.clear()
    assert store.read_committed("tasks/missing.yaml") is None and git_calls == []


def test_widgets_loading_at_once_read_a_folder_once(store, monkeypatch):
    _commit(store, **{"tasks__a.yaml": b"id: a"})
    calls, real, start = [], GitStorage._read_folder, threading.Barrier(4)

    def read_folder(self, *args):
        calls.append(args[1])
        threading.Event().wait(0.3)
        return real(self, *args)

    def reader():
        start.wait(5)
        store.read_committed("tasks/a.yaml")

    monkeypatch.setattr(GitStorage, "_read_folder", read_folder)
    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert calls == ["tasks"]


def test_folder_belongs_to_the_commit_it_is_kept_for(store):
    """A pull between the two steps must not mix two commits."""
    _commit(store, **{"notes__a.yaml": b"old"})
    before = store.head()
    _commit(store, **{"notes__a.yaml": b"new"})
    with patch.object(store, "head", return_value=before):
        assert store.read_committed("notes/a.yaml") == b"old"
    assert store.read_committed("notes/a.yaml") == b"new"


def test_history_limit_counts_only_commits_with_something_to_show(store):
    for i in range(3):
        _commit(store, **{f"tasks__t{i}.yaml": f"title: T{i}".encode()})
        _commit(store, **{"internal.txt": str(i).encode()})
    assert [c["changes"][0]["slug"] for c in store.get_history(limit=2)] == ["t2", "t1"]


# ── EOL ──────────────────────────────────────────────────────────────────────


def _answer(status):
    return httpx.Response(status, json={}, request=httpx.Request("GET", "https://endoflife.date/api/x.json"))


def test_unknown_product_is_not_an_outage(eol, client):
    with patch.object(api_client.httpx, "get", return_value=_answer(404)):
        assert client.get("/eol/product/nope").status_code == 404
        assert client.get("/eol/timeline/nope").status_code == 404
    assert not api_client.is_unavailable("nope")


def test_server_error_is_an_outage(eol, client):
    with patch.object(api_client.httpx, "get", return_value=_answer(502)) as get:
        assert client.get("/eol/product/python").status_code == 503
        assert api_client.is_unavailable("python")
        api_client.get_cycles_of({"python"})
    assert get.call_count == 1


def test_outage_ends_after_the_wait(eol, monkeypatch):
    with patch.object(api_client.httpx, "get", side_effect=OSError("down")):
        api_client.get_product_cycles("python")
    now = api_client.time.monotonic()
    monkeypatch.setattr(api_client.time, "monotonic", lambda: now + api_client._RETRY_SECONDS + 1)
    assert not api_client.is_unavailable("python")


def test_entry_without_product_does_not_empty_the_widget(eol, store):
    from modules.widgets import loaders

    _commit(store, **{"eol__a.yaml": b"id: a\ncycle: '1'\n", "eol__b.yaml": b"id: b\nproduct: python\ncycle: '3.9'\n"})
    with patch.object(api_client, "get_product_cycles", return_value=[{"cycle": "3.9", "eol": "2020-01-01"}]):
        assert [e["id"] for e in loaders._load_eol_expiring({}, client_storage(store))] == ["b"]


@pytest.mark.parametrize("down", [True, False])
def test_widget_says_that_the_api_is_away(eol, client, store, monkeypatch, down):
    from core.i18n import t
    from modules.eol.storage import EolStorage
    from modules.widgets import router

    EolStorage(store).create_entry("python", "3.9", "Python 3.9")
    monkeypatch.setattr(router, "_get_layout", lambda: [{"id": "eol_expiring", "enabled": True, "settings": {}}])
    monkeypatch.setattr(router, "get_storage", lambda: client_storage(store))
    answer = SimpleNamespace(raise_for_status=lambda: None, json=lambda: [{"cycle": "3.9", "eol": False}])
    with patch.object(api_client.httpx, "get", side_effect=OSError("down") if down else None, return_value=answer):
        page = client.get("/widgets").text
    away = [t("eol.unavailable", lang, products="python") in page for lang in ("de", "en")]
    empty = [t("widget.empty.eol_expiring", lang) in page for lang in ("de", "en")]
    assert (any(away), any(empty)) == (down, not down)


# ── MCP, calendar files ──────────────────────────────────────────────────────


def test_mcp_task_is_found_in_the_second_repo(store, remote):
    from modules.tasks.storage import TaskStorage

    from tests.test_mcp_server import call

    second = GitStorage("r2", str(remote), {})
    task = TaskStorage(second).create_task({"title": "t"})
    repos = [{"id": "r1", "enabled": True}, {"id": "r2", "enabled": True}]
    both = SimpleNamespace(_stores={"r1": store, "r2": second}, _cfg={"repos": repos})
    with patch("core.mcp_server.get_storage", return_value=both):
        assert call("get_task", {"task_id": task["id"]})[1]["title"] == "t"


def test_mcp_task_is_not_read_on_the_event_loop(store):
    """Reading waits for git; on the loop every open page would wait with it."""
    from modules.tasks.storage import TaskStorage

    from tests.test_mcp_server import call

    task = TaskStorage(store).create_task({"title": "t"})
    threads, real = [], TaskStorage.get_task

    def get_task(self, task_id):
        threads.append(threading.current_thread())
        return real(self, task_id)

    with (
        patch("core.mcp_server.get_storage", return_value=client_storage(store)),
        patch.object(TaskStorage, "get_task", get_task),
    ):
        assert not call("get_task", {"task_id": task["id"]})[0]
    assert threads and threading.main_thread() not in threads


def test_mcp_task_of_a_switched_off_module_stays_hidden(store):
    from modules.tasks.storage import TaskStorage

    from tests.test_mcp_server import call

    task = TaskStorage(store).create_task({"title": "t"})
    with (
        patch("core.mcp_server.get_storage", return_value=client_storage(store)),
        patch("core.settings_store.is_module_enabled", lambda name: name != "tasks"),
    ):
        failed, text = call("get_task", {"task_id": task["id"]})
    assert failed and "disabled" in text


@pytest.mark.parametrize("generator", ["appointments", "vacations"])
def test_ics_clock_changes_in_march_and_october(generator):
    import importlib
    import re

    block = importlib.import_module(f"modules.{generator}.ics_generator")._VTIMEZONE_BERLIN
    rules = dict(re.findall(r"BEGIN:(STANDARD|DAYLIGHT)[\s\S]*?RRULE:(\S+)", block))
    assert rules == {
        "STANDARD": "FREQ=YEARLY;BYDAY=-1SU;BYMONTH=10",
        "DAYLIGHT": "FREQ=YEARLY;BYDAY=-1SU;BYMONTH=3",
    }
