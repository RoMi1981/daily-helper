"""Knowledge module — routes for entries, categories, search and markdown preview."""

import asyncio
import logging
import mimetypes
import re

import markdown as md_lib
import nh3
from core import settings_store
from core.module_guard import require_module
from core.module_repos import get_module_repo_list, get_module_stores
from core.state import get_storage
from core.storage import GitStorageError
from core.templates import templates
from core.validation import InvalidEntry
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MB


def _safe_filename(name: str) -> str:
    """Strip path separators and dangerous characters from a filename."""
    name = name.replace("/", "").replace("\\", "").strip(". ")
    name = re.sub(r"[^\w\-. ]", "_", name)
    return name[:200] or "attachment"


router = APIRouter(prefix="/knowledge", dependencies=[require_module("knowledge")])

_ALLOWED_TAGS = {
    "a",
    "abbr",
    "acronym",
    "b",
    "em",
    "i",
    "strong",
    "p",
    "pre",
    "code",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "img",
    "hr",
    "br",
    "del",
    "s",
    "sup",
    "sub",
    "ul",
    "ol",
    "li",
    "blockquote",
    "input",
}
_ALLOWED_ATTRS = {
    # Without this entry nh3 allows "lang" and "title" on every tag.
    "*": set(),
    "a": {"href", "title", "rel"},
    "abbr": {"title"},
    "acronym": {"title"},
    "img": {"src", "alt", "title", "width", "height"},
    "code": {"class"},
    "pre": {"class"},
    "td": {"align"},
    "th": {"align"},
    "input": {"type", "checked", "disabled"},
}
_ALLOWED_SCHEMES = {"http", "https", "mailto"}
# After one of these an HTML parser stops reading markup (or, for <template>,
# drops the content), so a tag merely mentioned in an entry would swallow the
# rest of it. They are removed first; nh3 still checks everything that is left.
_SWALLOWING_TAGS = re.compile(
    r"</?(?:iframe|noembed|noframes|noscript|plaintext|script|style|template|textarea|title|xmp)\b[^<>]*>",
    re.IGNORECASE,
)

PAGE_SIZE = 20

_preview_rate: dict[str, list[float]] = {}
_PREVIEW_WINDOW = 10.0
_PREVIEW_MAX = 20


def render_md(text: str) -> str:
    raw_html = md_lib.markdown(text, extensions=["fenced_code", "tables", "nl2br"])
    return nh3.clean(
        _SWALLOWING_TAGS.sub("", raw_html),
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        url_schemes=_ALLOWED_SCHEMES,
        # "rel" is an allowed attribute; nh3 refuses to also set it itself.
        link_rel=None,
        # Keep the text of a <script>/<style> the pattern above did not match.
        clean_content_tags=set(),
    )


def _sidebar(storage) -> list[dict]:
    if not storage:
        return []
    stores = get_module_stores("knowledge", storage)
    result = []
    repo_map = {r["id"]: r.get("name", r["id"]) for r in storage._cfg.get("repos", [])}
    for store in stores:
        try:
            for cat in store.get_categories():
                result.append(
                    {
                        "repo_id": store.repo_id,
                        "repo_name": repo_map.get(store.repo_id, store.repo_id),
                        "category": cat,
                    }
                )
        except Exception:
            pass
    return result


@router.get("/", response_class=HTMLResponse)
async def index(request: Request, q: str = ""):
    storage = get_storage()
    categories = _sidebar(storage)
    stores = get_module_stores("knowledge", storage)
    all_entries = []
    for s in stores:
        try:
            all_entries.extend(s.get_entries())
        except Exception:
            pass
    pinned = [e for e in all_entries if e.get("pinned")]
    unpinned = [e for e in all_entries if not e.get("pinned")]
    cfg = settings_store.load()
    return templates.TemplateResponse(
        request,
        "knowledge/index.html",
        {
            "categories": categories,
            "pinned": pinned,
            "recent": unpinned,
            "configured": bool(cfg.get("repos")),
            "active_module": "knowledge",
            "q": q,
        },
    )


@router.get("/search", response_class=HTMLResponse)
async def search(request: Request, q: str = "", category: str = ""):
    storage = get_storage()
    results = []
    if storage:
        if q:
            for store in get_module_stores("knowledge", storage):
                try:
                    r = store.search(q)
                    if category:
                        r = [x for x in r if x.get("category") == category]
                    results.extend(r)
                except Exception:
                    pass
        elif category:
            for store in get_module_stores("knowledge", storage):
                try:
                    results.extend(store.get_entries(category))
                except Exception:
                    pass
    return templates.TemplateResponse(
        request,
        "partials/search_results.html",
        {
            "results": results,
            "query": q,
            "category": category,
        },
    )


def _new_form(request: Request, values: dict, error: str = "", status_code: int = 200):
    """The form with what was typed so far. After an error it used to come back empty
    and the whole text was gone."""
    storage = get_storage()
    categories = _sidebar(storage)
    cfg = settings_store.load()
    module_repo_list = get_module_repo_list("knowledge", storage)
    # Filter to writable repos only for writing
    writable_ids = {r["id"] for r in cfg.get("repos", []) if r.get("permissions", {}).get("write")}
    writable_repos = [r for r in module_repo_list if r["id"] in writable_ids] or module_repo_list
    primary_id = settings_store.get_module_repos("knowledge").get("primary", "")
    categories_by_repo: dict[str, list[str]] = {}
    for item in categories:
        categories_by_repo.setdefault(item["repo_id"], []).append(item["category"])
    default_repo = primary_id or (writable_repos[0]["id"] if writable_repos else "")
    return templates.TemplateResponse(
        request,
        "knowledge/new.html",
        {
            "categories": categories,
            "categories_by_repo": categories_by_repo,
            "writable_repos": writable_repos,
            "primary_repo_id": values.get("repo_id") or default_repo,
            "values": values,
            "entry_templates": settings_store.get_templates(),
            "error": error,
            "configured": bool(cfg.get("repos")),
            "active_module": "knowledge",
        },
        status_code=status_code,
    )


@router.get("/new", response_class=HTMLResponse)
async def new_entry_form(request: Request, error: str = "", title: str = "", category: str = ""):
    """title and category come from the quick capture dialog."""
    return _new_form(request, {"title": title, "category": category}, error)


@router.post("/entries")
async def create_entry(
    request: Request,
    repo_id: str = Form(...),
    category: str = Form(""),
    new_category: str = Form(""),
    title: str = Form(""),
    content: str = Form(""),
):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    effective_category = new_category.strip() or category.strip().replace("__new__", "")
    values = {"repo_id": repo_id, "category": effective_category, "title": title, "content": content}
    repo = settings_store.get_repo(repo_id) or {}
    if not repo.get("permissions", {}).get("write", False):
        raise HTTPException(status_code=403, detail="Repository is read-only")
    problem = ""
    if not effective_category:
        problem = "Category required"
    elif "/" in effective_category:
        problem = 'Category name must not contain "/".'
    elif not title.strip():
        problem = "Title required"
    elif not content.strip():
        problem = "Content must not be empty."
    if problem:
        return _new_form(request, values, problem, status_code=400)
    try:
        result = await asyncio.to_thread(
            storage.save_entry,
            repo_id=repo_id,
            category=effective_category,
            title=title.strip(),
            content=content.strip(),
        )
    except GitStorageError as e:
        return _new_form(request, values, str(e), status_code=409)
    return RedirectResponse(
        f"/knowledge/entries/{result['repo_id']}/{result['category']}/{result['slug']}",
        status_code=303,
    )


@router.get("/entries/{repo_id}/{category}/{slug}", response_class=HTMLResponse)
async def view_entry(request: Request, repo_id: str, category: str, slug: str):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    entry = storage.get_entry(repo_id, category, slug)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    entry["html"] = render_md(entry["content"])
    categories = _sidebar(storage)
    cfg = settings_store.load()
    repo_name = next(
        (r.get("name", repo_id) for r in cfg.get("repos", []) if r["id"] == repo_id),
        repo_id,
    )
    repo = settings_store.get_repo(repo_id) or {}
    writable = repo.get("permissions", {}).get("write", False)
    return templates.TemplateResponse(
        request,
        "knowledge/entry.html",
        {
            "entry": entry,
            "categories": categories,
            "repo_name": repo_name,
            "writable": writable,
            "configured": bool(cfg.get("repos")),
            "active_module": "knowledge",
        },
    )


def _edit_form(request: Request, entry: dict, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(
        request,
        "knowledge/edit.html",
        {
            "entry": entry,
            "categories": _sidebar(get_storage()),
            "error": error,
            "configured": bool(settings_store.load().get("repos")),
            "active_module": "knowledge",
        },
        status_code=status_code,
    )


@router.get("/entries/{repo_id}/{category}/{slug}/edit", response_class=HTMLResponse)
async def edit_entry_form(request: Request, repo_id: str, category: str, slug: str, error: str = ""):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    entry = storage.get_entry(repo_id, category, slug)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    return _edit_form(request, entry, error)


@router.post("/entries/{repo_id}/{category}/{slug}/edit")
async def update_entry(
    request: Request,
    repo_id: str,
    category: str,
    slug: str,
    title: str = Form(""),
    content: str = Form(""),
):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    repo = settings_store.get_repo(repo_id) or {}
    if not repo.get("permissions", {}).get("write", False):
        raise HTTPException(status_code=403, detail="Repository is read-only")
    # What was typed, not what is stored: after an error the changes were gone.
    typed = {"repo_id": repo_id, "category": category, "slug": slug, "title": title, "content": content}
    if not title.strip() or not content.strip():
        problem = "Title required" if not title.strip() else "Content must not be empty."
        return _edit_form(request, typed, problem, status_code=400)
    try:
        result = await asyncio.to_thread(
            storage.update_entry,
            repo_id=repo_id,
            category=category,
            slug=slug,
            title=title.strip(),
            content=content.strip(),
        )
    except (GitStorageError, InvalidEntry) as e:
        return _edit_form(request, typed, str(e), status_code=409)
    return RedirectResponse(
        f"/knowledge/entries/{result['repo_id']}/{result['category']}/{result['slug']}",
        status_code=303,
    )


@router.post("/entries/{repo_id}/{category}/{slug}/pin", response_class=HTMLResponse)
async def pin_entry(request: Request, repo_id: str, category: str, slug: str):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    repo = settings_store.get_repo(repo_id) or {}
    if not repo.get("permissions", {}).get("write", False):
        raise HTTPException(status_code=403, detail="Repository is read-only")
    try:
        result = await asyncio.to_thread(storage.toggle_pin, repo_id, category, slug)
    except GitStorageError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    pinned = result["pinned"]
    return templates.TemplateResponse(
        request,
        "partials/pin_button.html",
        {
            "repo_id": repo_id,
            "category": category,
            "slug": slug,
            "pinned": pinned,
        },
    )


@router.post("/entries/{repo_id}/{category}/{slug}/attachments")
async def upload_attachment(repo_id: str, category: str, slug: str, file: UploadFile = File(...)):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    repo = settings_store.get_repo(repo_id) or {}
    if not repo.get("permissions", {}).get("write", False):
        raise HTTPException(status_code=403, detail="Repository is read-only")
    data = await file.read(MAX_ATTACHMENT_BYTES + 1)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 25 MB)")
    filename = _safe_filename(file.filename or "attachment")
    try:
        await asyncio.to_thread(storage.save_attachment, repo_id, category, slug, filename, data)
    except GitStorageError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:
        logger.exception("Attachment upload failed for %s/%s/%s", repo_id, category, slug)
        raise HTTPException(status_code=500, detail="Failed to save attachment") from e
    return RedirectResponse(f"/knowledge/entries/{repo_id}/{category}/{slug}", status_code=303)


@router.get("/entries/{repo_id}/{category}/{slug}/attachments/{filename}")
async def download_attachment(repo_id: str, category: str, slug: str, filename: str):
    filename = _safe_filename(filename)
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    data = storage.get_attachment(repo_id, category, slug, filename)
    if data is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    mime, _ = mimetypes.guess_type(filename)
    return Response(
        content=data,
        media_type=mime or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/entries/{repo_id}/{category}/{slug}/attachments/{filename}/delete")
async def delete_attachment(repo_id: str, category: str, slug: str, filename: str):
    filename = _safe_filename(filename)
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    repo = settings_store.get_repo(repo_id) or {}
    if not repo.get("permissions", {}).get("write", False):
        raise HTTPException(status_code=403, detail="Repository is read-only")
    await asyncio.to_thread(storage.delete_attachment, repo_id, category, slug, filename)
    return RedirectResponse(f"/knowledge/entries/{repo_id}/{category}/{slug}", status_code=303)


@router.get("/entries/{repo_id}/{category}/{slug}/history", response_class=HTMLResponse)
async def entry_history(request: Request, repo_id: str, category: str, slug: str):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    entry = storage.get_entry(repo_id, category, slug)
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    gs = storage.get_store(repo_id)
    if not gs:
        raise HTTPException(status_code=404, detail="Repo not found")
    path = f"knowledge/{category}/{slug}.md"
    commits = gs.get_file_history(path)
    sha = request.query_params.get("sha")
    diff = gs.get_file_diff(sha, path) if sha else None
    cfg = settings_store.load()
    repo_name = next(
        (r.get("name", repo_id) for r in cfg.get("repos", []) if r["id"] == repo_id),
        repo_id,
    )
    return templates.TemplateResponse(
        request,
        "knowledge/history.html",
        {
            "entry": entry,
            "commits": commits,
            "diff": diff,
            "selected_sha": sha,
            "repo_name": repo_name,
            "active_module": "knowledge",
        },
    )


@router.post("/entries/{repo_id}/{category}/{slug}/delete")
async def delete_entry(repo_id: str, category: str, slug: str):
    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=503, detail="Storage not configured")
    repo = settings_store.get_repo(repo_id) or {}
    if not repo.get("permissions", {}).get("write", False):
        raise HTTPException(status_code=403, detail="Repository is read-only")
    try:
        deleted = await asyncio.to_thread(storage.delete_entry, repo_id, category, slug)
    except GitStorageError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    if not deleted:
        raise HTTPException(status_code=404, detail="Entry not found")
    return RedirectResponse("/knowledge", status_code=303)


@router.get("/category/{category}", response_class=HTMLResponse)
async def category_view(request: Request, category: str, page: int = 1):
    storage = get_storage()
    all_entries = []
    for store in get_module_stores("knowledge", storage):
        try:
            all_entries.extend(store.get_entries(category=category))
        except Exception:
            pass
    total = len(all_entries)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    entries = all_entries[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    categories = _sidebar(storage)
    cfg = settings_store.load()
    return templates.TemplateResponse(
        request,
        "knowledge/category.html",
        {
            "category": category,
            "entries": entries,
            "total": total,
            "page": page,
            "total_pages": total_pages,
            "categories": categories,
            "configured": bool(cfg.get("repos")),
            "active_module": "knowledge",
        },
    )
