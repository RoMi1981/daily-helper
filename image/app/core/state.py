"""Global storage state — shared singleton to avoid circular imports."""

from __future__ import annotations

import asyncio
import logging
import threading

logger = logging.getLogger(__name__)

_storage = None
_swap_lock = threading.Lock()


def _build(clone_missing: bool):
    from core import settings_store
    from core.storage import MultiRepoStorage

    cfg = settings_store.load()
    if not cfg.get("repos"):
        return None
    return MultiRepoStorage(cfg, clone_missing=clone_missing)


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def get_storage():
    global _storage
    if _storage is None:
        # On the event loop no clone: it would stop every other request until the
        # git server answers. The background loop fetches the missing ones.
        try:
            new = _build(clone_missing=not _on_event_loop())
        except Exception as e:
            logger.error("Storage init failed: %s", e)
            return None
        with _swap_lock:
            if _storage is None:
                _storage = new
    return _storage


_reload_lock = asyncio.Lock()


async def reload_storage():
    """Apply changed repo settings. Clones in a worker thread and keeps the old
    storage in use until the new one is ready."""
    global _storage
    # One after the other, each with the settings as they are then: of two parallel
    # ones the slower won, even if it knew the older settings.
    async with _reload_lock:
        try:
            new = await asyncio.to_thread(_build, True)
        except Exception as e:
            logger.error("Storage reload failed, keeping the previous one: %s", e)
            return
        with _swap_lock:
            old, _storage = _storage, new
        if old is not None:
            await asyncio.to_thread(_retire, old)


def _retire(storage) -> None:
    """Delete the credential files, but not under a write that is still pushing."""
    for store in storage._stores.values():
        try:
            with store.write_lock():
                store.cleanup()
        except Exception as e:
            logger.warning("Cleanup of repo %s failed: %s", getattr(store, "repo_id", "?"), e)


def reset_storage():
    global _storage
    if _storage is not None:
        try:
            _storage.cleanup()
        except Exception:
            pass
    _storage = None
