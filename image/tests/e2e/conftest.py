"""Shared fixtures for Playwright E2E tests.

Every pytest process (one per pytest-xdist worker) has its own app, data directory and
two git repositories on the local disk, so any number of them run side by side. The way
to a real server over SSH is covered by tests/test_storage_integration.py.
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

# In Docker (WORKDIR /app, COPY app/ ./): main.py liegt direkt in /app
# Lokal (image/tests/e2e/): main.py liegt in image/app/
_tests_root = Path(__file__).parent.parent.parent
APP_DIR = str(_tests_root) if (_tests_root / "main.py").exists() else str(_tests_root / "app")


def _free_port() -> int:
    """Ask the OS for a free TCP port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


E2E_PORT = _free_port()
E2E_REPO_ID = "e2e-test-repo"
E2E_REPO_ID_2 = "e2e-test-repo-02"


def _empty_repo(folder: Path) -> str:
    def git(*args: str) -> None:
        identity = ("-c", "user.name=E2E Test", "-c", "user.email=e2e@test.local")
        subprocess.run(["git", *identity, *args], cwd=folder, check=True)

    git("init", "-q", "-b", "main", "seed")
    git("-C", "seed", "commit", "-q", "--allow-empty", "-m", "seed")
    git("clone", "-q", "--bare", "seed", "repo.git")
    return str(folder / "repo.git")


def _redis_url() -> str:
    """A database of its own per process: all of them use the same repo ids."""
    url = os.environ.get("REDIS_URL")
    worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw")
    return f"{url.rstrip('/')}/{worker}" if url else "redis://127.0.0.1:9999"


def _check_cache(base: str) -> None:
    """The app goes on without a cache; the run would be green and not have tested it."""
    if os.environ.get("REDIS_URL"):
        with urllib.request.urlopen(f"{base}/health", timeout=10) as response:
            assert json.load(response)["cache"], "REDIS_URL is set, but the app runs without a cache"


@pytest.fixture(scope="session")
def app_data_dir(tmp_path_factory):
    """Write settings.json pointing to two empty repositories of this process."""
    d = tmp_path_factory.mktemp("e2e-data")
    remotes = [_empty_repo(tmp_path_factory.mktemp("remote")) for _ in range(2)]
    settings = {
        "repos": [
            {
                "id": E2E_REPO_ID,
                "name": "E2E Test Repo",
                "url": remotes[0],
                "enabled": True,
                "auth_mode": "none",
                "permissions": {"read": True, "write": True},
            },
            {
                "id": E2E_REPO_ID_2,
                "name": "E2E Test Repo 02",
                "url": remotes[1],
                "enabled": True,
                "auth_mode": "none",
                "permissions": {"read": True, "write": True},
            },
        ],
        "git_user_name": "E2E Test",
        "git_user_email": "e2e@test.local",
        "sprint_anchor_date": "2026-01-05",
        "sprint_duration_weeks": 3,
        "sprint_name_prefix": "E2E Sprint",
        "modules_enabled": {
            "knowledge": True,
            "tasks": True,
            "vacations": True,
            "notes": True,
            "links": True,
            "runbooks": True,
            "mail_templates": True,
            "ticket_templates": True,
            "appointments": True,
            "memes": True,
        },
    }
    (d / "settings.json").write_text(json.dumps(settings))
    return str(d)


@pytest.fixture(scope="session")
def live_server(app_data_dir):
    """Start the FastAPI app with uvicorn and wait until /health responds."""
    env = {
        **os.environ,
        "DATA_DIR": app_data_dir,
        "REDIS_URL": _redis_url(),
        # High throttle: E2E has a single writer (the test process via HTTP POST).
        # All writes are committed locally before the read — no remote pull needed.
        # Eliminates ~17 × 15s pull stalls across the test run (~4 min saved).
        "PULL_THROTTLE_SECONDS": "3600",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(E2E_PORT),
            "--log-level",
            "warning",
        ],
        cwd=APP_DIR,
        env=env,
    )
    base = f"http://127.0.0.1:{E2E_PORT}"
    # The app itself waits up to 20 s for its clones; on a busy runner 30 s were not enough
    # and all tests failed at once.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"{base}/health", timeout=1)
            break
        except Exception:
            if proc.poll() is not None:
                raise RuntimeError(f"uvicorn exited early (code {proc.returncode})") from None
            time.sleep(0.5)
    else:
        proc.terminate()
        raise RuntimeError("Server did not become ready within 120 s")
    # It answers before the clones are finished; the first page then had no form. The
    # banner names every repo that is not usable yet.
    while notice := urllib.request.urlopen(f"{base}/api/repos-status-banner", timeout=10).read().decode():
        if time.monotonic() > deadline:
            proc.terminate()
            raise RuntimeError(f"The test repositories are not usable: {notice}")
        time.sleep(0.5)
    _check_cache(base)

    yield base

    try:
        _check_cache(base)
    finally:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="session")
def base_url(live_server):
    """Override pytest-playwright base_url so page.goto('/path') works."""
    return live_server


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    """Grant clipboard permissions for clipboard-related tests."""
    return {
        **browser_context_args,
        "permissions": ["clipboard-read", "clipboard-write"],
    }


@pytest.fixture(autouse=True)
def set_page_timeout(page):
    """Increase default timeouts to 60 s — E2E server may be slow after many git ops."""
    page.set_default_timeout(60_000)
    page.set_default_navigation_timeout(60_000)


@pytest.fixture(scope="session")
def seeded_links(live_server):
    """Pre-create link test data once per session to minimise git pushes."""
    import urllib.parse

    links = [
        {"title": "E2E Link Alpha", "url": "https://example.com/alpha", "category": ""},
        {"title": "E2E Docs Link", "url": "https://docs.example.com", "category": "E2E-Docs"},
        {"title": "E2E URL Check", "url": "https://urlcheck.example.com", "category": ""},
        {
            "title": "E2E Filtered Link",
            "url": "https://filtered.example.com",
            "category": "E2E-Filter",
        },
        {"title": "E2E Quasar Link", "url": "https://quasar.example.com", "category": ""},
    ]
    for link in links:
        data = urllib.parse.urlencode({k: v for k, v in link.items()}).encode()
        req = urllib.request.Request(
            f"{live_server}/links/new",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=30)
    return True


@pytest.fixture(scope="session")
def seeded_overflow_content(live_server):
    """Create notes with long subjects and long spaceless bodies.

    Ensures /notes and /history have real content with strings that can overflow
    on mobile — the main blind spot of the empty-page responsive tests.
    """
    import urllib.parse

    def _post(url, fields):
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=30)

    # Notes — long subject (tests word-break in list card + history audit entry)
    _post(
        f"{live_server}/notes/new",
        {
            "subject": "E2ELongSubjectOverflowTestWithoutAnySpacesForMobileLayoutCheck",
            "body": "Normal body for overflow subject test",
        },
    )
    # Notes — long spaceless body (simulates Fernet ciphertext; tests word-break:break-all)
    _post(
        f"{live_server}/notes/new",
        {
            "subject": "E2E Encrypted Note Overflow Test",
            "body": (
                "SGVsbG9Xb3JsZEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaYWJjZGVmZ2hpamts"
                "bW5vcHFyc3R1dnd4eXoxMjM0NTY3ODkwQUJDREVGR0hJSktMTU5PUFFSU1RVVldY"
            ),
        },
    )

    # Tasks — long title without spaces (tests .task-title overflow in task card)
    _post(
        f"{live_server}/tasks",
        {
            "title": "E2ELongTaskTitleWithoutSpacesForMobileOverflowLayoutTestingPurposes",
            "description": "",
            "priority": "medium",
            "recurring": "none",
        },
    )

    # Runbooks — long title without spaces (tests card-as-container word-break)
    _post(
        f"{live_server}/runbooks/new",
        {
            "title": "E2ELongRunbookTitleWithoutSpacesForMobileOverflowLayoutTestingPurposes",
            "description": "",
        },
    )

    # Snippets — long command rendered with white-space:nowrap. Its min-content
    # width is the full line, which widens the content grid column on desktop
    # unless .content carries min-width:0.
    _post(
        f"{live_server}/snippets/new",
        {
            "title": "E2E Long Command Snippet",
            "description": "",
            "step_desc_0": "Deploy",
            "step_cmd_0": (
                "docker run --rm -it "
                "-v /a/very/long/path/without/spaces/but/with/slashes/and/further/segments:/data "
                "--entrypoint /bin/bash "
                "registry.internal.company.example/team/subteam/image-name:tag-1234567890abcdef1234567890"
            ),
        },
    )

    return True
