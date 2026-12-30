"""Every write to a repo must sit inside that repo's write lock.

A missing lock is invisible: the code works, the tests pass, and only two
concurrent requests lose an update. So the guarantee is checked statically over
the whole source tree rather than per call site — the first version of the
lock rollout missed six delete paths exactly because they commit in one method
and pull in another.
"""

import ast
import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if not APP_DIR.is_dir():
    APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

WRITE_CALLS = ("_pull", "_commit_and_push")


def _locked_ranges(tree: ast.AST) -> list[tuple[int, int]]:
    ranges = []
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            items = " ".join(ast.unparse(item.context_expr) for item in node.items)
            if "write_lock()" in items:
                ranges.append((node.lineno, node.end_lineno))
    return ranges


def _unlocked_writes(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    ranges = _locked_ranges(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in WRITE_CALLS and not any(a <= node.lineno <= b for a, b in ranges):
                found.append(f"{path.name}:{node.lineno} {node.func.attr}()")
    return found


# storage.py defines the primitives themselves, yaml_dir_storage._delete pulls
# on behalf of a caller that holds the lock, and favorites._save documents the
# same contract in its docstring.
EXEMPT = {"core/storage.py", "core/yaml_dir_storage.py", "core/favorites.py"}


def _source_files() -> list[Path]:
    """Application sources only — the tests build their own fakes."""
    return sorted(
        p
        for p in APP_DIR.rglob("*.py")
        if "tests" not in p.parts and "_commit_and_push" in p.read_text(encoding="utf-8")
    )


def test_source_files_were_found():
    """A broken path would make every other test in here vacuously pass."""
    assert len(_source_files()) > 5


@pytest.mark.parametrize("path", _source_files(), ids=lambda p: os.path.join(p.parent.name, p.name))
def test_no_write_outside_the_lock(path):
    if path.relative_to(APP_DIR).as_posix() in EXEMPT:
        pytest.skip(f"{path.name} defines or delegates the primitives themselves")
    unlocked = _unlocked_writes(path)
    assert unlocked == [], "write outside write_lock(): " + ", ".join(unlocked)


READ_CALLS = (
    "read_committed",
    "get_task",
    "get_note",
    "get_entry",
    "get_link",
    "get_template",
    "get_snippet",
    "get_runbook",
)


def _reads_before_the_lock(path: Path) -> list[str]:
    """Functions that read an entry first and take the lock afterwards."""
    found = []
    for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(fn, ast.FunctionDef):
            continue
        locks = _locked_ranges(fn)
        if not locks:
            continue
        first = min(a for a, _ in locks)
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in READ_CALLS and node.lineno < first:
                    found.append(f"{path.name}:{node.lineno} {node.func.attr}() in {fn.name}()")
    return found


@pytest.mark.parametrize("path", _source_files(), ids=lambda p: os.path.join(p.parent.name, p.name))
def test_no_read_before_the_lock(path):
    """Read, wait for the lock, write the whole entry back: whatever another request
    or device changed in between was undone. Read after lock and pull instead."""
    early = _reads_before_the_lock(path)
    assert early == [], "read before write_lock(): " + ", ".join(early)


def test_no_read_before_the_pull():
    """What was read before the pull is written back over what the pull brought."""
    early = []
    for path in _source_files():
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, ast.FunctionDef):
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
            pulls = [c.lineno for c in calls if c.func.attr == "_pull"]
            reads = [c for c in calls if c.func.attr in (*READ_CALLS, "_existing_texts")]
            early += [f"{path}:{c.lineno}" for c in reads if pulls and c.lineno < min(pulls)]
    assert early == []


def test_no_write_before_the_pull():
    """_pull() starts the transaction: it discards whatever is not committed."""
    writes = ("_write", "_write_yaml", "_write_task", "write_text", "write_bytes", "unlink", "rename", "rmtree")
    early = []
    for path in _source_files():
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, ast.FunctionDef):
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
            for first, last in _locked_ranges(fn):  # each lock is a transaction of its own
                inside = [c for c in calls if first <= c.lineno <= last]
                pulls = [c.lineno for c in inside if c.func.attr == "_pull"]
                early += [
                    f"{path}:{c.lineno}" for c in inside if pulls and c.func.attr in writes and c.lineno < max(pulls)
                ]
    assert early == []
