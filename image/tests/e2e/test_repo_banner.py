"""E2E tests for the repository status banner — visible at all, dismiss button, phone width."""

from pathlib import Path

from playwright.sync_api import Page, expect

from tests.e2e.conftest import E2E_REPO_ID

BRANCH = "daily-helper-conflict-20261224-101500"


def _note(app_data_dir) -> Path:
    return Path(app_data_dir) / "repos" / E2E_REPO_ID / ".git" / "daily-helper-conflict"


def test_conflict_notice_is_shown_and_can_be_dismissed(page: Page, live_server, app_data_dir):
    """The banner markup asked htmx for an out-of-band swap without an id. htmx drops
    such an element, so neither this notice nor "offline" was ever visible."""
    page.goto(f"{live_server}/tasks")  # makes sure the clone exists
    _note(app_data_dir).write_text(BRANCH + "\n")
    try:
        page.set_viewport_size({"width": 390, "height": 800})
        page.goto(f"{live_server}/tasks")
        banner = page.locator("#repo-status-banner")
        expect(banner).to_contain_text(BRANCH)
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")

        banner.get_by_role("button").click()
        expect(banner).to_be_empty()
        assert not _note(app_data_dir).exists()
    finally:
        _note(app_data_dir).unlink(missing_ok=True)
