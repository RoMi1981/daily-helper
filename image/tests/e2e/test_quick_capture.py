"""E2E tests for the Quick-Capture Modal (q key) and Help shortcut (? key)."""

import re
import uuid

from playwright.sync_api import Page, expect

from .conftest import E2E_REPO_ID, E2E_REPO_ID_2

# to_have_class with a plain string compares the whole class attribute, so
# not_to_have_class("open") passed for "qc-backdrop open" too and checked nothing.
OPEN = re.compile(r"\bopen\b")
# Saving pushes to git before the server answers.
SAVE_TIMEOUT = 20000


def _uid():
    return uuid.uuid4().hex[:6]


def _open_tab(page: Page, live_server, label: str) -> bool:
    page.goto(f"{live_server}/")
    page.wait_for_load_state("networkidle")
    page.keyboard.press("q")
    tab = page.locator(".qc-tab", has_text=label)
    if tab.count() == 0:
        return False  # module disabled
    tab.first.click()
    return True


def _save_and_find(page: Page, live_server, list_path: str, text: str):
    page.locator("#qc-submit").click()
    expect(page.locator(".qc-backdrop")).not_to_have_class(OPEN, timeout=SAVE_TIMEOUT)
    page.goto(f"{live_server}{list_path}")
    page.wait_for_load_state("networkidle")
    expect(page.get_by_text(text).first).to_be_visible()


class TestQuickCaptureModal:
    def test_q_key_opens_modal(self, page: Page, live_server):
        """Pressing q on the home page opens the Quick-Capture modal."""
        page.goto(f"{live_server}/")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("q")
        expect(page.locator(".qc-backdrop")).to_have_class("qc-backdrop open")

    def test_esc_closes_modal(self, page: Page, live_server):
        """Pressing Esc closes the Quick-Capture modal."""
        page.goto(f"{live_server}/")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("q")
        expect(page.locator(".qc-backdrop")).to_have_class("qc-backdrop open")
        # The modal focuses its first field; Esc used to be ignored from there.
        expect(page.locator("#qc-fields input").first).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.locator(".qc-backdrop")).not_to_have_class(OPEN)

    def test_modal_has_type_tabs(self, page: Page, live_server):
        """The modal shows type tabs (at least Tasks)."""
        page.goto(f"{live_server}/")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("q")
        expect(page.locator(".qc-tab").first).to_be_visible()

    def test_q_key_ignored_in_input(self, page: Page, live_server):
        """Pressing q while an input is focused does not open the modal."""
        page.goto(f"{live_server}/")
        page.wait_for_load_state("networkidle")
        page.locator(".nav-search-input").focus()
        page.keyboard.press("q")
        expect(page.locator(".qc-backdrop")).not_to_have_class(OPEN)

    def test_backdrop_click_closes_modal(self, page: Page, live_server):
        """Clicking the backdrop (outside the modal box) closes it."""
        page.goto(f"{live_server}/")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("q")
        expect(page.locator(".qc-backdrop")).to_have_class("qc-backdrop open")
        # Click on the backdrop itself (top-left corner, outside the modal box)
        page.locator(".qc-backdrop").click(position={"x": 5, "y": 5})
        expect(page.locator(".qc-backdrop")).not_to_have_class(OPEN)

    def test_task_tab_shows_title_field(self, page: Page, live_server):
        """Selecting the Task tab shows a title input field."""
        page.goto(f"{live_server}/")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("q")
        # Click Task tab
        task_tab = page.locator(".qc-tab", has_text="Task")
        if task_tab.count() > 0:
            task_tab.first.click()
            expect(page.locator("#qc-fields input[name='title']")).to_be_visible()

    def test_save_task_via_modal(self, page: Page, live_server):
        """Saving a task via the Quick-Capture modal creates the task."""
        uid = _uid()
        if not _open_tab(page, live_server, "Task"):
            return
        page.locator("#qc-fields input[name='title']").fill(f"QC Task {uid}")
        _save_and_find(page, live_server, "/tasks", f"QC Task {uid}")

    def test_save_note_via_modal(self, page: Page, live_server):
        """Saving a note creates it. The modal posted to /notes, which has no
        POST route; the 405 was swallowed and the note silently lost."""
        uid = _uid()
        if not _open_tab(page, live_server, "Note"):
            return
        page.locator("#qc-fields input[name='subject']").fill(f"QC Note {uid}")
        _save_and_find(page, live_server, "/notes", f"QC Note {uid}")

    def test_save_link_via_modal(self, page: Page, live_server):
        """Saving a link creates it (same lost-POST bug as notes)."""
        uid = _uid()
        if not _open_tab(page, live_server, "Link"):
            return
        page.locator("#qc-fields input[name='title']").fill(f"QC Link {uid}")
        page.locator("#qc-fields input[name='url']").fill(f"https://example.com/qc-{uid}")
        _save_and_find(page, live_server, "/links", f"QC Link {uid}")

    def test_save_snippet_via_modal(self, page: Page, live_server):
        """Saving a snippet creates it (same lost-POST bug as notes)."""
        uid = _uid()
        if not _open_tab(page, live_server, "Snippet"):
            return
        page.locator("#qc-fields input[name='title']").fill(f"QC Snippet {uid}")
        page.locator("#qc-fields input[name='step_cmd_0']").fill(f"echo qc-{uid}")
        _save_and_find(page, live_server, "/snippets", f"QC Snippet {uid}")

    def test_failed_save_shows_error_and_keeps_modal(self, page: Page, live_server):
        """A rejected save keeps the modal open with an error instead of doing nothing."""
        if not _open_tab(page, live_server, "Task"):
            return
        page.route("**/tasks", lambda route: route.fulfill(status=500, body="boom"))
        title = f"QC Fail {_uid()}"
        page.locator("#qc-fields input[name='title']").fill(title)
        page.locator("#qc-submit").click()
        expect(page.locator("#qc-error")).to_be_visible()
        expect(page.locator(".qc-backdrop")).to_have_class(OPEN)
        expect(page.locator("#qc-fields input[name='title']")).to_have_value(title)
        page.keyboard.press("Escape")
        expect(page.locator(".qc-backdrop")).not_to_have_class(OPEN)
        expect(page.locator("#qc-error")).to_be_hidden()


class TestHelpKeyboardShortcut:
    def test_question_mark_on_tasks_navigates_to_help(self, page: Page, live_server):
        """Pressing ? on the tasks page navigates to /help/tasks."""
        page.goto(f"{live_server}/tasks")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("?")
        page.wait_for_url("**/help/tasks")
        assert "/help/tasks" in page.url

    def test_question_mark_on_notes_navigates_to_help(self, page: Page, live_server):
        """Pressing ? on the notes page navigates to /help/notes."""
        page.goto(f"{live_server}/notes")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("?")
        page.wait_for_url("**/help/notes")
        assert "/help/notes" in page.url

    def test_question_mark_on_dashboard_opens_its_help(self, page: Page, live_server):
        """Pressing ? on the dashboard opens the widget dashboard help.

        This test used to assert that nothing happens here. That only held
        because the shortcut carried its own list of ten modules, without the
        dashboard — although /help/widgets exists and the user guide promises
        `?` on every module page.
        """
        page.goto(f"{live_server}/widgets")
        page.wait_for_load_state("networkidle")
        page.keyboard.press("?")
        page.wait_for_url("**/help/widgets")
        assert "/help/widgets" in page.url

    def test_question_mark_on_search_does_nothing(self, page: Page, live_server):
        """Pages without a help page (search) stay where they are."""
        page.goto(f"{live_server}/search")
        page.wait_for_load_state("networkidle")
        current_url = page.url
        page.locator("body").click(position={"x": 5, "y": 300})
        page.keyboard.press("?")
        page.wait_for_timeout(300)
        assert page.url == current_url

    def test_help_page_renders_content(self, page: Page, live_server):
        """The tasks help page renders actual content."""
        page.goto(f"{live_server}/help/tasks")
        page.wait_for_load_state("networkidle")
        expect(page.locator(".markdown-body")).to_be_visible()
        # Help page has a back link
        expect(page.locator("a", has_text="Back").first).to_be_visible()


class TestSearchHighlighting:
    def test_search_result_shows_snippet(self, page: Page, live_server):
        """Search results show a context snippet below the title."""
        uid = _uid()
        # Create a note with unique body text
        page.goto(f"{live_server}/notes/new")
        page.fill('[name="subject"]', f"Snippet Note {uid}")
        page.fill('[name="body"]', f"unique_highlight_content_{uid} more text here")
        page.get_by_role("button", name="Create").click()
        page.wait_for_load_state("networkidle")

        page.goto(f"{live_server}/search?q=unique_highlight_content_{uid}")
        page.wait_for_selector(".search-snippet", timeout=10000)

        # The snippet div should be present and contain the search term
        snippet = page.locator(".search-snippet").first
        expect(snippet).to_be_visible()
        expect(snippet).to_contain_text(f"unique_highlight_content_{uid}")

    def test_search_snippet_contains_mark_element(self, page: Page, live_server):
        """Search snippets wrap the matched term in a <mark> element."""
        uid = _uid()
        page.goto(f"{live_server}/notes/new")
        page.fill('[name="subject"]', f"Mark Test {uid}")
        page.fill('[name="body"]', f"markable_term_{uid} in body")
        page.get_by_role("button", name="Create").click()
        page.wait_for_load_state("networkidle")

        page.goto(f"{live_server}/search?q=markable_term_{uid}", wait_until="networkidle")
        page.wait_for_selector(".search-snippet mark", timeout=30000)

        mark = page.locator(".search-snippet mark").first
        expect(mark).to_be_visible()


def test_knowledge_opens_the_form_filled_in(page: Page, live_server):
    """Title and category were passed on in the address, and the form ignored both."""
    if not _open_tab(page, live_server, "Knowledge"):
        return
    title = f"QC {_uid()}"
    page.locator('#qc-fields [name="title"]').fill(title)
    page.locator('#qc-fields [name="category"]').fill("Brand new")
    page.locator("#qc-submit").click()
    page.wait_for_url("**/knowledge/new?**")
    expect(page.locator("#title")).to_have_value(title)
    expect(page.locator("#category")).to_have_value("__new__")
    expect(page.locator("#new_category")).to_be_visible()
    expect(page.locator("#new_category")).to_have_value("Brand new")


def test_category_of_another_repo_is_a_new_one_here(page: Page, live_server):
    """The list holds the categories of all repos, hidden for the ones not chosen. A
    hidden one was selected, and the entry would have been saved without a category."""
    category = f"Only02 {_uid()}"
    form = {"repo_id": E2E_REPO_ID_2, "category": "__new__", "new_category": category, "title": "x", "content": "x"}
    assert page.request.post(f"{live_server}/knowledge/entries", form=form, max_redirects=0).status == 303
    page.goto(f"{live_server}/knowledge/new?title=T&category={category}")
    expect(page.locator("#repo_id")).to_have_value(E2E_REPO_ID)
    expect(page.locator("#category")).to_have_value("__new__")
    expect(page.locator("#new_category")).to_have_value(category)
