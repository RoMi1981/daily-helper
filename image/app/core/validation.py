"""Checks that belong to the data, not to one way of entering it.

Web form and MCP tool both end in the storage classes. The forms relied on the
browser and the MCP tools had checks of their own, so the same entry was refused
on one way and broke a page on the other. A ZIP import restores files as they are
and is not checked; whatever cannot be read is skipped by yaml_io.load_entry().
"""

from datetime import date, datetime, time


class InvalidEntry(ValueError):
    """The text is meant for the user."""


def iso_date(value, field: str, required: bool = True) -> str:
    value = str(value or "").strip()
    if not value and not required:
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise InvalidEntry(f"{field} must be a date in YYYY-MM-DD format") from None


def date_range(start, end) -> tuple[str, str]:
    start, end = iso_date(start, "start_date"), iso_date(end, "end_date")
    if end < start:
        raise InvalidEntry("End date must be on or after start date")
    return start, end


def one_of(value: str, allowed, field: str) -> str:
    if value not in allowed:
        raise InvalidEntry(f"{field} must be one of: {', '.join(sorted(allowed))}")
    return value


def not_blank(value, field: str) -> str:
    value = str(value or "").strip()
    if not value:
        raise InvalidEntry(f"{field} must not be empty")
    return value


def time_range(start, end) -> tuple[time, time]:
    try:
        first, last = (datetime.strptime(str(value or ""), "%H:%M").time() for value in (start, end))
    except ValueError:
        raise InvalidEntry("Start and end time must be given as HH:MM") from None
    if last <= first:
        raise InvalidEntry("End time must be after start time")
    return first, last


def fill_template(template: str, values: dict) -> str:
    """Placeholders like {note} replaced by their values."""
    try:
        return template.format_map(values)
    except KeyError as e:
        known = ", ".join(f"{{{name}}}" for name in values)
        raise InvalidEntry(f"Unknown placeholder {{{e.args[0]}}}, possible are: {known}") from None
    except (ValueError, IndexError, AttributeError, TypeError):
        raise InvalidEntry(
            "Only plain placeholders like {note} are possible; write {{ and }} for literal braces"
        ) from None
