"""Exchange with the remote against real local git repos: conflicts, offline queue, foreign changes, locking."""

import asyncio
import os
import subprocess
import threading
import time
from unittest.mock import patch

import core.storage as storage_module
import pytest
from core import state
from core.storage import GitStorage, GitStorageError, MultiRepoStorage, PushRejected, RemoteUnreachable


def _git(*args, cwd):
    env = {**os.environ, "GIT_AUTHOR_NAME": "f", "GIT_AUTHOR_EMAIL": "f@f"}
    env.update({"GIT_COMMITTER_NAME": "f", "GIT_COMMITTER_EMAIL": "f@f"})
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


class Foreign:
    """A second clone that pushes in between, like another device."""

    def __init__(self, path, remote):
        self.path = path
        _git("clone", "-q", str(remote), str(path), cwd=path.parent)

    def push(self, name, text):
        _git("pull", "-q", "--rebase", "origin", "main", cwd=self.path)
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        _git("add", "-A", cwd=self.path)
        _git("commit", "-qm", f"foreign {name}", cwd=self.path)
        _git("push", "-q", "origin", "main", cwd=self.path)


@pytest.fixture()
def remote(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "DATA_DIR", tmp_path / "data")
    # Every asyncio.run() is a new loop, and a lock that was waited for belongs to the old one.
    monkeypatch.setattr(state, "_reload_lock", asyncio.Lock())
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    (seed / "a.txt").write_text("one\n")
    _git("add", "-A", cwd=seed)
    _git("commit", "-qm", "seed", cwd=seed)
    _git("clone", "-q", "--bare", str(seed), str(tmp_path / "remote.git"), cwd=tmp_path)
    return tmp_path / "remote.git"


@pytest.fixture()
def foreign(remote, tmp_path):
    return Foreign(tmp_path / "foreign", remote)


@pytest.fixture()
def store(remote):
    return GitStorage("r1", str(remote), {})


def _save(store, name, text):
    with store.write_lock():
        store._pull()
        (store.local_path / name).write_text(text)
        store._commit_and_push(f"save {name}")


def _on_remote(remote, name, ref="main"):
    return _git("show", f"{ref}:{name}", cwd=remote)


def _offline(store):
    return patch.object(store, "_push", side_effect=RemoteUnreachable("offline"))


# ── Conflicts ────────────────────────────────────────────────────────────────


def test_conflict_is_reported_and_does_not_block_later_saves(store, foreign, remote):
    """The rebase stayed half done: from then on every save failed, also of
    unrelated entries and after a restart."""
    foreign.push("a.txt", "foreign\n")
    with pytest.raises(GitStorageError, match="Not saved"):
        _save(store, "a.txt", "mine\n")
    assert store.read_committed("a.txt") == b"foreign\n"  # the message promises the current version
    _save(store, "b.txt", "unrelated\n")
    assert _on_remote(remote, "b.txt") == "unrelated\n"


def test_foreign_push_without_conflict_is_merged(store, foreign, remote):
    """Two devices editing different entries is the normal case and needs no message."""
    foreign.push("c.txt", "foreign\n")
    _save(store, "a.txt", "mine\n")
    assert _on_remote(remote, "a.txt") == "mine\n" and _on_remote(remote, "c.txt") == "foreign\n"


def test_half_done_rebase_of_an_older_version_is_repaired(store, foreign, remote):
    foreign.push("a.txt", "foreign\n")
    (store.local_path / "a.txt").write_text("mine\n")
    _git("commit", "-qam", "mine", cwd=store.local_path)
    with pytest.raises(subprocess.CalledProcessError):
        _git("pull", "-q", "--rebase", "origin", "main", cwd=store.local_path)
    assert store._rebase_in_progress()

    again = GitStorage("r1", str(remote), {})
    assert not again._rebase_in_progress()
    assert again.has_pending_push  # the stranded commit is not forgotten


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        ("ssh: Could not resolve hostname git.example.com", RemoteUnreachable),
        ("fatal: unable to access 'https://x/': Failed to connect to x port 443", RemoteUnreachable),
        (" ! [rejected]        main -> main (fetch first)", PushRejected),
        # Rebasing or waiting does not help against a protected branch or a hook.
        (" ! [remote rejected] main -> main (pre-receive hook declined)", GitStorageError),
        ("remote: Connection timed out to the policy server\n ! [remote rejected] main -> main (x)", GitStorageError),
    ],
)
def test_kind_of_a_git_error(stderr, kind):
    """Taken for a network error, a refusal was queued forever and shown as saved."""
    assert type(storage_module._remote_error(stderr)) is kind


def test_title_with_timed_out_is_still_a_conflict(store, foreign, remote):
    """git repeats the commit subject in its message. The save was reported as done and
    from then on nothing of the whole repo reached the server."""
    foreign.push("a.txt", "foreign\n")
    with pytest.raises(GitStorageError, match="Not saved"):
        with store.write_lock():
            (store.local_path / "a.txt").write_text("mine\n")
            store._commit_and_push("docs: update 'Connection timed out'")
    assert not store.has_pending_push


def test_refused_change_is_kept_in_a_branch(store, foreign, remote):
    """The form is gone after the error page, so the text must be somewhere."""
    foreign.push("a.txt", "foreign\n")
    with pytest.raises(GitStorageError) as e:
        _save(store, "a.txt", "long text I typed\n")
    (branch,) = store.conflict_branches
    assert branch in str(e.value) and _on_remote(remote, "a.txt", branch) == "long text I typed\n"


def test_identical_foreign_change_does_not_cost_an_older_offline_one(store, foreign, remote):
    """My commit became empty in the rebase and vanished; "undo the last commit" after
    the next refused push then deleted the offline change before it."""
    with _offline(store):
        _save(store, "off.txt", "offline\n")
    foreign.push("a.txt", "same\n")
    real, calls = store._push, []

    def push():
        calls.append(1)
        if len(calls) == 2:
            foreign.push("c.txt", "again\n")
        real()

    with patch.object(store, "_push", push), pytest.raises(GitStorageError, match="Push rejected"):
        _save(store, "a.txt", "same\n")
    assert (store.local_path / "off.txt").exists()
    assert store.retry_pending_push() and _on_remote(remote, "off.txt") == "offline\n"


def test_failed_integration_leaves_no_trail_of_branches(store, foreign):
    with _offline(store):
        _save(store, "a.txt", "offline\n")
    foreign.push("a.txt", "foreign\n")
    real = store._run

    def run(*args, **kwargs):
        if args[:3] == ("git", "rebase", "--skip"):
            raise GitStorageError("disk full")
        return real(*args, **kwargs)

    with patch.object(store, "_run", run):
        assert not store.retry_pending_push() and not store.retry_pending_push()
    assert store.conflict_branches == [] and "conflict" not in _git("branch", cwd=store.local_path)
    assert "disk full" in store.push_error and (store.local_path / "a.txt").read_text() == "offline\n"


# ── Foreign changes ──────────────────────────────────────────────────────────


def test_foreign_change_arrives_with_the_background_pull(store, foreign):
    """Reading fetched but looked at HEAD, so it never showed up before the next save."""
    foreign.push("notes/x.yaml", "id: x\n")
    assert store.list_committed("notes") == []
    store._last_pull = -10_000.0
    store.pull_in_background()
    assert store.list_committed("notes") == ["x.yaml"]


def test_reading_never_talks_to_the_remote(store):
    """A page must not hang on a git server that does not answer."""
    store._last_pull = -10_000.0
    real = subprocess.run

    def no_network(cmd, *args, **kwargs):
        assert cmd[1] not in ("fetch", "pull", "push", "clone"), cmd
        return real(cmd, *args, **kwargs)

    with patch.object(storage_module.subprocess, "run", no_network):
        assert store.read_committed("a.txt") == b"one\n"
        store.list_committed("")
        store.list_committed_recursive("knowledge")
        store.get_categories()


def test_failed_pull_is_not_repeated_at_every_save(store):
    """With a silent server each save sat through the full timeout again."""
    store._last_pull = -10_000.0
    with patch.object(store, "_pull_rebase", side_effect=GitStorageError("timed out")) as pull:
        store._pull()
        store._pull()
    assert pull.call_count == 1


def test_sync_reports_an_unreachable_remote(store, remote):
    """The button said "Synced" whatever happened."""
    remote.rename(remote.with_name("gone.git"))
    with pytest.raises(GitStorageError):
        store.sync()


def test_sync_does_not_hide_a_failed_repo(client):
    import main

    main.get_storage()._failed = {"x": {"repo": {"name": "Broken"}, "error": "e", "network": False, "last_attempt": 0}}
    assert "Sync failed: Broken" in client.post("/api/sync").text


# ── Leftovers of a crash ─────────────────────────────────────────────────────


def test_clone_cut_off_by_a_restart_is_done_again(remote, tmp_path):
    """It looked like a complete, empty repo: every list empty, no error, for good."""
    half = tmp_path / "data" / "repos" / "r1"
    half.mkdir(parents=True)
    _git("init", "-q", cwd=half)
    (half / ".git" / "HEAD").write_text("ref: refs/heads/.invalid\n")
    assert GitStorage("r1", str(remote), {}).read_committed("a.txt") == b"one\n"


def test_stale_locks_and_half_written_files_are_removed(store, remote):
    git_dir = store.local_path / ".git"
    (git_dir / "index.lock").write_text("")
    (git_dir / "config.lock").write_text("")
    (store.local_path / "half.yaml").write_text("id")
    again = GitStorage("r1", str(remote), {})
    _save(again, "b.txt", "x\n")
    assert "half.yaml" not in _git("ls-tree", "--name-only", "main", cwd=remote)


def test_new_repo_url_is_really_used(store, remote, tmp_path):
    """The result was not looked at: with a stale lock all data went to the old repo."""
    _git("clone", "-q", "--bare", str(remote), str(tmp_path / "second.git"), cwd=tmp_path)
    (store.local_path / ".git" / "config.lock").write_text("")
    moved = GitStorage("r1", str(tmp_path / "second.git"), {})
    _save(moved, "b.txt", "x\n")
    assert _on_remote(tmp_path / "second.git", "b.txt") == "x\n"
    with pytest.raises(subprocess.CalledProcessError):
        _on_remote(remote, "b.txt")


def test_empty_repo_takes_its_first_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "DATA_DIR", tmp_path / "data")
    _git("init", "-q", "--bare", "-b", "main", str(tmp_path / "empty.git"), cwd=tmp_path)
    empty = GitStorage("e", str(tmp_path / "empty.git"), {})
    empty.sync()
    _save(empty, "a.txt", "first\n")
    assert _on_remote(tmp_path / "empty.git", "a.txt") == "first\n"


def test_removed_repo_with_offline_changes_is_not_deleted(store, tmp_path):
    with _offline(store):
        _save(store, "off.txt", "only here\n")
    MultiRepoStorage({"repos": []})
    (kept,) = (tmp_path / "data" / "repos-orphaned").iterdir()
    assert (kept / "off.txt").read_text() == "only here\n"


def test_one_broken_repo_does_not_take_the_others_down(remote):
    cfg = _cfg(str(remote))
    cfg["repos"].append({"id": "r2", "name": "Full", "url": str(remote), "enabled": True})
    real = GitStorage._ensure_repo

    def ensure(self):
        if self.repo_id == "r2":
            raise OSError("No space left on device")
        real(self)

    with patch.object(GitStorage, "_ensure_repo", ensure):
        multi = MultiRepoStorage(cfg)
    assert list(multi._stores) == ["r1"] and "No space" in multi.degraded_repos()[0]["error"]


# ── Offline queue ────────────────────────────────────────────────────────────


def test_offline_changes_are_pushed_after_the_remote_moved_on(store, foreign, remote):
    """The retry only pushed, never rebased: refused forever, although nothing conflicts."""
    with _offline(store):
        _save(store, "off1.txt", "1\n")
        _save(store, "off2.txt", "2\n")
    assert store.has_pending_push
    foreign.push("c.txt", "foreign\n")
    assert store.retry_pending_push() and not store.has_pending_push
    assert _on_remote(remote, "off2.txt") == "2\n" and _on_remote(remote, "c.txt") == "foreign\n"


def test_offline_marker_never_reaches_the_repo(store, remote):
    """It lay in the working tree, was committed with the second change, and deleting
    it left the clone dirty, so that every pull failed."""
    with _offline(store):
        _save(store, "off1.txt", "1\n")
        _save(store, "off2.txt", "2\n")
    assert store.retry_pending_push()
    assert "pending" not in _git("ls-tree", "-r", "--name-only", "main", cwd=remote)
    assert _git("status", "--porcelain", cwd=store.local_path) == ""


def test_contradicting_offline_change_is_kept_in_a_branch(store, foreign, remote):
    """Nothing typed offline may be lost, and the rest of the queue goes through."""
    with _offline(store):
        _save(store, "a.txt", "offline\n")
        _save(store, "b.txt", "harmless\n")
    foreign.push("a.txt", "foreign\n")
    assert store.retry_pending_push()
    assert _on_remote(remote, "a.txt") == "foreign\n" and _on_remote(remote, "b.txt") == "harmless\n"
    (branch,) = store.conflict_branches
    assert _on_remote(remote, "a.txt", branch) == "offline\n"
    _save(store, "a.txt", "again\n")
    assert _on_remote(remote, "a.txt") == "again\n"

    assert GitStorage("r1", str(remote), {}).conflict_branches == [branch]  # survives a restart
    store.dismiss_conflict()
    assert store.conflict_branches == [] and branch in _git("branch", cwd=store.local_path)


def test_save_on_top_of_a_contradicting_offline_change(store, foreign, remote):
    """The older offline commit is the obstacle, not the entry being saved."""
    with _offline(store):
        _save(store, "a.txt", "offline\n")
    foreign.push("a.txt", "foreign\n")
    with pytest.raises(GitStorageError, match="Not saved"):
        _save(store, "new.txt", "n\n")
    assert store.conflict_branches and not store.has_pending_push
    _save(store, "new.txt", "n\n")
    assert _on_remote(remote, "new.txt") == "n\n"


@pytest.mark.parametrize("tracked", [True, False])
def test_marker_of_an_older_version_does_not_block_pulls(store, foreign, remote, tracked):
    marker = store.local_path / ".pending_push"
    marker.write_text("")
    if tracked:
        _git("add", "-A", cwd=store.local_path)
        _git("commit", "-qm", "old version", cwd=store.local_path)
        _git("push", "-q", "origin", "main", cwd=store.local_path)
        marker.unlink()
    foreign.push("c.txt", "x\n")
    again = GitStorage("r1", str(remote), {})
    again.sync()
    assert (again.local_path / "c.txt").exists() and not again.has_pending_push


# ── Lost updates ─────────────────────────────────────────────────────────────


def _modules():
    from modules.appointments.storage import AppointmentStorage
    from modules.eol.storage import EolStorage
    from modules.links.storage import LinkStorage
    from modules.mail_templates.storage import MailTemplateStorage
    from modules.motd.storage import MotdStorage
    from modules.notes.storage import NoteStorage
    from modules.runbooks.storage import RunbookStorage
    from modules.snippets.storage import SnippetStorage
    from modules.tasks.storage import TaskStorage
    from modules.ticket_templates.storage import TicketTemplateStorage
    from modules.vacations.storage import VacationStorage

    day = {"start_date": "2026-07-01", "end_date": "2026-07-02"}
    step = {"steps": [{"command": "ls", "description": ""}]}
    # storage, create data, update call; each file also carries a foreign field
    return {
        "tasks": (TaskStorage, "create_task", {"title": "t"}, lambda s, i: s.update_task(i, {"title": "new"})),
        "tasks-done": (TaskStorage, "create_task", {"title": "t"}, lambda s, i: s.toggle_done(i)),
        "notes": (NoteStorage, "create_note", {"subject": "s"}, lambda s, i: s.update_note(i, {"subject": "new"})),
        "vacations": (VacationStorage, "create_entry", day, lambda s, i: s.update_entry(i, {"end_date": "2026-07-03"})),
        "vacation-status": (VacationStorage, "create_entry", day, lambda s, i: s.update_status(i, "approved")),
        "appointments": (AppointmentStorage, "create_entry", {"title": "a", **day}, lambda s, i: s.update_entry(i, {})),
        "links": (LinkStorage, "create_link", {"title": "l", "url": "https://a"}, lambda s, i: s.update_link(i, {})),
        "snippets": (SnippetStorage, "create_snippet", {"title": "s", **step}, lambda s, i: s.update_snippet(i, step)),
        "runbooks": (RunbookStorage, "create_runbook", {"title": "r", **step}, lambda s, i: s.update_runbook(i, step)),
        "mail": (MailTemplateStorage, "create_template", {"name": "m"}, lambda s, i: s.update_template(i, {})),
        "ticket": (TicketTemplateStorage, "create_template", {"name": "t"}, lambda s, i: s.update_template(i, {})),
        "motd": (MotdStorage, "create_entry", {"text": "m"}, lambda s, i: s.update_entry(i, {"active": False})),
        "eol": (EolStorage, "create_entry", ("p", "1", "P 1"), lambda s, i: s.update_notes(i, "n")),
    }


@pytest.mark.parametrize("name", list(_modules()))
def test_update_keeps_what_the_pull_brought_in(store, foreign, name):
    """The entry was read before lock and pull and then written back whole, which
    silently undid the newer version from another device."""
    cls, create, data, update = _modules()[name]
    st = cls(store, "default") if name == "links" else cls(store)
    made = getattr(st, create)(*data) if isinstance(data, tuple) else getattr(st, create)(data)
    entry = made[0] if isinstance(made, tuple) else made
    path = next(p for p in store.local_path.rglob(f"{entry['id']}.yaml"))
    foreign_path = path.relative_to(store.local_path).as_posix()
    foreign.push(foreign_path, path.read_text() + "from_other_device: kept\n")

    store._last_pull = -10_000.0
    update(st, entry["id"])
    left = [p.read_text() for p in store.local_path.rglob(f"{entry['id']}.yaml")]
    assert len(left) == 1 and "from_other_device: kept" in left[0]


def test_lock_survives_saving_the_settings(remote):
    """Every reload built a new lock, so two writers worked on one clone at once."""
    old, new = GitStorage("r1", str(remote), {}), GitStorage("r1", str(remote), {})
    entered = threading.Event()

    def second():
        with new.write_lock():
            entered.set()

    with old.write_lock():
        t = threading.Thread(target=second, daemon=True)
        t.start()
        assert not entered.wait(0.3)
    assert entered.wait(5)


# ── Nothing waits on the event loop ──────────────────────────────────────────


def _cfg(url):
    return {"repos": [{"id": "r1", "name": "R", "url": url, "enabled": True}]}


def test_event_loop_does_not_clone(remote, monkeypatch):
    """get_storage() is called by nearly every route; a clone there stopped the app
    for over two minutes when the server was silent."""
    from core import settings_store, state

    monkeypatch.setattr(settings_store, "load", lambda: _cfg(str(remote)))
    state.reset_storage()
    try:

        async def on_loop():
            return state.get_storage()

        st = asyncio.run(on_loop())
        assert st._stores == {} and st.degraded_repos()[0]["network"]
        st.maintain()  # the background loop fetches it at once
        assert "r1" in st._stores and st.degraded_repos() == []
    finally:
        state.reset_storage()


def test_requests_go_on_while_a_reload_clones(remote, monkeypatch):
    from core import settings_store, state

    monkeypatch.setattr(settings_store, "load", lambda: _cfg(str(remote)))
    state.reset_storage()
    real = GitStorage._ensure_repo

    def slow(self):
        time.sleep(0.5)
        real(self)

    async def run():
        with patch.object(GitStorage, "_ensure_repo", slow):
            task, longest = asyncio.create_task(state.reload_storage()), 0.0
            while not task.done():
                t = time.monotonic()
                await asyncio.sleep(0.01)
                longest = max(longest, time.monotonic() - t)
            await task
        return longest

    try:
        assert asyncio.run(run()) < 0.4
        assert "r1" in state.get_storage()._stores
    finally:
        state.reset_storage()


def test_request_during_the_first_clone_does_not_wait_for_it(remote, monkeypatch):
    """The clone holds the lock of the repo for up to two minutes; the page and the
    container healthcheck would wait with it."""
    from core import settings_store, state

    monkeypatch.setattr(settings_store, "load", lambda: _cfg(str(remote)))
    GitStorage("r1", str(remote), {})
    state.reset_storage()
    held, done = threading.Event(), threading.Event()

    def busy():
        with storage_module._write_lock_for("r1"):
            held.set()
            done.wait(5)

    t = threading.Thread(target=busy, daemon=True)
    t.start()
    held.wait(5)

    async def on_loop():
        start = time.monotonic()
        st = state.get_storage()
        return st, time.monotonic() - start

    try:
        st, took = asyncio.run(on_loop())
        assert took < 1 and st.degraded_repos()[0]["network"]
    finally:
        done.set()
        state.reset_storage()


def test_parallel_reloads_end_with_the_newest_settings(remote, monkeypatch):
    """The slower, older one won and deleted the clone of the repo just added."""
    from core import settings_store, state

    old, new = _cfg(str(remote)), _cfg(str(remote))
    new["repos"].append({"id": "r2", "name": "New", "url": str(remote), "enabled": True})
    current = [old]
    monkeypatch.setattr(settings_store, "load", lambda: current[0])
    state.reset_storage()
    real = GitStorage._ensure_repo

    def slow_first(self):
        if len(current) == 1:
            time.sleep(0.4)
        real(self)

    async def run():
        with patch.object(GitStorage, "_ensure_repo", slow_first):
            first = asyncio.create_task(state.reload_storage())
            await asyncio.sleep(0.1)
            current[:] = [new, None]
            await asyncio.gather(first, state.reload_storage())

    try:
        asyncio.run(run())
        assert sorted(state.get_storage()._stores) == ["r1", "r2"]
    finally:
        state.reset_storage()


def test_failed_reload_keeps_the_storage_in_use(remote, monkeypatch):
    """Saving the settings must not leave the app without any repo."""
    from core import settings_store, state

    monkeypatch.setattr(settings_store, "load", lambda: _cfg(str(remote)))
    state.reset_storage()
    try:
        before = state.get_storage()
        with patch("core.storage.MultiRepoStorage", side_effect=OSError("x")):
            asyncio.run(state.reload_storage())
        assert state.get_storage() is before
    finally:
        state.reset_storage()


def test_background_pull_goes_on_after_a_broken_repo(remote):
    """A missing clone folder ended the round, and all repos after it were never pulled."""
    cfg = _cfg(str(remote))
    cfg["repos"].append({"id": "r2", "name": "B", "url": str(remote), "enabled": True})
    multi = MultiRepoStorage(cfg)
    with (
        patch.object(multi._stores["r1"], "pull_in_background", side_effect=FileNotFoundError("gone")),
        patch.object(multi._stores["r2"], "pull_in_background") as second,
    ):
        multi.maintain()
    assert second.called


def test_maintenance_runs_in_a_worker_thread(monkeypatch):
    import main

    threads = []

    class Storage:
        def maintain(self):
            threads.append(threading.current_thread())
            raise asyncio.CancelledError

    async def no_wait(_):
        return None

    async def run():
        monkeypatch.setattr(main, "get_storage", lambda: Storage())
        monkeypatch.setattr(main.asyncio, "sleep", no_wait)
        with pytest.raises(asyncio.CancelledError):
            await main._maintenance_loop()
        return threading.current_thread()

    assert asyncio.run(run()) is not threads[0]


def test_silent_server_ends_the_clone(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "DATA_DIR", tmp_path)
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "clone"]:
            assert kwargs["timeout"] == storage_module.GIT_CLONE_TIMEOUT
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return real(cmd, *args, **kwargs)

    with patch.object(storage_module.subprocess, "run", run):
        multi = MultiRepoStorage(_cfg("https://git.example.com/o/r.git"))
    assert multi.degraded_repos()[0]["network"]  # retried by itself
    assert not (tmp_path / "repos" / "r1").exists()  # no half clone that looks complete


# ── Buttons and banner ───────────────────────────────────────────────────────


@pytest.fixture()
def client(store):
    import main
    from fastapi.testclient import TestClient

    multi = MultiRepoStorage(_cfg(store.repo_url))
    multi._stores = {"r1": store}
    with patch("main.get_storage", return_value=multi):
        yield TestClient(main.app)


def test_sync_buttons_tell_the_truth(client, remote):
    assert "✓" in client.post("/settings/repos/r1/sync").text and "✓" in client.post("/api/sync").text
    remote.rename(remote.with_name("gone.git"))
    assert "Sync failed" in client.post("/settings/repos/r1/sync").text
    assert "Sync failed: r1" in client.post("/api/sync").text


def test_sync_button_brings_foreign_changes(client, store, foreign):
    """It only announced a pull for the next request, which then did not happen."""
    foreign.push("notes/x.yaml", "id: x\n")
    client.post("/api/sync")
    assert store.list_committed("notes") == ["x.yaml"]


def test_conflict_banner_names_the_branch_until_dismissed(client, store):
    # A second conflict must not hide the first one before anybody has seen it.
    first, second = store._keep_in_branch(), store._keep_in_branch()
    html = client.get("/api/repos-status-banner").text
    assert first != second and f"{first}, {second}" in html and "/api/repos/r1/conflict/dismiss" in html
    r = client.post("/api/repos/r1/conflict/dismiss")
    assert r.status_code == 200 and r.text == ""
    assert client.get("/api/repos-status-banner").text == ""


# ── Cache ────────────────────────────────────────────────────────────────────


def test_cache_that_stops_answering_is_asked_once(monkeypatch):
    """Every lookup of a page waited for a paused Valkey, one after the other."""
    from core import cache

    calls = []

    class Paused:
        def get(self, key):
            calls.append(key)
            raise TimeoutError("Timeout reading from socket")

    monkeypatch.setattr(cache, "_client", Paused())
    monkeypatch.setattr(cache, "_retry_after", 0.0)
    assert cache.get("a") is None and cache.get("b") is None
    assert calls == ["a"]


def test_entry_that_could_not_be_cleared_is_not_written_back(store, remote):
    """After one cache timeout the old entry stayed for ten minutes, and the next edit
    of another field wrote the old text back over the new one."""
    from core import cache
    from modules.notes.storage import NoteStorage

    kept = {}
    notes = NoteStorage(store)
    with (
        patch.object(cache, "get", kept.get),
        patch.object(cache, "set", lambda k, v, ttl=600: kept.__setitem__(k, v)),
        patch.object(cache, "invalidate_repo", lambda rid: None),
    ):
        note = notes.create_note({"subject": "s", "body": "v1"})
        assert notes.get_note(note["id"])["body"] == "v1"
        notes.update_note(note["id"], {"body": "v2, a long text"})
        notes.update_note(note["id"], {"subject": "new"})
        assert notes.get_note(note["id"])["body"] == "v2, a long text"
