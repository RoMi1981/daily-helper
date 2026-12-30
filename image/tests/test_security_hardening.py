"""Attack paths found in the 2026-12-23 review: each test replays one of them."""

import asyncio
import gzip
import io
import os
import subprocess
import urllib.request
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import main
import pytest
from core import settings_store
from core.net_guard import (
    ResponseTooLarge,
    UnsafeUrlError,
    assert_git_url,
    assert_http_scheme,
    fetch_public_url,
    is_safe_link,
)
from core.state import reset_storage
from core.storage import GitStorage, GitStorageError
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("core.storage.DATA_DIR", tmp_path / "data")
    import importlib

    importlib.reload(settings_store)
    monkeypatch.setattr(main, "settings_store", settings_store)
    reset_storage()
    yield
    reset_storage()


@pytest.fixture()
def client():
    return TestClient(main.app, base_url="http://app.local")


def _git(*args, cwd=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t"}
    env.update({"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


@pytest.fixture()
def repo_with_symlink(tmp_path):
    """A data repo whose attachment is a symlink to a file outside the repo."""
    secret = tmp_path / "secret_key"
    secret.write_text("TOP-SECRET")
    src = tmp_path / "src"
    (src / "knowledge" / "Docs" / "e").mkdir(parents=True)
    (src / "knowledge" / "Docs" / "e.md").write_text("---\ntitle: e\n---\nx")
    os.symlink(secret, src / "knowledge" / "Docs" / "e" / "leak.txt")
    os.symlink(secret, src / "knowledge" / "Docs" / "leak.md")
    _git("init", "-q", "-b", "main", cwd=src)
    _git("add", "-A", cwd=src)
    _git("commit", "-qm", "x", cwd=src)
    _git("clone", "-q", "--bare", str(src), str(tmp_path / "bare.git"))
    return str(tmp_path / "bare.git")


# ── CSRF ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Origin": "http://evil.example"}, 403),
        ({"Referer": "http://evil.example/x"}, 403),
        # A form under "referrer: no-referrer" or in a sandboxed iframe sends this.
        ({"Origin": "null"}, 403),
        ({"Origin": "file://"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Origin": "http://app.local"}, 303),
        ({"Referer": "http://app.local/settings"}, 303),
        ({}, 303),  # curl, scripts
    ],
)
def test_state_change_from_a_foreign_page_is_refused(client, headers, status):
    assert client.post("/settings/mcp/token", headers=headers, follow_redirects=False).status_code == status


EXTENSIONS = ["chrome-extension://fnaicdffflnofjppbagibeoednhnbjhg", "moz-extension://3f1c", "safari-web-extension://a"]


@pytest.mark.parametrize("origin", ["null", *EXTENSIONS])
def test_floccus_reaches_its_own_login(client, origin):
    """That API asks for a password itself. Floccus in Chrome was refused from the first
    write on, since only `null` was thought of; found with the real extension."""
    r = client.post("/index.php/apps/bookmarks/public/rest/v2/lock", headers={"Origin": origin})
    assert r.status_code == 401


@pytest.mark.parametrize("origin", ["https://evil.example", "http://chrome-extension", "https://x-extension"])
def test_website_does_not_reach_the_floccus_api(client, origin):
    """The browser may add a password it has remembered."""
    r = client.post("/index.php/apps/bookmarks/public/rest/v2/lock", headers={"Origin": origin})
    assert r.status_code == 403


@pytest.mark.parametrize("origin", EXTENSIONS)
def test_extension_may_not_use_the_rest_of_the_app(client, origin):
    assert client.post("/settings/mcp/token", headers={"Origin": origin}).status_code == 403


def test_headers_keep_our_own_forms_working(client):
    """no-referrer would turn the Origin of the app's own forms into "null"."""
    h = client.get("/settings").headers
    assert h["Referrer-Policy"] == "same-origin"
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["X-Frame-Options"] == "SAMEORIGIN"  # PotD shows PDFs in its own iframe
    for rule in ("frame-ancestors 'self'", "base-uri 'self'", "object-src 'none'", "form-action 'self'"):
        assert rule in h["Content-Security-Policy"]


# ── Repo URL and id ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "https://git.example.com/o/r.git",
        "http://192.168.1.5:3000/o/r.git",
        "ssh://git@git.example.com:2222/o/r.git",
        "git@github.com:o/r.git",
        "file:///srv/r.git",
        "/srv/r.git",
    ],
)
def test_usual_repo_urls_are_accepted(url):
    assert_git_url(url)


@pytest.mark.parametrize(
    "url",
    ["", "--upload-pack=touch /tmp/x;", "-u", "ext::sh -c id", "ssh://-oProxyCommand=id/x", "https://a b", "x\ny"],
)
def test_repo_url_that_git_reads_as_option_or_command_is_refused(client, url):
    """`--upload-pack=<cmd>` made git run the command on the next clone."""
    with pytest.raises(UnsafeUrlError):
        assert_git_url(url)
    with pytest.raises(GitStorageError):
        GitStorage("r1", url, {})
    if url:
        r = client.post("/settings/repos", data={"name": "x", "url": url}, follow_redirects=False)
        assert "error=" in r.headers["location"] and settings_store.load()["repos"] == []


@pytest.mark.parametrize("url", ["-x@h:p", "ext::id", "ext://id"])
def test_each_rule_for_repo_urls_counts_on_its_own(url):
    """Without a space in it, so that no other rule catches the value by chance."""
    with pytest.raises(UnsafeUrlError):
        assert_git_url(url)


@pytest.mark.parametrize(
    ("repo_id", "url", "message"),
    [("../../x", "https://a/b.git", "repository id"), ("r1", "--upload-pack=id", "Repository URL")],
)
def test_storage_refuses_before_git_runs(repo_id, url, message):
    with pytest.raises(GitStorageError, match=message):
        GitStorage(repo_id, url, {})


def test_url_always_follows_a_double_dash():
    """Second line of defence should the check above ever let something through."""
    url, calls = "https://a/b.git", []

    def run(args, **kwargs):
        calls.append(list(args))
        if "clone" in args:
            os.makedirs(args[-1])
        return subprocess.CompletedProcess(args, int("ls-remote" in args), "", "")

    with patch("core.storage.subprocess.run", run):
        store = GitStorage("r1", url, {})
        store.test_connection()
        store.repo_health()
    hits = [a for a in calls if url in a]
    assert len(hits) == 3 and all(a[a.index(url) - 1] == "--" for a in hits)


@pytest.mark.parametrize("path", ["/settings/repos/r1", "/settings/repos/r1/copy"])
def test_editing_and_copying_a_repo_refuse_a_bad_url(client, path):
    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "r1", "name": "x", "url": "https://a/b.git"})
    r = client.post(path, data={"name": "x", "url": "--upload-pack=id"}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert [x["url"] for x in settings_store.load()["repos"]] == ["https://a/b.git"]


@pytest.mark.parametrize("bad", [{"id": "r1", "url": "--upload-pack=id"}, {"id": "../../x", "url": "https://a/b.git"}])
def test_import_with_a_dangerous_repo_keeps_the_old_settings(client, bad):
    import json

    cfg = settings_store.load()
    cfg["git_user_name"] = "before"
    settings_store.save(cfg)
    upload = {**cfg, "git_user_name": "after", "repos": [{**settings_store.REPO_DEFAULTS, "name": "x", **bad}]}
    r = client.post("/settings/import", files={"file": ("s.json", json.dumps(upload))}, follow_redirects=False)
    assert "repository+%27x%27" in r.headers["location"]  # names the culprit, not "see server log"
    assert settings_store.load()["git_user_name"] == "before"


# ── Symlinks ─────────────────────────────────────────────────────────────────


def _exported(store):
    from modules.operations.router import _build_export_zip

    with zipfile.ZipFile(_build_export_zip(store.local_path)) as zf:
        return b"".join(zf.read(n) for n in zf.namelist())


def test_symlink_in_the_data_repo_does_not_leak_files(repo_with_symlink):
    """Attachment download and ZIP export followed it to the app's key file."""
    store = GitStorage("r1", repo_with_symlink, {})
    assert b"TOP-SECRET" not in (store.get_attachment("Docs", "e", "leak.txt") or b"")
    assert b"TOP-SECRET" not in _exported(store)
    assert _git("status", "--porcelain", cwd=store.local_path) == ""


def test_clone_from_an_older_version_is_cleaned(repo_with_symlink, tmp_path):
    """Existing installations have the symlinks checked out already."""
    old = tmp_path / "data" / "repos" / "r1"
    old.parent.mkdir(parents=True)
    _git("clone", "-q", repo_with_symlink, str(old))
    assert (old / "knowledge/Docs/e/leak.txt").is_symlink()
    store = GitStorage("r1", repo_with_symlink, {})
    assert b"TOP-SECRET" not in (store.get_attachment("Docs", "e", "leak.txt") or b"") + _exported(store)
    assert _git("status", "--porcelain", cwd=old) == ""


def test_symlink_becomes_a_file_even_while_git_is_locked(repo_with_symlink, tmp_path):
    """`git checkout` failed on a stale index.lock after the symlink was gone, and
    the next save committed and pushed the file as deleted."""
    old = tmp_path / "data" / "repos" / "r1"
    old.parent.mkdir(parents=True)
    _git("clone", "-q", repo_with_symlink, str(old))
    (old / ".git" / "index.lock").write_text("")
    GitStorage("r1", repo_with_symlink, {})
    leak = old / "knowledge/Docs/e/leak.txt"
    assert leak.is_file() and not leak.is_symlink()


def test_repo_counts_as_failed_when_symlinks_cannot_be_listed(repo_with_symlink, tmp_path):
    old = tmp_path / "data" / "repos" / "r1"
    old.parent.mkdir(parents=True)
    _git("clone", "-q", repo_with_symlink, str(old))
    (old / ".git" / "index").write_bytes(b"broken")
    with pytest.raises(GitStorageError):
        GitStorage("r1", repo_with_symlink, {})


def test_file_name_that_is_not_utf8_does_not_take_all_repos_down(repo_with_symlink, tmp_path):
    old = tmp_path / "data" / "repos" / "r1"
    old.parent.mkdir(parents=True)
    _git("clone", "-q", repo_with_symlink, str(old))
    (old / os.fsdecode(b"k\xfcche.txt")).write_text("x")
    _git("add", "-A", cwd=old)
    _git("commit", "-qm", "x", cwd=old)
    assert GitStorage("r1", repo_with_symlink, {}).local_path == old


# ── Markup and links ─────────────────────────────────────────────────────────


def test_repo_toggle_does_not_echo_an_unknown_id(client):
    r = client.post('/settings/repos/x"><img src=x onerror=alert(1)>/toggle')
    assert r.status_code == 404 and "<img" not in r.text


def test_banner_escapes_the_repo_name(client):
    evil = "<img src=x onerror=alert(1)>"
    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "p", "name": evil, "url": "https://a/b.git"})
    failed = [{"name": evil, "network": net, "error": evil} for net in (True, False)]
    repo = SimpleNamespace(repo_id="p", has_pending_push=True, push_error="", conflict_branches=[evil])
    store = SimpleNamespace(_stores={"p": repo}, degraded_repos=lambda: failed)
    with patch("main.get_storage", return_value=store):
        html = client.get("/api/repos-status-banner").text
    assert html.count("&lt;img") == 7 and "<img" not in html


def test_banner_names_the_reason_of_a_refused_repo(client):
    """It used to say "no action needed", although such a repo never recovers by itself."""
    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "r1", "name": "Old", "url": "git+ssh://a/b"})
    html = client.get("/api/repos-status-banner").text
    assert "git+ssh" in html and "no action needed" not in html


@pytest.mark.parametrize("html_case", [True, False])
def test_git_error_text_is_escaped(client, html_case):
    """Git quotes file and branch names of the data repo in its messages."""
    with patch("main.settings_store.load", side_effect=GitStorageError("<img src=x>")):
        r = client.get("/settings", headers={"Accept": "text/html" if html_case else "application/json"})
    assert r.status_code == 503 and ("&lt;img" in r.text if html_case else "json" in r.headers["content-type"])


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", " JaVaScript:alert(1)", "java\nscript:alert(1)", "data:text/html,x"]
)
def test_script_urls_never_become_links(client, url):
    """Links and favourites also come from repo files and imports, past the form's check."""
    from core.templates import templates

    assert not is_safe_link(url)
    assert templates.env.from_string("{{ u | safe_url }}").render(u=url) == "#"
    data = {"module": "links", "entry_id": "1", "title": "t", "url": url}
    assert client.post("/api/favorites/toggle", data=data).status_code == 400


@pytest.mark.parametrize("url", ["https://a.b/c?x=y:z", "/notes/1", "notes:x"[:5], "mailto:a@b.c", "", "/a:b"])
def test_normal_links_stay(url):
    assert is_safe_link(url)


def test_image_file_name_cannot_run_as_code():
    """Image ids are file names of the data repo; `x');alert(1);('.png` ran on click."""
    from core.templates import templates

    html = templates.env.get_template("partials/meme_widget.html").render(
        meme={"id": "x');alert(1);('", "ext": "png"}, t=lambda k, **kw: k
    )
    handler = html.split("onclick='", 1)[1].split("'", 1)[0]
    assert "\\u0027" in handler and "&#39;" not in handler


def test_links_cannot_be_moved_to_an_unknown_section(client):
    """The id becomes a directory: "../.." wrote the links outside the repo."""
    with (
        patch("modules.links.router._ensure_default_section", return_value=[{"id": "default"}, {"id": "work"}]),
        patch("modules.links.router._find_link_storage", side_effect=AssertionError("must not get this far")),
    ):
        data = {"ids": "1", "section": "default", "target_section": "../../../out"}
        assert client.post("/links/bulk-move", data=data).status_code == 400


# ── Size limits ──────────────────────────────────────────────────────────────


def test_gzip_bomb_is_given_up_while_reading():
    """600 KB of gzip unpacked to over 1 GB before the size check ran."""
    seen = []

    def handler(request):
        body = gzip.compress(b"0" * (40 * 1024 * 1024))
        seen.append(len(body))
        return httpx.Response(200, content=body, headers={"content-encoding": "gzip"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await fetch_public_url(c, "http://93.184.216.34/x.png")

    with pytest.raises(ResponseTooLarge):
        asyncio.run(run())
    assert seen[0] < 100_000


def test_compressed_response_below_the_limit_is_decoded_once():
    def handler(request):
        return httpx.Response(
            200, content=gzip.compress(b"hello"), headers={"content-encoding": "gzip", "content-type": "image/png"}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await fetch_public_url(c, "http://93.184.216.34/x.png")

    resp = asyncio.run(run())
    assert resp.content == b"hello" and resp.headers["content-type"] == "image/png"


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_bomb_is_refused_before_unpacking(client, tmp_path):
    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "r1", "name": "x", "url": "https://a/b.git"})
    repo = settings_store.get_repo("r1")
    repo["permissions"] = {"read": True, "write": True}
    settings_store.upsert_repo(repo)
    store = SimpleNamespace(get_store=lambda rid: SimpleNamespace(local_path=str(tmp_path)))
    bomb = _zip([("notes/x.yaml", b"0" * (26 * 1024 * 1024))])
    assert len(bomb) < 100_000
    with patch("modules.operations.router.get_storage", return_value=store):
        r = client.post("/operations/import", data={"repo_id": "r1"}, files={"file": ("x.zip", bomb)})
    assert "too%20large" in str(r.url) or "too large" in r.text
    assert not (tmp_path / "notes").exists()


def test_zip_total_limit():
    """Many files just below the limit per file."""
    from modules.operations.router import _zip_too_large

    entries = [SimpleNamespace(file_size=25 * 1024 * 1024)] * 9
    assert _zip_too_large(SimpleNamespace(infolist=lambda: entries))


def test_zip_upload_limit(client):
    perms = {"permissions": {"read": True, "write": True}}
    settings_store.upsert_repo({**settings_store.REPO_DEFAULTS, "id": "r1", "name": "x", "url": "https://a/b", **perms})
    with (
        patch("modules.operations.router.get_storage"),
        patch("modules.operations.router.MAX_IMPORT_TOTAL_BYTES", 10),
    ):
        upload = {"file": ("x.zip", b"0" * 11)}
        r = client.post("/operations/import", data={"repo_id": "r1"}, files=upload, follow_redirects=False)
    assert "too%20large" in r.headers["location"]


@pytest.mark.parametrize("mod", ["memes", "potd"])
def test_too_large_download_is_named_as_such(client, mod):
    prefix = f"modules.{mod}.router."
    with (
        patch(prefix + "_get_store"),
        patch(prefix + "assert_public_http_url"),
        patch(prefix + "fetch_public_url", side_effect=ResponseTooLarge("x")),
    ):
        assert client.post(f"/{mod}/fetch", data={"url": "http://a/x.png"}).status_code == 413


def test_redirect_status_without_a_target_is_returned():
    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(304))
        async with httpx.AsyncClient(transport=transport) as c:
            return await fetch_public_url(c, "http://93.184.216.34/x")

    assert asyncio.run(run()).status_code == 304


@pytest.mark.parametrize("name", ["/abs/x.yaml", "../x.yaml", "a/../../x.yaml"])
def test_zip_entry_cannot_leave_the_repo(tmp_path, name):
    import contextlib

    from modules.operations.router import _import_zip

    repo = tmp_path / "repo"
    repo.mkdir()
    target = SimpleNamespace(local_path=str(repo), write_lock=contextlib.nullcontext, _commit_and_push=lambda m: None)
    entry = str(tmp_path / "abs.yaml") if name.startswith("/") else name
    assert _import_zip(target, zipfile.ZipFile(io.BytesIO(_zip([(entry, b"x")]))), "overwrite") == (0, 0)
    assert [p.name for p in tmp_path.iterdir()] == ["repo"]


# ── Tokens, addresses, passwords ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("target", "kept"), [("https://git.example.com/other", True), ("https://evil.example/x", False)]
)
def test_token_does_not_follow_a_redirect_to_another_host(target, kept):
    from core.permission_checker import _SafeRedirectHandler

    req = urllib.request.Request("https://git.example.com/api", headers={"Authorization": "token PAT"})
    new = _SafeRedirectHandler().redirect_request(req, None, 302, "Found", {}, target)
    assert (new.get_header("Authorization") == "token PAT") is kept


@pytest.mark.parametrize("header", ["Authorization", "Private-Token"])
@pytest.mark.parametrize("target", ["http://git.example.com/a", "https://evil.example/a"])
def test_token_never_leaves_https_or_the_host(header, target):
    """Back to http on the same host would send it in the clear; GitLab has its own header."""
    from core.permission_checker import _SafeRedirectHandler

    req = urllib.request.Request("https://git.example.com/a", headers={header: "PAT"})
    new = _SafeRedirectHandler().redirect_request(req, None, 302, "Found", {}, target)
    assert "PAT" not in new.headers.values()


def test_dropped_token_is_named_as_the_reason():
    """Public repos came back as read-only without any error, private ones as "not found"."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from core.permission_checker import check_permissions

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.server.target:
                self.send_response(302)
                self.send_header("Location", self.server.target)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"permissions": {"push": "Authorization" in self.headers}}).encode())

        def log_message(self, *a):
            pass

    new, old = HTTPServer(("127.0.0.1", 0), Api), HTTPServer(("127.0.0.1", 0), Api)
    new.target, old.target = None, f"http://127.0.0.1:{new.server_port}/api/v1/repos/o/r"
    for s in (new, old):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        results = []
        for port in (new.server_port, old.server_port):
            with patch("core.permission_checker._api_base", return_value=f"http://127.0.0.1:{port}/api/v1"):
                results.append(check_permissions("https://git.example.com/o/r.git", "gitea", "PAT"))
        direct, moved = results
    finally:
        new.shutdown()
        old.shutdown()
    assert direct["write"] and not direct["error"]
    assert not moved["write"] and f"redirects to 127.0.0.1:{new.server_port}" in moved["error"]


def test_site_local_ipv6_is_not_public():
    with pytest.raises(UnsafeUrlError):
        assert_http_scheme("http://[fec0::1]/x")


def test_export_needs_a_real_password(client):
    """The file holds every key and token; one character passed."""
    r = client.post("/settings/export", data={"password": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "8+characters" in r.headers["location"]


def test_backup_needs_a_real_password(client):
    r = client.post("/settings/backup-to-repo", data={"backup_password": "1234567", "backup_repo_id": ""})
    assert r.status_code == 400 and "8 characters" in r.text


def test_tls_error_is_escaped(client):
    with patch("main.tls_mod.generate_ca_and_server_cert", side_effect=ValueError("<img src=x>")):
        assert "<img" not in client.post("/settings/tls/generate", data={"tls_san": "x"}).text


def test_allowed_hosts_refuses_other_names():
    """Against DNS rebinding: a website's own domain pointed at the app's address."""
    code = (
        "import main; from fastapi.testclient import TestClient as T;"
        "print([T(main.app, base_url='http://'+h).get('/health').status_code"
        " for h in ('app.local', 'localhost:8080', '127.0.0.1:8080', 'evil.example')])"
    )
    env = {**os.environ, "ALLOWED_HOSTS": "app.local"}
    out = subprocess.run(
        ["python", "-c", code], cwd=os.path.dirname(main.__file__), env=env, capture_output=True, text=True
    )
    assert "[200, 200, 200, 400]" in out.stdout, out.stderr[-500:]
