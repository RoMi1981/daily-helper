# ruff: noqa: F811 — the fixtures are imported
"""What makes pages fast, and that the shortcuts still show the current data.

Counted are git processes, requests and parsed commits, not seconds: a time limit
would depend on the machine.
"""

import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import patch

import core.storage as storage_module
import pytest
from core.storage import GitStorage
from modules.eol import api_client

from tests.test_storage_sync import _git, client, foreign, remote, store  # noqa: F401


@pytest.fixture()
def git_calls(monkeypatch):
    calls = []
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        calls.append((cmd[1], kwargs.get("input")))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(storage_module.subprocess, "run", run)
    return calls


def _commit(store, **files):
    for name, data in files.items():
        path = store.local_path / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    store._commit_and_push("x")


# ── Reading ──────────────────────────────────────────────────────────────────


def test_list_does_not_start_a_process_per_file(store, git_calls):
    """500 tasks took 5 seconds, one `git show` each."""
    from modules.tasks.storage import TaskStorage

    folder = store.local_path / "tasks"
    folder.mkdir()
    for i in range(40):
        (folder / f"t{i}.yaml").write_text(f"id: t{i}\ntitle: T{i}\n")
    store._commit_and_push("x")
    git_calls.clear()
    assert len(TaskStorage(store).list_tasks()) == 40
    assert len(git_calls) <= 5  # two listings, and listing plus content of the folders
    git_calls.clear()
    TaskStorage(store).list_tasks()
    assert not [c for c in git_calls if c[0] in ("show", "cat-file")]


def test_after_a_save_only_the_changed_file_is_read_again(store, git_calls):
    _commit(store, **{"notes__a.yaml": b"a", "notes__b.yaml": b"b", "notes__c.yaml": b"c"})
    assert store.read_committed("notes/a.yaml") == b"a"
    (store.local_path / "notes/c.yaml").unlink()
    _commit(store, **{"notes__b.yaml": b"new"})
    git_calls.clear()
    read = [store.read_committed(f"notes/{n}.yaml") for n in "abc"]
    assert read == [b"a", b"new", None]
    (batch,) = [stdin for verb, stdin in git_calls if verb == "cat-file"]
    assert len(batch.split()) == 1


def test_foreign_change_is_seen_after_the_pull(store, foreign):
    _commit(store, **{"notes__a.yaml": b"old"})
    assert store.read_committed("notes/a.yaml") == b"old"
    foreign.push("notes/a.yaml", "foreign")
    store.sync()
    assert store.read_committed("notes/a.yaml") == b"foreign"


def test_content_is_the_same_as_from_git_show(store):
    """The files come in one stream; a wrong offset would mix up entries."""
    files = {
        "notes/empty.yaml": b"",
        "notes/no-newline.yaml": b"a: 1",
        "notes/crlf.yaml": b"a: 1\r\n\r\n",
        "notes/same.yaml": b"a: 1",
        "notes/looks-like-a-header.md": b"0123456789 blob 5\nabc\n\n",
        "notes/k\u00fcche und bad.md": "ü\n".encode(),
        "notes/latin1.yaml": b"\xfc\n",
        "notes/large.yaml": b"x" * (300 * 1024),
        "notes/picture.png": b"\x89PNG\x00\n",
        "notes/archive/deep.yaml": b"deep",
        "top.yaml": b"top",
    }
    _commit(store, **files)
    assert {name: store.read_committed(name) for name in files} == files
    assert store.read_committed("notes/missing.yaml") is None
    assert store.read_committed("nowhere/missing.yaml") is None


@pytest.mark.parametrize("path", ["tasks/../notes/n.yaml", "tasks/./t.yaml", "tasks//t.yaml", "../x.yaml", "/t.yaml"])
def test_path_does_not_lead_into_another_folder(store, path):
    """`git ls-tree` resolves "..", and the MCP tools take ids as they come: completing
    the task "../notes/n" would have moved a note."""
    _commit(store, **{"notes__n.yaml": b"id: n", "tasks__t.yaml": b"id: t"})
    assert store.read_committed(path) is None


def test_one_damaged_object_does_not_hide_the_folder(store, caplog):
    """After a power cut git objects can be empty; the listing then says BAD for the size."""
    _commit(store, **{"tasks__a.yaml": b"id: a", "tasks__b.yaml": b"id: b"})
    oid = _git("rev-parse", "HEAD:tasks/b.yaml", cwd=store.local_path).strip()
    damaged = store.local_path / ".git/objects" / oid[:2] / oid[2:]
    damaged.chmod(0o644)
    damaged.write_bytes(b"")
    assert store.read_committed("tasks/a.yaml") == b"id: a"
    assert store.read_committed("tasks/b.yaml") is None and "tasks/b.yaml is damaged" in caplog.text


def test_file_is_still_found_when_the_bundle_fails(store):
    _commit(store, **{"notes__a.yaml": b"a"})
    with patch.object(GitStorage, "_read_folder", return_value=None):
        assert store.read_committed("notes/a.yaml") == b"a"


def test_pictures_are_not_kept_in_memory(store):
    _commit(store, **{"memes__a.png": b"picture", "memes__a.yaml": b"source: x"})
    store.read_committed("memes/a.yaml")
    assert list(store._folders["memes"][1]) == ["a.yaml"]


def test_history_stops_at_the_limit(store):
    for i in range(12):
        _commit(store, **{f"tasks__t{i}.yaml": f"title: T{i}".encode()})
    with patch.object(GitStorage, "_parse_history_path", autospec=True, return_value={"title": "t"}) as parse:
        assert len(store.get_history(limit=3)) == 3
    assert parse.call_count == 3


# ── EOL ──────────────────────────────────────────────────────────────────────


@pytest.fixture()
def eol(monkeypatch):
    monkeypatch.setattr(api_client, "_failed_until", {})
    monkeypatch.setattr(api_client, "_redis", lambda: None)


def test_failed_product_is_not_asked_on_every_dashboard(eol, monkeypatch):
    """With the API away the dashboard waited 10 seconds per product, every time."""
    with patch.object(api_client.httpx, "get", side_effect=OSError("down")) as get:
        assert api_client.get_cycles_of({"python"}) == {"python": []}
        assert api_client.get_cycles_of({"python"}) == {}
        assert get.call_count == 1 and api_client.is_unavailable("python")
        now = api_client.time.monotonic()
        monkeypatch.setattr(api_client.time, "monotonic", lambda: now + api_client._RETRY_SECONDS + 1)
        api_client.get_cycles_of({"python"})
        assert get.call_count == 2


def test_failed_request_is_not_shown_as_nothing(eol, client, store):
    """ "No items expiring" and "product not found" were wrong, the API had only not
    answered. The pages ask again at once, a reload is meant to help."""
    from modules.eol.storage import EolStorage
    from modules.widgets import loaders

    EolStorage(store).create_entry("python", "3.9", "Python 3.9")
    answer = SimpleNamespace(raise_for_status=lambda: None, json=lambda: [{"cycle": "3.9", "eol": "2020-01-01"}])
    with patch.object(api_client.httpx, "get", side_effect=OSError("down")):
        assert loaders._load_eol_data({}, client_storage(store)) == {"eol_expiring": [], "eol_unavailable": ["python"]}
        for page in ("product", "timeline"):
            assert client.get(f"/eol/{page}/python").status_code == 503
        client.get("/eol/product/untracked")
        assert loaders._load_eol_data({}, client_storage(store))["eol_unavailable"] == ["python"]
    with patch.object(api_client.httpx, "get", return_value=answer):
        assert client.get("/eol/product/python").status_code == 200
        data = loaders._load_eol_data({}, client_storage(store))
    assert [e["cycle"] for e in data["eol_expiring"]] == ["3.9"] and data["eol_unavailable"] == []


def test_answer_counts_even_if_the_cache_refuses_it(eol, monkeypatch):
    full = SimpleNamespace(get=lambda key: None, setex=lambda *a: 1 / 0)
    monkeypatch.setattr(api_client, "_redis", lambda: full)
    answer = SimpleNamespace(raise_for_status=lambda: None, json=lambda: [{"cycle": "1"}])
    with patch.object(api_client.httpx, "get", return_value=answer):
        assert api_client.get_product_cycles("python") == [{"cycle": "1"}]
    assert not api_client.is_unavailable("python")


def test_products_are_asked_at_the_same_time(eol, monkeypatch):
    together = threading.Barrier(3, timeout=5)  # breaks if one waits for the other

    def cycles(product):
        together.wait()
        return [{"cycle": product}]

    monkeypatch.setattr(api_client, "get_product_cycles", cycles)
    assert api_client.get_cycles_of({"a", "b", "c"}) == {p: [{"cycle": p}] for p in "abc"}
    assert api_client.get_cycles_of(set()) == {}


# ── Browser ──────────────────────────────────────────────────────────────────


def test_pages_are_compressed_and_pictures_cached(client, store):
    picture = b"\x89PNG" + b"\x00" * 5000
    _commit(store, **{"memes__abc12345.png": picture, "potd__abc12345.png": picture})
    headers = {"Accept-Encoding": "gzip"}
    page = client.get("/tasks", headers=headers)
    assert page.headers["content-encoding"] == "gzip" and "<html" in page.text
    for module in ("memes", "potd"):
        with patch(f"modules.{module}.router.get_storage", return_value=client_storage(store)):
            r = client.get(f"/{module}/abc12345/raw", headers=headers)
        assert r.content == picture and "content-encoding" not in r.headers
        assert "max-age=86400" in r.headers["cache-control"] and "private" in r.headers["cache-control"]


def client_storage(store):
    return SimpleNamespace(_stores={"r1": store}, _cfg={"repos": [{"id": "r1"}]})


def test_mcp_task_by_id_reads_done_ones_too(store):
    from modules.tasks.storage import TaskStorage

    from tests.test_mcp_server import call

    task = TaskStorage(store).create_task({"title": "t"})
    TaskStorage(store).toggle_done(task["id"])
    with patch("core.mcp_server.get_storage", return_value=client_storage(store)):
        assert call("get_task", {"task_id": task["id"]})[1]["done"] is True
        assert "not found" in str(call("get_task", {"task_id": "nope"}))
