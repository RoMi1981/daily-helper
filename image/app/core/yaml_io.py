"""Reading the YAML files of the data repos in one place."""

import logging
from datetime import date

import yaml

from core.validation import InvalidEntry

logger = logging.getLogger(__name__)

# The parser of libyaml, about ten times as fast as the one written in Python.
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

# Skipped files per repo id, for the banner and the MCP lists.
_unreadable: dict[str, set[str]] = {}


def safe_load(raw):
    """yaml.safe_load with the fast parser."""
    return yaml.load(raw, Loader=_Loader)  # noqa: S506 — both are safe loaders


# Yes or no; typed by hand as 0 or 1 they must not become the text "0", which is true.
_FLAGS = ("done", "active", "default", "pinned", "encrypted")


def _as_text(value):
    """The app writes text and yes/no. An empty field, or a date or number typed
    without quotes, becomes an object that cannot be sorted, searched or cut
    together with that text."""
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, dict):
        return {k: bool(v) if k in _FLAGS and not isinstance(v, str) else _as_text(v) for k, v in value.items()}
    if isinstance(value, list):  # the steps of a runbook
        return [_as_text(v) for v in value]
    return value


def _parse(raw: bytes | str) -> dict:
    # ValueError covers bytes that are not UTF-8 and dates like 2026-02-30.
    data = safe_load(raw)
    if not isinstance(data, dict):
        raise ValueError("not a list of fields")
    return _as_text(data)


def load_entry(git, path: str, raw: bytes | str, strict: bool = False) -> dict | None:
    """The entry in *raw*, or None if it cannot be read.

    A single broken file (edited by hand, half a merge) used to take the whole
    list down with it. It is skipped and remembered instead: without a notice, a
    missing vacation only shows as too many days left. strict=True raises, for a
    single entry and for callers whose result would be wrong without it.
    """
    try:
        return _parse(raw)
    except (yaml.YAMLError, ValueError) as e:
        if strict:
            raise InvalidEntry(f"{path} is unreadable: {e}") from e
        logger.warning("Skipped unreadable file %s: %s", path, e)
        _unreadable.setdefault(getattr(git, "repo_id", ""), set()).add(path)
        return None


def unreadable_files(git) -> list[str]:
    """Files of this repo that were skipped and are still broken."""
    paths = _unreadable.get(getattr(git, "repo_id", ""), set())
    for path in list(paths):
        raw = git.read_committed(path)
        try:
            if raw is not None:
                _parse(raw)
        except (yaml.YAMLError, ValueError):
            continue
        paths.discard(path)
    return sorted(paths)
