"""Vacation storage — YAML files in vacations/ subdirectory of the data repo."""

import logging
import uuid
from datetime import date
from pathlib import Path

import yaml
from core.dates import in_year
from core.validation import date_range, one_of
from core.yaml_io import load_entry, safe_load

logger = logging.getLogger(__name__)


def _new_id() -> str:
    return uuid.uuid4().hex[:8]


VALID_STATUS = {"planned", "requested", "approved", "documented", "rejected"}


class VacationStorage:
    """Manages vacation entries and account in the data git repo."""

    def __init__(self, git_storage):
        self._git = git_storage
        self._vac_dir = Path(git_storage.local_path) / "vacations"
        self._entries_dir = self._vac_dir / "entries"

    def _ensure_dirs(self):
        self._entries_dir.mkdir(parents=True, exist_ok=True)

    def _read_yaml(self, path: Path) -> dict | None:
        try:
            with open(path, encoding="utf-8") as f:
                data = safe_load(f)
            return data if isinstance(data, dict) else None
        except Exception as e:
            logger.warning("Failed to read %s: %s", path, e)
            return None

    def _write_yaml(self, path: Path, data: dict):
        path.write_text(yaml.dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    def list_entries(self, year: int | None = None, strict: bool = False) -> list[dict]:
        entries = []
        for name in self._git.list_committed("vacations/entries"):
            if not name.endswith(".yaml"):
                continue
            raw = self._git.read_committed(f"vacations/entries/{name}")
            if raw is None:
                continue
            e = load_entry(self._git, f"vacations/entries/{name}", raw, strict)
            if not e:
                continue
            if year and not in_year(e, year):
                continue
            entries.append(e)
        return sorted(entries, key=lambda e: str(e.get("start_date") or ""))

    def get_entry(self, entry_id: str) -> dict | None:
        raw = self._git.read_committed(f"vacations/entries/{entry_id}.yaml")
        if raw is None:
            return None
        return load_entry(self._git, f"vacations/entries/{entry_id}.yaml", raw, strict=True)

    def create_entry(self, data: dict) -> dict:
        start, end = date_range(data.get("start_date"), data.get("end_date"))
        entry = {
            "id": _new_id(),
            "start_date": start,
            "end_date": end,
            "status": one_of(data.get("status") or "planned", VALID_STATUS, "Status"),
            "note": data.get("note", ""),
            "created": date.today().isoformat(),
        }
        with self._git.write_lock():
            self._git._pull()
            self._ensure_dirs()
            self._write_yaml(self._entries_dir / f"{entry['id']}.yaml", entry)
            self._git._commit_and_push(f"vacations: add {entry['start_date']} – {entry['end_date']}")
        return entry

    def update_entry(self, entry_id: str, data: dict) -> dict | None:
        with self._git.write_lock():
            self._git._pull()
            entry = self.get_entry(entry_id)
            if not entry:
                return None
            start, end = date_range(
                data.get("start_date", entry.get("start_date")), data.get("end_date", entry.get("end_date"))
            )
            entry.update({"start_date": start, "end_date": end, "note": data.get("note", entry.get("note", ""))})
            self._ensure_dirs()
            self._write_yaml(self._entries_dir / f"{entry_id}.yaml", entry)
            self._git._commit_and_push(f"vacations: update {entry['start_date']} – {entry['end_date']}")
        return entry

    def update_status(self, entry_id: str, status: str) -> dict | None:
        one_of(status, VALID_STATUS, "Status")
        with self._git.write_lock():
            self._git._pull()
            entry = self.get_entry(entry_id)
            if not entry:
                return None
            entry["status"] = status
            self._ensure_dirs()
            self._write_yaml(self._entries_dir / f"{entry_id}.yaml", entry)
            self._git._commit_and_push(f"vacations: {status} {entry.get('start_date')} – {entry.get('end_date')}")
        return entry

    def delete_entry(self, entry_id: str) -> bool:
        with self._git.write_lock():
            self._git._pull()
            entry = self.get_entry(entry_id)
            if entry is None:
                return False
            path = self._entries_dir / f"{entry_id}.yaml"
            if not path.exists():
                return False
            label = f"{entry.get('start_date')} – {entry.get('end_date')}"
            path.unlink()
            self._git._commit_and_push(f"vacations: delete {label}")
        return True

    def get_account(self, year: int, total_days: float, state: str, entries: list[dict] | None = None) -> dict:
        """Calculate vacation account for a given year. Pass entries to use pre-merged multi-repo data.

        Each entry gets `work_days` (its full length) and `work_days_in_year`;
        the account sums the latter, see count_work_days_in_year().
        """
        from modules.vacations.holidays_helper import count_work_days, count_work_days_in_year

        if entries is None:
            entries = self.list_entries(year)
        for e in entries:
            try:
                # Without an end date it counts as one day, as in in_year().
                start, end = e["start_date"], e.get("end_date") or e["start_date"]
                e["work_days_in_year"] = count_work_days_in_year(start, end, year, state)
                e["work_days"] = count_work_days(start, end, state)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Vacation %s not counted in the account, unreadable date: %s", e.get("id"), exc)
                e["work_days"] = e["work_days_in_year"] = None
        approved = [e for e in entries if e.get("status") in ("approved", "documented")]
        planned = [e for e in entries if e.get("status") in ("planned", "requested")]
        used = sum(e["work_days_in_year"] or 0 for e in approved)
        planned_days = sum(e["work_days_in_year"] or 0 for e in planned)
        remaining = total_days - used
        return {
            "year": year,
            "total_days": total_days,
            "used_days": used,
            "planned_days": planned_days,
            "remaining_days": remaining,
            "remaining_after_planned": remaining - planned_days,
            "entries": entries,
        }
