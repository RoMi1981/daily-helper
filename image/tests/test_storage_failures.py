# ruff: noqa: F811 — the fixtures are imported
"""What happens when a step of the git exchange fails, and what must wait for what.

Found by changing the code on purpose: each of these changes went unnoticed before.
"""

import asyncio
import os
import subprocess
import threading
from unittest.mock import patch

import core.storage as storage_module
import pytest
from core.storage import GitStorage, GitStorageError, MultiRepoStorage, PushRejected

from tests.test_storage_sync import _cfg, _git, _offline, _on_remote, _save, client, foreign, remote, store  # noqa: F401


@pytest.mark.parametrize("verb", ["push", "fetch"])
def test_silent_server_queues_the_save(store, foreign, verb):
    foreign.push("c.txt", "x\n")
    real = subprocess.run

    def run(cmd, *a, **k):
        if cmd[:2] == ["git", verb]:
            assert k.get("timeout") == storage_module.GIT_NET_TIMEOUT
            raise subprocess.TimeoutExpired(cmd, k["timeout"])
        return real(cmd, *a, **k)

    with patch.object(storage_module.subprocess, "run", run):
        _save(store, "b.txt", "mine\n")
    assert store.has_pending_push and (store.local_path / "b.txt").read_text() == "mine\n"


@pytest.mark.parametrize("offline", [False, True])
def test_change_that_cannot_be_kept_stays_in_main(store, foreign, offline):
    store._conflict_path.mkdir()  # the note cannot be written
    if offline:
        with _offline(store):
            _save(store, "a.txt", "mine\n")
    foreign.push("a.txt", "foreign\n")
    if offline:
        assert not store.retry_pending_push() and store.has_pending_push
    else:
        with pytest.raises(GitStorageError, match="note could not be written"):
            _save(store, "a.txt", "mine\n")
    assert _git("show", "main:a.txt", cwd=store.local_path) == "mine\n"


def test_leftovers_do_not_cost_the_last_offline_change(store, remote):
    with _offline(store):
        _save(store, "off.txt", "1\n")
    (store.local_path / "half.yaml").write_text("id")
    again = GitStorage("r1", str(remote), {})
    assert again.retry_pending_push() and _on_remote(remote, "off.txt") == "1\n"


def test_sync_says_that_offline_changes_are_waiting(store):
    with _offline(store):
        _save(store, "b.txt", "x\n")
        with pytest.raises(GitStorageError, match="still waiting"):
            store.sync()
    assert store.has_pending_push


def test_removed_repo_with_a_local_conflict_branch_is_not_deleted(store, tmp_path):
    (store.local_path / "a.txt").write_text("mine\n")
    _git("commit", "-qam", "mine", cwd=store.local_path)
    store._keep_in_branch()
    _git("reset", "-q", "--hard", "origin/main", cwd=store.local_path)
    MultiRepoStorage({"repos": []})
    assert len(list((tmp_path / "data" / "repos-orphaned").iterdir())) == 1


def test_no_cached_answer_outlives_a_commit(store):
    from core import cache

    kept = {}
    reads = [
        lambda: store.list_committed("knowledge/ops"),
        lambda: store.list_committed_recursive("knowledge"),
        store.get_categories,
        store.get_entries,
        lambda: store.search("text"),
    ]
    with (
        patch.object(cache, "get", kept.get),
        patch.object(cache, "set", lambda k, v, ttl=600: kept.__setitem__(k, v)),
        patch.object(cache, "invalidate_repo", lambda rid: None),
    ):
        assert [r() for r in reads] == [[]] * 5
        store.save_entry("ops", "T", "text")
        assert all(r() for r in reads)


def test_head_is_found_after_git_gc(store):
    _git("pack-refs", "--all", cwd=store.local_path)
    assert store.head() == _git("rev-parse", "HEAD", cwd=store.local_path).strip()


def test_maintenance_pushes_the_offline_queue(remote):
    multi = MultiRepoStorage(_cfg(str(remote)))
    st = multi._stores["r1"]
    with _offline(st):
        _save(st, "off.txt", "1\n")
    multi.maintain()
    assert _on_remote(remote, "off.txt") == "1\n"


@pytest.mark.parametrize("call", ["sync", "pull_in_background", "retry_pending_push", "init"])
def test_exchange_waits_for_a_running_save(store, remote, call):
    done = threading.Event()
    if call == "retry_pending_push":
        store._mark_pending_push()
    calls = {"init": lambda: GitStorage("r1", str(remote), {})}
    fn = calls.get(call) or getattr(store, call)
    with patch.object(GitStorage, "_fetch"), patch.object(GitStorage, "_push"), patch.object(GitStorage, "_run"):
        with patch.object(GitStorage, "_materialise_symlinks"), store.write_lock():
            threading.Thread(target=lambda: (fn(), done.set()), daemon=True).start()
            assert not done.wait(0.5)
        assert done.wait(5)


def test_older_reload_does_not_win(remote, tmp_path, monkeypatch):
    from core import settings_store, state

    old, new = _cfg(str(remote)), _cfg(str(remote))
    new["repos"].append({"id": "r2", "name": "New", "url": str(remote), "enabled": True})
    current = [old]
    monkeypatch.setattr(settings_store, "load", lambda: current[0])
    state.reset_storage()
    real, second_done = MultiRepoStorage._cleanup_orphaned_repos, threading.Event()

    def cleanup(self, cfg):
        if cfg is old:
            second_done.wait(1.5)
        real(self, cfg)

    async def second():
        await asyncio.sleep(0.2)
        current[0] = new
        await state.reload_storage()
        second_done.set()

    async def run():
        with patch.object(MultiRepoStorage, "_cleanup_orphaned_repos", cleanup):
            await asyncio.gather(state.reload_storage(), second())

    try:
        asyncio.run(run())
        assert sorted(state.get_storage()._stores) == ["r1", "r2"]
        assert (tmp_path / "data" / "repos" / "r2" / "a.txt").exists()
    finally:
        state.reset_storage()


def test_old_credentials_go_after_the_swap_and_after_the_running_save(remote, monkeypatch):
    from core import settings_store, state

    monkeypatch.setattr(settings_store, "load", lambda: _cfg(str(remote)))
    state.reset_storage()
    try:
        before = state.get_storage()
        st, seen = before._stores["r1"], []

        def cleanup():
            other = []

            def probe():
                free = st.write_lock().acquire(blocking=False)
                other.append(free)
                if free:
                    st.write_lock().release()

            t = threading.Thread(target=probe)
            t.start()
            t.join()
            seen.append((state._storage is before, other[0]))

        st.cleanup = cleanup
        asyncio.run(state.reload_storage())
        assert seen == [(False, False)]  # no longer in use, and we hold the lock
    finally:
        state.reset_storage()


def test_old_instance_does_not_take_the_new_gpg_key_along(store, remote):
    new = GitStorage("r1", str(remote), {})
    ok = subprocess.CompletedProcess([], 0, b"", b"gpg: key ABCD1234: secret key imported\n")
    with patch.object(storage_module.subprocess, "run", return_value=ok):
        store._setup_gpg("k", "")
        new._setup_gpg("k", "")
        store.cleanup()
    assert os.path.isdir(new._gpg_home)


def test_failed_set_url_fails_the_repo(store, remote):
    real = GitStorage._run

    def run(self, *a, **k):
        return real(self, *(("git", "remote", "set-url", "nope", "x") if "set-url" in a else a), **k)

    with patch.object(GitStorage, "_run", run), pytest.raises(GitStorageError):
        GitStorage("r1", str(remote), {})


@pytest.mark.parametrize(("step", "error"), [("_fetch", GitStorageError("denied")), ("_push", PushRejected("x"))])
def test_refused_save_leaves_nothing_behind(store, foreign, step, error):
    foreign.push("c.txt", "x\n")
    with patch.object(store, step, side_effect=error), pytest.raises(GitStorageError):
        _save(store, "b.txt", "mine\n")
    assert not (store.local_path / "b.txt").exists()


def test_banner_names_why_offline_changes_are_stuck(client, store):
    store._mark_pending_push()
    store.push_error = "protected branch <b>"
    assert "protected branch &lt;b&gt;" in client.get("/api/repos-status-banner").text


def test_offline_again_drops_the_old_reason(store):
    store._mark_pending_push()
    store.push_error = "old"
    with _offline(store):
        store.retry_pending_push()
    assert store.push_error == ""


@pytest.mark.parametrize("call", [("get", "a"), ("set", "a", 1), ("invalidate_repo", "r")])
def test_real_redis_timeout_is_asked_once(monkeypatch, call):
    import redis
    from core import cache

    calls = []

    class Paused:
        def __getattr__(self, name):
            def ask(*a, **k):
                calls.append(name)
                raise redis.exceptions.TimeoutError("Timeout reading from socket")

            return ask

    monkeypatch.setattr(cache, "_client", Paused())
    monkeypatch.setattr(cache, "_retry_after", 0.0)
    for _ in range(2):
        getattr(cache, call[0])(*call[1:])
    assert len(calls) == 1


def test_cache_has_a_read_timeout(monkeypatch):
    import redis
    from core import cache

    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_retry_after", 0.0)
    with patch.object(redis.Redis, "from_url") as made:
        cache.get_client()
    assert made.call_args.kwargs["socket_timeout"] <= 5


@pytest.mark.parametrize(
    "stderr",
    [
        "remote: policy check timed out\nfatal: Authentication failed for 'https://x/'",
        " ! [remote rejected] main -> main (policy server timed out)",
    ],
)
def test_refusal_is_not_offline(stderr):
    assert type(storage_module._remote_error(stderr)) is GitStorageError


def test_clone_running_elsewhere_is_left_alone(remote, tmp_path):
    running = tmp_path / "data" / "repos" / ".cloning-r9"
    running.mkdir(parents=True)
    MultiRepoStorage({"repos": []})
    assert running.exists()


def test_failed_branch_push_still_names_the_branch(store, foreign):
    foreign.push("a.txt", "foreign\n")
    real = store._run

    def run(*a, **k):
        if a[:2] == ("git", "push"):
            raise GitStorageError("no")
        return real(*a, **k)

    with patch.object(store, "_run", run), pytest.raises(GitStorageError, match="kept in the git branch"):
        _save(store, "a.txt", "mine\n")


def test_failed_retry_keeps_an_older_note(store, foreign):
    store._conflict_path.write_text("older\n")
    with _offline(store):
        _save(store, "a.txt", "offline\n")
    foreign.push("a.txt", "foreign\n")
    real = store._run

    def run(*a, **k):
        if a[:3] == ("git", "rebase", "--skip"):
            raise GitStorageError("disk full")
        return real(*a, **k)

    with patch.object(store, "_run", run):
        store.retry_pending_push()
    assert store.conflict_branches == ["older"]


def test_storage_dicts_are_replaced(remote):
    multi = MultiRepoStorage(_cfg(str(remote)))
    stores, failed = multi._stores, multi._failed
    multi._init_repo({"id": "bad id", "url": str(remote)})
    multi._init_repo({"id": "r2", "url": str(remote)})
    assert list(stores) == ["r1"] and failed == {}


def test_saves_work_after_the_note_failed_once(store, foreign):
    """The refused commit stayed in main unmarked, and every later save failed because of it."""
    foreign.push("a.txt", "foreign\n")
    store._conflict_path.mkdir()
    with pytest.raises(GitStorageError):
        _save(store, "a.txt", "mine\n")
    store._conflict_path.rmdir()
    errors = []
    for i in range(3):
        try:
            _save(store, f"n{i}.txt", "x\n")
        except GitStorageError as e:
            errors.append(str(e)[:90])
    assert not errors[1:], errors


@pytest.mark.parametrize(
    "lock", ["HEAD.lock", "refs/heads/main.lock", "packed-refs.lock", "refs/remotes/origin/main.lock"]
)
def test_stale_lock_of_a_ref_is_removed(store, remote, foreign, lock):
    """With a lock left over from a crash every save after a foreign push failed."""
    (store.local_path / ".git" / lock).write_text("")
    again = GitStorage("r1", str(remote), {})
    foreign.push("c.txt", "x\n")
    _save(again, "b.txt", "x\n")
    assert _on_remote(remote, "b.txt") == "x\n"


@pytest.mark.parametrize("damage", ["HEAD", "origin-ref"])
def test_damaged_clone_with_offline_work_is_not_deleted(store, tmp_path, damage):
    """git could not answer, and that counted as "nothing to lose"."""
    with _offline(store):
        _save(store, "off.txt", "only here\n")
    g = store.local_path / ".git"
    (g / "HEAD" if damage == "HEAD" else g / "refs" / "remotes" / "origin" / "main").write_text("")
    MultiRepoStorage({"repos": []})
    kept = list((tmp_path / "data").rglob("off.txt"))
    assert kept


@pytest.fixture()
def app_client():
    import main
    from fastapi.testclient import TestClient

    return TestClient(main.app, follow_redirects=False)


URL = {"name": "n", "url": "https://example.com/a/b.git"}
NEW = {"name": "n", "url": "https://example.com/a/c.git"}


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("/settings/git-identity", {"git_user_name": "a", "git_user_email": "a@b"}),
        ("/settings/repos", NEW),
        ("/settings/repos/rx", NEW),
        ("/settings/repos/rx/copy", NEW),
        ("/settings/repos/rx/toggle", {}),
        ("/settings/repos/rx/delete", {}),
    ],
)
def test_changed_repo_settings_are_applied(app_client, path, data):
    from unittest.mock import AsyncMock

    from core import settings_store

    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "rx", **URL})
    try:
        with patch("main.reload_storage", new_callable=AsyncMock) as reload:
            r = app_client.post(path, data=data)
        assert r.status_code < 400, (r.status_code, r.text[:80])
        assert reload.await_count == 1
    finally:
        for repo in settings_store.load()["repos"]:
            settings_store.delete_repo(repo["id"])


def test_sync_without_storage_is_no_success(app_client):
    with (
        patch("main.get_storage", return_value=None),
        patch("main.settings_store.load", return_value=_cfg("https://a/b")),
    ):
        assert "R" in app_client.post("/api/sync").text.split("✗")[1]


@pytest.mark.parametrize("way", ["save", "sync", "background"])
def test_change_that_failed_halfway_does_not_block_the_repo(store, foreign, remote, way):
    """An error between writing and committing left the files changed. git then refused
    every pull until the restart, and the next save took the leftovers along."""
    (store.local_path / "a.txt").write_text("half\n")
    (store.local_path / "new.yaml").write_text("half\n")
    foreign.push("c.txt", "foreign\n")
    store._last_pull = float("-inf")
    if way == "save":
        _save(store, "b.txt", "mine\n")
        assert _on_remote(remote, "b.txt") == "mine\n"
    elif way == "sync":
        store.sync()
    else:
        store.pull_in_background()
    assert store.read_committed("c.txt") == b"foreign\n"
    assert _git("status", "--porcelain", cwd=store.local_path) == ""
    assert _on_remote(remote, "a.txt") == "one\n"


def test_leftovers_do_not_go_out_with_a_save_right_after(store, remote):
    """Within the pull interval nothing is fetched, the tree is checked all the same."""
    store.sync()
    (store.local_path / "a.txt").write_text("half\n")
    _save(store, "b.txt", "mine\n")
    assert _on_remote(remote, "a.txt") == "one\n"
