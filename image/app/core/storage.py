"""Git-backed storage driver for the knowledge base."""

import hashlib
import logging
import os
import random
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import frontmatter
import yaml

from core.yaml_io import safe_load

from . import cache
from .validation import InvalidEntry, not_blank

logger = logging.getLogger(__name__)

PULL_THROTTLE_SECONDS = int(os.environ.get("PULL_THROTTLE_SECONDS", "300"))

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))

# Files that hold an entry; pictures and attachments are never kept in memory.
_ENTRY_SUFFIXES = (".yaml", ".yml", ".md")


def _load_post(content: bytes, label: str) -> frontmatter.Post:
    try:
        return frontmatter.loads(content.decode("utf-8"))
    except (yaml.YAMLError, ValueError) as e:
        raise InvalidEntry(f"The header of {label} is unreadable: {e}") from e


class GitStorageError(Exception):
    pass


def _sanitize_git_error(msg: str) -> str:
    """Strip embedded credentials from git error messages before they reach the client."""
    return re.sub(r"(https?://)[^@\s]*@", r"\1***@", msg)


_NETWORK_ERROR_HINTS = (
    "could not resolve host",
    "connection refused",
    "connection timed out",
    "timed out",
    "network is unreachable",
    "unable to connect",
    "failed to connect",
    "no route to host",
    "connection reset",
    "ssh: connect to host",
    "connection closed",
    "temporary failure in name resolution",
    "errno 111",
    "errno 113",
    "no address associated",
    "broken pipe",
)


def _is_rejected(stderr: str) -> bool:
    """The remote has commits we do not have. A server-side refusal (protected
    branch, hook) also says "rejected", but a rebase cannot help there."""
    lower = stderr.lower()
    if "remote rejected" in lower or "pre-receive" in lower:
        return False
    return any(p in lower for p in ("rejected", "non-fast-forward", "fetch first", "behind"))


def _is_network_error(stderr: str) -> bool:
    lower = stderr.lower()
    return any(hint in lower for hint in _NETWORK_ERROR_HINTS)


# ── History rules ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _HistoryRule:
    """A module that stores one flat file per item under its own prefix.

    Modules whose paths vary (knowledge, tasks, notes, links) are handled by
    GitStorage._HISTORY_SPECIAL instead."""

    prefix: str
    module: str
    category: str
    url: str  # "/eol" or "/runbooks/{id}"
    title: "Callable[[dict, str], str]"
    depth: int = 2
    suffix: str | None = ".yaml"


def _title_from(*keys: str) -> "Callable[[dict, str], str]":
    """First non-empty key wins, the id is the fallback."""

    def pick(data: dict, slug: str) -> str:
        for key in keys:
            value = data.get(key)
            if value:
                return str(value)
        return slug

    return pick


def _title_vacation(data: dict, slug: str) -> str:
    start, end = data.get("start_date", ""), data.get("end_date", "")
    return f"{start} – {end}" if start and end else slug


def _title_motd(data: dict, slug: str) -> str:
    return data.get("text", "")[:60] or slug


def _title_eol(data: dict, slug: str) -> str:
    return f"{data.get('product', '')} {data.get('cycle', '')}".strip() or slug


def _title_stem(data: dict, slug: str) -> str:
    return slug


_HISTORY_RULES: tuple[_HistoryRule, ...] = (
    _HistoryRule("snippets/", "snippets", "Snippets", "/snippets/{id}", _title_from("title")),
    _HistoryRule("vacations/entries/", "vacations", "Vacations", "/vacations", _title_vacation, depth=3),
    # AppointmentStorage writes appointments/entries/ — the flat variant stays
    # for repos that still carry commits from the older layout.
    _HistoryRule(
        "appointments/entries/",
        "appointments",
        "Appointments",
        "/appointments",
        _title_from("title", "subject"),
        depth=3,
    ),
    _HistoryRule("appointments/", "appointments", "Appointments", "/appointments", _title_from("title", "subject")),
    _HistoryRule("runbooks/", "runbooks", "Runbooks", "/runbooks/{id}", _title_from("title")),
    _HistoryRule("mail_templates/", "mail_templates", "Mail Templates", "/mail-templates/{id}", _title_from("name")),
    _HistoryRule(
        "ticket_templates/",
        "ticket_templates",
        "Ticket Templates",
        "/ticket-templates/{id}",
        _title_from("name"),
    ),
    _HistoryRule("motd/", "motd", "MOTD", "/motd", _title_motd),
    _HistoryRule("potd/", "potd", "Picture of the Day", "/potd", _title_stem, suffix=None),
    _HistoryRule("memes/", "memes", "Memes", "/memes", _title_stem, suffix=None),
    _HistoryRule("eol/", "eol", "EOL Tracker", "/eol", _title_eol),
    _HistoryRule("rss/", "rss", "RSS", "/rss", _title_from("name")),
)


def _assert_git_url(url: str) -> None:
    from core.net_guard import UnsafeUrlError, assert_git_url

    try:
        assert_git_url(url)
    except UnsafeUrlError as e:
        raise GitStorageError(str(e)) from e


def _assert_repo(repo_id: str, repo_url: str) -> None:
    """Both come from settings.json, which an import can replace: the id names a
    directory, the URL ends up on a git command line."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(repo_id)):
        raise GitStorageError("Invalid repository id")
    _assert_git_url(repo_url)


_write_locks: dict[str, threading.RLock] = {}


def _write_lock_for(repo_id: str) -> threading.RLock:
    """One lock per clone on disk, not per GitStorage: saving the settings builds
    new instances while a write of the old one may still be running."""
    return _write_locks.setdefault(repo_id, threading.RLock())


# Seconds for one git command that talks to the remote. A clone moves the whole
# repo and may take longer. Without a limit a server that accepts the connection
# and then stays silent blocked the caller for good.
GIT_NET_TIMEOUT = 15
GIT_CLONE_TIMEOUT = 120
# After a failed pull the next one waits this long, or every save would sit
# through the timeout again.
PULL_RETRY_SECONDS = 60


class SyncConflict(GitStorageError):
    """The local commits do not apply on top of the remote ones."""


class RemoteUnreachable(GitStorageError):
    """No answer from the remote. Worth queueing; everything else needs the user."""


class PushRejected(GitStorageError):
    """The remote has commits we do not have yet."""


def _remote_error(stderr: str) -> GitStorageError:
    """Sort git's message once. Only lines git wrote itself count: a hook's text
    ("remote: ...") or a commit subject may well contain "timed out"."""
    own = "\n".join(line for line in stderr.splitlines() if not line.lower().startswith("remote:"))
    message = _sanitize_git_error(f"Git error: {stderr.strip()}")
    if _is_rejected(stderr):
        return PushRejected(message)
    if "remote rejected" not in own.lower() and _is_network_error(own):
        return RemoteUnreachable(message)
    return GitStorageError(message)


class GitStorage:
    """Single-repo git storage driver."""

    def __init__(self, repo_id: str, repo_url: str, settings: dict):
        _assert_repo(repo_id, repo_url)
        self.repo_id = repo_id
        self.repo_url = repo_url
        self.local_path = DATA_DIR / "repos" / repo_id
        self._settings = settings
        self._ssh_key_file: str | None = None
        self._ca_cert_file: str | None = None
        self._askpass_file: str | None = None
        self._gpg_home: str | None = None
        self._gpg_key_id: str | None = None
        self._last_pull: float = 0.0
        self._pull_retry_at: float = 0.0
        self._push_retry_count: int = int(settings.get("push_retry_count", 1))
        self._write_lock = _write_lock_for(repo_id)
        self._setup_credentials()
        with self._write_lock:
            self._ensure_repo()

    def write_lock(self):
        """Serialise one repo's write transaction: pull → change files → commit.

        Without it two writers can interleave between pull and commit and the
        second push takes the first one's file state with it — a lost update.
        Reentrant, so a method holding the lock may call another that takes it.
        Per repo, not global: writing to two repos in parallel is fine.
        """
        return self._write_lock

    # Both notes live in .git/: in the working tree `git add -A` committed the
    # marker, and removing it afterwards made every pull fail.
    @property
    def _pending_push_path(self) -> Path:
        return self.local_path / ".git" / "daily-helper-pending"

    @property
    def _conflict_path(self) -> Path:
        return self.local_path / ".git" / "daily-helper-conflict"

    @property
    def has_pending_push(self) -> bool:
        return self._pending_push_path.exists()

    @property
    def conflict_branches(self) -> list[str]:
        """Branches that hold changes which did not make it into main."""
        try:
            return self._conflict_path.read_text().split()
        except OSError:
            return []

    def dismiss_conflict(self) -> None:
        """Hide the notice; the branches themselves stay."""
        self._conflict_path.unlink(missing_ok=True)

    def _keep_in_branch(self) -> str:
        """Save the current commits in a branch and note it for the banner. Called
        before main is changed, so that a failure here loses nothing."""
        name = base = f"daily-helper-conflict-{time.strftime('%Y%m%d-%H%M%S')}"
        n = 1
        while self._run("git", "rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False).returncode == 0:
            n += 1
            name = f"{base}-{n}"
        self._run("git", "branch", name)
        try:
            with self._conflict_path.open("a") as f:
                f.write(name + "\n")
        except OSError as e:
            raise GitStorageError(f"Conflict note could not be written: {e}") from e
        logger.error("Repo %s: changes conflict with the remote, kept in branch %s", self.repo_id, name)
        return name

    def _publish_branch(self, name: str) -> None:
        """Best effort: on the server the branch survives the loss of this clone."""
        try:
            self._run("git", "push", "origin", name, timeout=GIT_NET_TIMEOUT)
        except GitStorageError as e:
            logger.warning("Repo %s: branch %s is only stored locally: %s", self.repo_id, name, e)

    def _mark_pending_push(self) -> None:
        try:
            self._pending_push_path.write_text("")
        except Exception as e:
            logger.warning("Failed to mark pending push for repo %s: %s", self.repo_id, e)

    def _clear_pending_push(self) -> None:
        try:
            self._pending_push_path.unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Failed to clear pending push marker for repo %s: %s", self.repo_id, e)

    def retry_pending_push(self) -> bool:
        """Try to push pending local commits to remote. Returns True when clean;
        otherwise `push_error` says why."""
        if not self.has_pending_push:
            return True
        with self._write_lock:
            try:
                try:
                    self._push()
                except PushRejected:
                    # The remote moved on while we were offline. Pushing again would
                    # fail forever, so bring the offline commits on top of it first.
                    self._integrate_offline_commits()
                    self._push()
            except RemoteUnreachable as e:
                self.push_error = ""
                logger.debug("Repo %s still offline: %s", self.repo_id, e)
                return False
            except GitStorageError as e:
                # Being online again does not help here, so say it out loud.
                self.push_error = str(e)
                logger.warning("Offline changes of repo %s cannot be pushed: %s", self.repo_id, e)
                return False
            self.push_error = ""
            self._clear_pending_push()
            cache.invalidate_repo(self.repo_id)
            logger.info("Offline push retry succeeded for repo %s", self.repo_id)
            return True

    push_error: str = ""

    def _push(self) -> None:
        try:
            result = subprocess.run(
                ["git", "push", "origin", "main"],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=GIT_NET_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            raise RemoteUnreachable(f"No answer from the git server within {GIT_NET_TIMEOUT}s") from e
        if result.returncode != 0:
            raise _remote_error(result.stderr or f"git push failed ({result.returncode})")

    def _fetch(self) -> None:
        try:
            result = subprocess.run(
                ["git", "fetch", "origin", "main"],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=GIT_NET_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            raise RemoteUnreachable(f"No answer from the git server within {GIT_NET_TIMEOUT}s") from e
        # An empty repo has no main yet; the first save creates it.
        if result.returncode != 0 and "couldn't find remote ref" not in result.stderr.lower():
            raise _remote_error(result.stderr or f"git fetch failed ({result.returncode})")

    def _rebase_in_progress(self) -> bool:
        git_dir = self.local_path / ".git"
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    # Commits that turn out empty or already present stay as empty commits. If one
    # vanished, "undo the last commit" after a failed push would hit the one before.
    _REBASE = ("git", "rebase", "--reapply-cherry-picks", "--empty=keep", "origin/main")

    def _pull_rebase(self) -> None:
        """Put the local commits on top of origin/main, or leave everything as it was.

        Fetch and rebase are separate: only the network part has a time limit.
        Killing `git pull` left its rebase running on its own. A rebase left half
        done blocks every later write to the repo, also of unrelated files and
        across restarts, so it is always aborted.
        """
        self._fetch()
        self._last_pull = time.monotonic()
        before = self.head()
        known = self._run("git", "rev-parse", "--verify", "-q", "origin/main", check=False).returncode == 0
        if (
            not known
            or self._run("git", "merge-base", "--is-ancestor", "origin/main", "HEAD", check=False).returncode == 0
        ):
            return
        try:
            self._run(*self._REBASE)
        except GitStorageError as e:
            if self._rebase_in_progress():
                self._run("git", "rebase", "--abort")
                raise SyncConflict(str(e)) from e
            raise
        if self.head() != before:
            cache.invalidate_repo(self.repo_id)

    def head(self) -> str:
        """Commit id of main, read from the files of .git: a git process for every
        cached lookup would cost more than the cache saves. "" if there is none."""
        git_dir = Path(self.local_path) / ".git"
        try:
            ref = (git_dir / "HEAD").read_text().strip()
            if not ref.startswith("ref: "):
                return ref
            ref = ref[5:]
            loose = git_dir / ref
            if loose.exists():
                return loose.read_text().strip()
            for line in (git_dir / "packed-refs").read_text().splitlines():
                if line.endswith(" " + ref):
                    return line.split(" ", 1)[0]
        except OSError:
            pass
        return ""

    def _integrate_offline_commits(self) -> None:
        """Rebase the queued offline commits. Those that contradict the remote are
        left out of main; all of them stay available in a branch of their own."""
        try:
            self._pull_rebase()
            return
        except SyncConflict:
            pass
        branch = self._keep_in_branch()
        try:
            result = self._run(*self._REBASE, check=False)
            while result.returncode != 0 and self._rebase_in_progress():
                step = self._run("git", "rev-parse", "REBASE_HEAD", check=False).stdout.strip()
                result = self._run("git", "rebase", "--skip", check=False)
                if self._rebase_in_progress() and step == (
                    self._run("git", "rev-parse", "REBASE_HEAD", check=False).stdout.strip()
                ):
                    break
            if result.returncode != 0:
                raise GitStorageError(_sanitize_git_error(f"Git error: {result.stderr.strip()}"))
        except GitStorageError:
            # main is as before, so the copy is not needed; it would be made anew
            # with every retry.
            if self._rebase_in_progress():
                self._run("git", "rebase", "--abort", check=False)
            self._run("git", "branch", "-D", branch, check=False)
            self._conflict_path.write_text("".join(f"{b}\n" for b in self.conflict_branches if b != branch))
            raise
        cache.invalidate_repo(self.repo_id)
        self._publish_branch(branch)

    def _load_remote_state(self) -> None:
        """After a refused change: show what is on the remote now. Older offline
        commits may be the obstacle, they are dealt with on the way."""
        try:
            if self.has_pending_push:
                self.retry_pending_push()
            else:
                self._pull_rebase()
        except GitStorageError as e:
            logger.warning("Repo %s: remote state not loaded: %s", self.repo_id, e)

    def sync(self) -> None:
        """Exchange commits with the remote now. Raises if that did not work."""
        with self._write_lock:
            self._discard_leftovers()
            if self.has_pending_push and not self.retry_pending_push():
                raise GitStorageError(self.push_error or "Remote not reachable, local changes are still waiting")
            self._pull_rebase()
            self._pull_retry_at = 0.0

    @property
    def knowledge_path(self) -> Path:
        """Knowledge entries live in knowledge/ subdir of the repo."""
        return self.local_path / "knowledge"

    # --- Credential setup ---

    def _setup_credentials(self):
        s = self._settings
        auth_mode = s.get("auth_mode", "none")

        creds_dir = DATA_DIR / "run"
        creds_dir.mkdir(parents=True, exist_ok=True)

        if auth_mode == "ssh" and s.get("ssh_key"):
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pem", mode="w", dir=creds_dir)
            key = s["ssh_key"].strip().replace("\r\n", "\n").replace("\r", "\n")
            if not key.endswith("\n"):
                key += "\n"
            tmp.write(key)
            tmp.flush()
            os.chmod(tmp.name, 0o600)
            self._ssh_key_file = tmp.name

        if s.get("ca_cert"):
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pem", mode="w", dir=creds_dir)
            tmp.write(s["ca_cert"].strip())
            tmp.flush()
            self._ca_cert_file = tmp.name

        if s.get("gpg_key"):
            self._setup_gpg(s["gpg_key"], s.get("gpg_passphrase", ""))

        if auth_mode == "basic" and s.get("basic_password"):
            user = s.get("basic_user", "")
            pwd = s.get("basic_password", "")
            script = (
                "#!/bin/sh\n"
                'case "$1" in\n'
                f"  *sername*) echo {shlex.quote(user)} ;;\n"
                f"  *assword*) echo {shlex.quote(pwd)} ;;\n"
                "esac\n"
            )
            askpass_dir = DATA_DIR / "run"
            askpass_dir.mkdir(parents=True, exist_ok=True)
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".sh", mode="w", dir=askpass_dir)
            tmp.write(script)
            tmp.flush()
            os.chmod(tmp.name, 0o700)
            self._askpass_file = tmp.name

    def _setup_gpg(self, gpg_key: str, passphrase: str):
        """Import GPG key into a per-repo homedir and capture the key ID.

        Sets self._gpg_home and self._gpg_key_id only when the key is fully
        imported and verifiably accessible.  On any failure both stay None so
        commits fall back to unsigned mode instead of crashing.
        """
        # One per instance: the old one is cleaned up after saving the settings, and
        # with a shared directory it took the new one's key along.
        gpg_root = Path("/tmp/daily-helper/gpg")
        gpg_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        gpg_dir = Path(tempfile.mkdtemp(prefix=f"{self.repo_id}-", dir=gpg_root))
        gpg_home = str(gpg_dir)

        # Allow loopback pinentry (no TTY needed)
        (gpg_dir / "gpg-agent.conf").write_text("allow-loopback-pinentry\n")

        env = os.environ.copy()
        env["GNUPGHOME"] = gpg_home

        import_input = gpg_key.strip().encode()
        result = subprocess.run(
            ["gpg", "--batch", "--import"],
            input=import_input,
            capture_output=True,
            env=env,
        )
        if result.returncode != 0:
            logger.warning("GPG import failed for repo %s: %s", self.repo_id, result.stderr.decode())
            return

        # Extract key ID from import output
        key_id: str | None = None
        for line in result.stderr.decode().splitlines():
            if "key " in line and ":" in line:
                # "gpg: key ABCD1234: public key ..."
                parts = line.split("key ")
                if len(parts) > 1:
                    key_id = parts[1].split(":")[0].strip()
                    break

        if not key_id:
            logger.warning("GPG key ID could not be extracted for repo %s", self.repo_id)
            return

        # Verify the secret key is actually accessible (pubring.kbx may be missing
        # if GPG wrote to a different location or the homedir was recreated)
        verify = subprocess.run(
            ["gpg", "--batch", "--list-secret-keys", key_id],
            capture_output=True,
            env=env,
        )
        if verify.returncode != 0:
            logger.warning(
                "GPG key %s not accessible for repo %s after import — signing disabled. %s",
                key_id,
                self.repo_id,
                verify.stderr.decode(),
            )
            return

        # Only commit to signed mode now that the key is confirmed usable
        self._gpg_home = gpg_home
        self._gpg_key_id = key_id

        # Pre-cache passphrase in gpg-agent so signing works non-interactively
        if passphrase:
            subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--pinentry-mode",
                    "loopback",
                    "--passphrase-fd",
                    "0",
                    "--armor",
                    "--sign",
                ],
                input=(passphrase + "\n" + "test").encode(),
                capture_output=True,
                env=env,
            )

    def _build_env(self) -> dict:
        env = os.environ.copy()
        # git writes "k\\303\\274che.md" in quotes for küche.md otherwise, and the entry
        # was missing in every list and search.
        n = int(env.get("GIT_CONFIG_COUNT", "0"))
        env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "core.quotePath"})
        env[f"GIT_CONFIG_VALUE_{n}"] = "false"
        s = self._settings
        cfg = s.get("_global", {})

        # Repo-specific identity takes precedence over global
        name = s.get("git_user_name", "").strip() or cfg.get("git_user_name", "Daily Helper")
        email = s.get("git_user_email", "").strip() or cfg.get("git_user_email", "daily@helper.local")
        env["GIT_AUTHOR_NAME"] = name
        env["GIT_AUTHOR_EMAIL"] = email
        env["GIT_COMMITTER_NAME"] = name
        env["GIT_COMMITTER_EMAIL"] = email

        if self._gpg_home:
            env["GNUPGHOME"] = self._gpg_home

        if s.get("auth_mode") == "ssh" and self._ssh_key_file:
            env["GIT_SSH_COMMAND"] = f"ssh -i {self._ssh_key_file} -o StrictHostKeyChecking=accept-new -o BatchMode=yes"

        if self._ca_cert_file:
            env["GIT_SSL_CAINFO"] = self._ca_cert_file

        if self._askpass_file:
            env["GIT_ASKPASS"] = self._askpass_file
            env["GIT_TERMINAL_PROMPT"] = "0"

        return env

    def _effective_url(self) -> str:
        s = self._settings
        url = self.repo_url
        if s.get("auth_mode") == "pat" and s.get("pat"):
            url = re.sub(r"^(https?://)", rf"\1oauth2:{s['pat']}@", url)
        return url

    # --- Git operations ---

    def _run(self, *args, check=True, timeout=None):
        try:
            result = subprocess.run(
                args,
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise GitStorageError(f"Git command timed out: {' '.join(args)}") from e
        if check and result.returncode != 0:
            raise GitStorageError(_sanitize_git_error(f"Git error: {result.stderr.strip()}"))
        return result

    def _ensure_repo(self):
        if self._is_complete_clone():
            self._repair_clone()
            # Always sync the remote URL so that PAT/credential changes in
            # settings take effect without requiring a full re-clone. Checked: with
            # the old URL still in place, everything went to the previous repo.
            self._run("git", "remote", "set-url", "origin", self._effective_url())
            self._materialise_symlinks()
            # No pull here: this runs whenever the settings are saved, and the
            # background loop pulls right after.
            return
        # Next to the target and renamed when complete: a clone cut off by a restart
        # looked like a finished, empty repo.
        partial = self.local_path.with_name(f".cloning-{self.repo_id}")
        shutil.rmtree(partial, ignore_errors=True)
        partial.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = subprocess.run(
                ["git", "clone", "-c", "core.symlinks=false", "--", self._effective_url(), str(partial)],
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=GIT_CLONE_TIMEOUT,
            )
            if result.returncode != 0:
                raise GitStorageError(_sanitize_git_error(f"Clone failed: {result.stderr.strip()}"))
            shutil.rmtree(self.local_path, ignore_errors=True)
            partial.rename(self.local_path)
        except subprocess.TimeoutExpired as e:
            raise RemoteUnreachable(f"Clone failed: connection timed out after {GIT_CLONE_TIMEOUT}s") from e
        finally:
            shutil.rmtree(partial, ignore_errors=True)
        self._last_pull = time.monotonic()

    def _is_complete_clone(self) -> bool:
        try:
            # `git clone` points HEAD at this name until it is done.
            return ".invalid" not in (self.local_path / ".git" / "HEAD").read_text()
        except OSError:
            return False

    def _repair_clone(self):
        """Undo what a crash or an older version may have left behind. We hold the
        write lock, and nobody else works in this clone."""
        git_dir = self.local_path / ".git"
        for lock in [*git_dir.glob("*.lock"), *(git_dir / "refs").rglob("*.lock")]:
            logger.warning("Repo %s: removing stale %s", self.repo_id, lock.relative_to(git_dir))
            lock.unlink(missing_ok=True)
        if self._rebase_in_progress():
            logger.warning("Repo %s: aborting a rebase that was left half done", self.repo_id)
            self._run("git", "rebase", "--abort")
        ahead = self._run("git", "rev-list", "--count", "origin/main..HEAD", check=False).stdout.strip()
        if ahead not in ("", "0"):
            self._mark_pending_push()
        # This also drops the untracked marker of older versions.
        self._discard_leftovers()

    def _discard_leftovers(self) -> None:
        """Drop what a change left behind that was killed or failed halfway. It would
        go out with the next save, and until then every pull is refused by git. Only
        at the start of a transaction, where the tree has to be clean."""
        left = self._run("git", "status", "--porcelain", check=False).stdout.strip()
        if left:
            logger.error("Repo %s: discarding uncommitted leftovers: %s", self.repo_id, left[:300])
            self._revert_working_tree(undo_commit=False)

    def _materialise_symlinks(self):
        """Replace checked-out symlinks by plain text files that hold the link target.

        Attachments, images and the ZIP export read the working tree. A symlink
        committed to the data repo made them follow it out of the repo, down to
        the key file that protects every stored credential. New clones get the
        setting from `git clone -c`; clones from older versions are fixed here.

        Fails loudly: a repo whose symlinks cannot be listed or replaced counts as
        failed and is retried, it must not look healthy while the hole is open.
        The file is written here, not by `git checkout`: when that failed, the
        missing file went out as a deletion with the next save.
        """
        if self._run("git", "config", "--get", "core.symlinks", check=False).stdout.strip() != "false":
            self._run("git", "config", "core.symlinks", "false")
        # Bytes: a file name that is not UTF-8 is legal in git.
        listed = subprocess.run(["git", "ls-files", "-s", "-z"], cwd=self.local_path, capture_output=True)
        if listed.returncode != 0:
            raise GitStorageError(f"Git error: {listed.stderr.decode(errors='replace').strip()}")
        for line in listed.stdout.split(b"\0"):
            if not line.startswith(b"120000 "):
                continue
            path = self.local_path / os.fsdecode(line.split(b"\t", 1)[1])
            try:
                if path.is_symlink():
                    target = os.fsencode(os.readlink(path))
                    path.unlink()
                    path.write_bytes(target)
                    logger.warning("Repo %s: symlink %r replaced by a text file", self.repo_id, path.name)
            except OSError as e:
                raise GitStorageError(f"Symlink {path.name!r} could not be replaced: {e}") from e

    def _pull(self):
        """Fetch foreign commits before a write and from the background loop.

        Throttled and best effort: a write that misses them is caught by the
        rejected push. Reading never talks to the remote, so a page cannot hang
        on the git server; the background loop calls this for every repo.
        """
        self._discard_leftovers()
        now = time.monotonic()
        if now - self._last_pull < PULL_THROTTLE_SECONDS or now < self._pull_retry_at:
            return
        try:
            self._pull_rebase()
        except SyncConflict:
            # Offline commits contradict the remote; retry_pending_push() sorts it out.
            self._pull_retry_at = time.monotonic() + PULL_RETRY_SECONDS
        except GitStorageError as e:
            self._pull_retry_at = time.monotonic() + PULL_RETRY_SECONDS
            logger.warning("Pull failed for repo %s: %s", self.repo_id, e)

    def pull_in_background(self) -> None:
        with self._write_lock:
            self._pull()

    def read_committed(self, path: str) -> bytes | None:
        """Read a file from HEAD — never touches the working tree.

        Uses HEAD (not origin/main) so it agrees with list_committed()/
        list_committed_recursive(): a file just committed locally (but not
        yet pushed) must be readable, or callers pairing "list" with "read"
        would see it in the listing and then get None back for it.
        """
        # `git ls-tree` resolves these, `git show` did not: an id like "../notes/x"
        # would reach into another module.
        if {"", ".", ".."} & set(path.split("/")):
            return None
        head = self.head()
        directory, _, name = path.rpartition("/")
        if head and name.endswith(_ENTRY_SUFFIXES):
            files = self._entry_files(head, directory)
            if files is not None:
                if name not in files:
                    return None
                content = files[name][1]
                if content is not None:
                    return content
        path_hash = hashlib.sha1(path.encode()).hexdigest()[:20]
        cache_key = f"file:{self.repo_id}:{head[:12]}:{path_hash}"
        # The commit id is part of every key: an entry that could not be cleared (cache
        # away for a moment) or was filled during a pull is simply never asked for
        # again. A stale one was written back whole by the next edit.
        cached = cache.get(cache_key)
        if cached is not None:
            return cached.encode() if isinstance(cached, str) else None

        result = subprocess.run(
            ["git", "show", f"{head or 'HEAD'}:{path}"],
            cwd=self.local_path,
            capture_output=True,
            env=self._build_env(),
        )
        if result.returncode != 0:
            return None
        content = result.stdout
        # Only cache text files up to 256 KB to avoid Redis memory bloat
        if len(content) < 256 * 1024:
            try:
                cache.set(cache_key, content.decode("utf-8"), ttl=600)
            except (UnicodeDecodeError, AttributeError):
                pass  # binary file — skip caching
        return content

    def _entry_files(self, head: str, directory: str) -> dict[str, tuple[str, bytes | None]] | None:
        """The entry files directly in *directory* as {name: (object id, content)}.

        A list of 500 tasks used to start 500 git processes. All files of a folder
        are read with two of them and kept in memory for this commit; after a save
        only files with a new object id are read again. The content is None for a
        file too large to keep. None if git fails, the caller then asks for the one file.
        """
        # setdefault: the tests build stores without __init__.
        folders = self.__dict__.setdefault("_folders", {})
        with self.__dict__.setdefault("_folders_lock", threading.Lock()):
            known_head, known = folders.get(directory, ("", {}))
            if known_head == head:
                return known
            files = self._read_folder(head, directory, dict(known.values()))
            if files is not None:
                folders[directory] = (head, files)
            return files

    def _read_folder(self, head: str, directory: str, known: dict[str, bytes | None]):
        def git(*args: str, stdin: bytes | None = None) -> bytes | None:
            r = subprocess.run(
                ["git", *args], cwd=self.local_path, capture_output=True, env=self._build_env(), input=stdin
            )
            if r.returncode != 0:
                logger.warning(
                    "Repo %s: git %s failed for %s/, reading its files one by one: %s",
                    self.repo_id,
                    args[0],
                    directory,
                    r.stderr.decode("utf-8", "replace").strip()[:300],
                )
                return None
            return r.stdout

        listing = git("ls-tree", "-l", "-z", head, *([f"{directory}/"] if directory else []))
        if listing is None:
            return None
        files: dict[str, tuple[str, bytes | None]] = {}
        wanted: dict[str, None] = {}  # ordered, each object once
        for line in listing.split(b"\0"):
            meta, _, raw_path = line.partition(b"\t")
            name = raw_path.decode("utf-8", "surrogateescape").rpartition("/")[2]
            if not name.endswith(_ENTRY_SUFFIXES):
                continue
            _mode, kind, oid, size = meta.decode().split()
            if kind != "blob":
                continue
            files[name] = (oid, known.get(oid))
            if not size.isdigit():  # "BAD": the object is damaged, the other files are not
                logger.error("Repo %s: git object %s of %s/%s is damaged", self.repo_id, oid, directory, name)
            elif oid not in known and int(size) < 256 * 1024:
                wanted[oid] = None
        if not wanted:
            return files
        out = git("cat-file", "--batch", stdin="".join(f"{oid}\n" for oid in wanted).encode())
        if out is None:
            return None
        contents: dict[str, bytes] = {}
        pos = 0
        for oid in wanted:  # "<id> blob <size>\n<content>\n", in the order asked for
            end = out.index(b"\n", pos)
            header = out[pos:end].split()
            if len(header) != 3 or header[0].decode() != oid:
                return None
            start, pos = end + 1, end + 1 + int(header[2]) + 1
            contents[oid] = out[start : pos - 1]
        return {name: (oid, contents.get(oid, content)) for name, (oid, content) in files.items()}

    def list_committed(self, directory: str) -> list[str]:
        """List filenames directly in directory/ from HEAD (non-recursive)."""
        head = self.head()
        cache_key = f"ls:{self.repo_id}:{head[:12]}:{directory}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        result = subprocess.run(
            ["git", "ls-tree", "--name-only", head or "HEAD", f"{directory}/"],
            cwd=self.local_path,
            capture_output=True,
            text=True,
            env=self._build_env(),
        )
        if result.returncode != 0:
            cache.set(cache_key, [], ttl=600)
            return []
        prefix = directory.rstrip("/") + "/"
        names = []
        for line in result.stdout.splitlines():
            name = line.strip()
            if not name:
                continue
            # git ls-tree returns full paths (e.g. "notes/file.yaml"); strip prefix
            if name.startswith(prefix):
                name = name[len(prefix) :]
            names.append(name)
        cache.set(cache_key, names, ttl=600)
        return names

    def list_committed_recursive(self, directory: str) -> list[str]:
        """List all file paths under directory/ recursively from HEAD."""
        head = self.head()
        cache_key = f"ls:{self.repo_id}:{head[:12]}:r:{directory}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        result = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", head or "HEAD", f"{directory}/"],
            cwd=self.local_path,
            capture_output=True,
            text=True,
            env=self._build_env(),
        )
        if result.returncode != 0:
            cache.set(cache_key, [], ttl=600)
            return []
        names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        cache.set(cache_key, names, ttl=600)
        return names

    def _revert_working_tree(self, undo_commit: bool = True):
        """Discard all staged and unstaged changes, remove untracked files.

        Called after a failed push (undo_commit=True, to drop the local-only
        commit that couldn't be pushed) or after a failed commit itself
        (undo_commit=False — no commit exists yet, so `reset HEAD~1` would
        wrongly discard the previous, already-pushed commit instead).
        """
        env = self._build_env()
        cmds = [
            ["git", "restore", "--staged", "."],  # unstage
            ["git", "restore", "."],  # discard working-tree changes
            ["git", "clean", "-fd"],  # remove untracked files/dirs
        ]
        if undo_commit:
            cmds.insert(0, ["git", "reset", "--soft", "HEAD~1"])  # undo commit
        for cmd in cmds:
            subprocess.run(cmd, cwd=self.local_path, capture_output=True, env=env)

    def _commit_and_push(self, message: str, force: Iterable[str] = ()):
        """Commit everything in the working tree and push it.

        *force*: new files (relative to the repo) that belong to the entry even if
        the repo's .gitignore names them. `add -A` leaves those out without a word,
        so the app showed them and the repo never had them.
        """
        force = list(force)
        try:
            self._commit_and_push_all(message, force)
        except Exception:
            # The rollback's `git clean` spares ignored files.
            for rel in force:
                if self._run("git", "cat-file", "-e", f"HEAD:{rel}", check=False).returncode != 0:
                    (Path(self.local_path) / rel).unlink(missing_ok=True)
            raise

    def _commit_and_push_all(self, message: str, force: list[str]):
        # ── Commit phase — revert on any failure ────────────────────────────
        try:
            self._run("git", "add", "-A")
            if force:
                self._run("git", "add", "-f", "--", *force)
            result = self._run("git", "diff", "--cached", "--quiet", check=False)
            if result.returncode == 0:
                return
            if self._gpg_key_id and self._gpg_home:
                try:
                    self._run("git", "commit", "-m", message, f"--gpg-sign={self._gpg_key_id}")
                except GitStorageError as exc:
                    if "gpg" in str(exc).lower() or "sign" in str(exc).lower():
                        logger.warning("GPG signing failed for repo %s, falling back: %s", self.repo_id, exc)
                        self._gpg_key_id = None
                        self._gpg_home = None
                        self._run("git", "commit", "-m", message)
                    else:
                        raise
            else:
                self._run("git", "commit", "-m", message)
        except Exception:
            self._revert_working_tree(undo_commit=False)
            raise

        # Invalidate cache immediately after commit so HEAD-based reads reflect new state
        cache.invalidate_repo(self.repo_id)

        # ── Push phase — network errors queue locally, others revert+raise ──
        attempt = 0
        while True:
            try:
                self._push()
                break
            except RemoteUnreachable as e:
                self._mark_pending_push()
                logger.warning("Push failed (network) for repo %s — queued for retry: %s", self.repo_id, e)
                return
            except PushRejected:
                if attempt >= self._push_retry_count:
                    self._revert_working_tree()
                    raise GitStorageError(
                        "Push rejected: the remote has new commits not yet in your local copy. "
                        "Another client keeps pushing changes — please try again."
                    ) from None
            except GitStorageError:
                self._revert_working_tree()
                raise
            if attempt > 0:
                time.sleep(random.uniform(0.5, 2.0))
            attempt += 1
            try:
                self._pull_rebase()
            except RemoteUnreachable:
                self._mark_pending_push()
                return
            except SyncConflict:
                try:
                    branch = self._keep_in_branch()
                except GitStorageError:
                    # The commit stays in main. Without the mark nothing would ever
                    # sort it out, and every later save failed because of it.
                    self._mark_pending_push()
                    raise
                self._revert_working_tree()
                self._load_remote_state()
                self._publish_branch(branch)
                raise GitStorageError(
                    "Not saved: the same entry was changed on the remote in the meantime. The current version "
                    f"is loaded now, yours is kept in the git branch {branch} — please apply your change again."
                ) from None
            except GitStorageError:
                self._revert_working_tree()
                raise
        cache.invalidate_repo(self.repo_id)
        self._clear_pending_push()

    def test_connection(self) -> dict:
        _assert_git_url(self.repo_url)
        s = self._settings
        sanitized_url = re.sub(r"(https?://)[^@\s]*@", r"\1***@", self._effective_url())
        info: dict = {
            "ok": False,
            "read_ok": False,
            "write_ok": False,
            "write_tested": False,
            "output": "",
            "write_output": "",
            "effective_url": sanitized_url,
            "auth_mode": s.get("auth_mode", "none"),
            "pat_present": bool(s.get("pat", "").strip()),
            "ca_cert_present": bool(s.get("ca_cert", "").strip()),
            "ssh_key_present": bool(s.get("ssh_key", "").strip()),
            "platform": s.get("platform", "gitea"),
        }

        # ── Read test: ls-remote ──
        try:
            result = subprocess.run(
                ["git", "ls-remote", "--heads", "--", self._effective_url()],
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=15,
            )
            info["read_ok"] = result.returncode == 0
            raw = result.stdout.strip() or result.stderr.strip() or "(no output)"
            info["output"] = _sanitize_git_error(raw)
        except subprocess.TimeoutExpired:
            info["output"] = "Timeout — repository unreachable after 15s."
            info["ok"] = False
            return info
        except Exception as e:
            info["output"] = str(e)
            return info

        if not info["read_ok"]:
            info["ok"] = False
            return info

        # ── Write test: temp branch commit + push + delete ──
        info["write_tested"] = True
        test_branch = "daily-helper/write-test"
        try:
            self._ensure_repo()

            # Start from current HEAD, create temp branch
            self._run("git", "fetch", "origin", timeout=GIT_NET_TIMEOUT)
            self._run("git", "checkout", "-B", test_branch, "origin/main")

            # Write a marker file, commit, push
            marker = self.local_path / ".daily-helper-write-test"
            marker.write_text(f"write test {datetime.now(UTC).isoformat()}\n")
            self._run("git", "add", str(marker))
            self._run("git", "commit", "-m", "chore: daily-helper write test (auto-removed)")
            push = subprocess.run(
                ["git", "push", "origin", test_branch],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=30,
            )
            if push.returncode != 0:
                info["write_ok"] = False
                info["write_output"] = _sanitize_git_error(push.stderr.strip() or "Push failed")
            else:
                info["write_ok"] = True
                info["write_output"] = "Test commit pushed and removed successfully."
                # Delete remote branch
                del_result = subprocess.run(
                    ["git", "push", "origin", "--delete", test_branch],
                    cwd=self.local_path,
                    capture_output=True,
                    text=True,
                    env=self._build_env(),
                    timeout=15,
                )
                if del_result.returncode != 0:
                    info["write_output"] += (
                        f" (remote branch cleanup failed: {_sanitize_git_error(del_result.stderr.strip())})"
                    )
        except Exception as exc:
            info["write_ok"] = False
            info["write_output"] = _sanitize_git_error(str(exc))
        finally:
            # Always return to main branch and clean up locally
            try:
                subprocess.run(
                    ["git", "checkout", "main"],
                    cwd=self.local_path,
                    capture_output=True,
                    env=self._build_env(),
                )
                subprocess.run(
                    ["git", "branch", "-D", test_branch],
                    cwd=self.local_path,
                    capture_output=True,
                    env=self._build_env(),
                )
                marker = self.local_path / ".daily-helper-write-test"
                if marker.exists():
                    marker.unlink()
            except Exception:
                pass

        info["ok"] = info["read_ok"] and info["write_ok"]
        return info

    # --- Helpers ---

    def _slug(self, title: str) -> str:
        slug = title.lower().strip()
        slug = re.sub(r"[^\w\s-]", "", slug)
        slug = re.sub(r"[\s_-]+", "-", slug)
        return slug.strip("-") or "entry"

    @staticmethod
    def _reject_traversal(value: str, label: str) -> None:
        """Reject path traversal / absolute paths in a single path component.

        Used at the storage layer itself (not just in router-side helpers
        like knowledge/router.py's _safe_filename) so a caller can never
        turn a category/slug/filename into an escape from the repo dir.
        """
        stripped = value.strip() if value else ""
        if not stripped:
            raise GitStorageError(f"{label} must not be empty.")
        if stripped in (".", ".."):
            raise GitStorageError(f"Invalid {label.lower()}: {value!r}")
        parts = Path(stripped).parts
        if any(p in (".", "..", "/") or p.startswith("/") for p in parts):
            raise GitStorageError(f"Invalid {label.lower()}: {value!r}")
        # Exactly one component: a value like "sub/name" contains no traversal
        # but is still not the single component this function promises, and
        # would silently create a subdirectory at the call site.
        if len(parts) != 1:
            raise GitStorageError(f"Invalid {label.lower()}: {value!r}")

    @classmethod
    def _validate_category(cls, category: str) -> None:
        """Reject path traversal and absolute paths in category names."""
        cls._reject_traversal(category, "Category")

    def _entry_dict_from_git(self, git_path: str, content: bytes) -> dict:
        """Build an entry dict from a git object (never reads from working tree)."""
        post = frontmatter.loads(content.decode("utf-8"))
        parts = git_path.split("/")  # knowledge/{category}/{slug}.md
        category = parts[1] if len(parts) >= 3 else ""
        slug = parts[-1].replace(".md", "")
        rel_path = "/".join(parts[1:])
        return {
            "repo_id": self.repo_id,
            "title": post.get("title", slug),
            "category": post.get("category", category),
            "created": post.get("created", ""),
            "slug": slug,
            "path": rel_path,
            "excerpt": post.content[:200].strip(),
            "pinned": bool(post.get("pinned", False)),
        }

    # --- Public API ---

    def get_categories(self) -> list[str]:
        key = f"kb:{self.repo_id}:{self.head()[:12]}:categories"
        cached = cache.get(key)
        if cached is not None:
            return cached
        result = subprocess.run(
            ["git", "ls-tree", "--name-only", "-d", "HEAD", "knowledge/"],
            cwd=self.local_path,
            capture_output=True,
            text=True,
            env=self._build_env(),
        )
        prefix = "knowledge/"
        dirs = (
            sorted(
                line.strip()[len(prefix) :] if line.strip().startswith(prefix) else line.strip()
                for line in result.stdout.splitlines()
                if line.strip() and not line.strip().startswith(".")
            )
            if result.returncode == 0
            else []
        )
        cache.set(key, dirs)
        return dirs

    def get_entries(self, category: str | None = None) -> list[dict]:
        key = f"kb:{self.repo_id}:{self.head()[:12]}:entries:{category or '*'}"
        cached = cache.get(key)
        if cached is not None:
            return cached
        git_dir = f"knowledge/{category}" if category else "knowledge"
        paths = self.list_committed_recursive(git_dir)
        entries = []
        for git_path in sorted(paths):
            if not git_path.endswith(".md"):
                continue
            content = self.read_committed(git_path)
            if content is None:
                continue
            try:
                entries.append(self._entry_dict_from_git(git_path, content))
            except Exception as exc:
                # The entry is left out of the list; without the log it would
                # simply be gone from the UI with no hint where to look.
                logger.warning("Skipping unreadable knowledge entry %s in %s: %s", git_path, self.repo_id, exc)
                continue
        cache.set(key, entries)
        return entries

    def get_entry(self, category: str, slug: str) -> dict | None:
        self._reject_traversal(category, "Category")
        self._reject_traversal(slug, "Slug")
        git_path = f"knowledge/{category}/{slug}.md"
        content = self.read_committed(git_path)
        if content is None:
            return None
        post = _load_post(content, git_path)
        return {
            "repo_id": self.repo_id,
            "title": post.get("title", slug),
            "category": post.get("category", category),
            "created": post.get("created", ""),
            "slug": slug,
            "content": post.content,
            "pinned": bool(post.get("pinned", False)),
            "attachments": self.list_attachments(category, slug),
        }

    # ── History ────────────────────────────────────────────────────────────────

    def _slug_to_title(self, slug: str) -> str:
        return slug.replace("-", " ").replace("_", " ").title()

    def _history_read_yaml(self, path: str, deleted: bool) -> dict:
        if deleted:
            return {}
        content = self.read_committed(path)
        if not content:
            return {}
        try:
            return safe_load(content.decode("utf-8")) or {}
        except Exception:
            return {}

    def _history_read_md_title(self, path: str, fallback: str, deleted: bool) -> str:
        if deleted:
            return fallback
        content = self.read_committed(path)
        if content:
            try:
                return frontmatter.loads(content.decode("utf-8")).get("title", fallback)
            except Exception:
                pass
        return fallback

    def _history_change(
        self, action: str, path: str, module: str, category: str, slug: str, title: str, url: str, **extra
    ) -> dict:
        return {
            "action": action,
            "path": path,
            "module": module,
            "category": category,
            "slug": slug,
            "repo_id": self.repo_id,
            "title": title,
            "deleted": action == "D",
            "url": url,
            **extra,
        }

    # ── History: modules whose paths need their own rules ──────────────────────

    def _history_knowledge(self, path: str, parts: list[str], action: str) -> "dict | None":
        """knowledge/{category}/{slug}.md — the only Markdown module, and the
        only one whose category is part of the path rather than fixed."""
        if not (path.endswith(".md") and len(parts) == 3):
            return None
        category, slug = parts[1], parts[2][:-3]
        title = self._history_read_md_title(path, self._slug_to_title(slug), action == "D")
        return self._history_change(
            action, path, "knowledge", category, slug, title, f"/knowledge/entries/{self.repo_id}/{category}/{slug}"
        )

    def _history_tasks(self, path: str, parts: list[str], action: str) -> "dict | None":
        """tasks/{id}.yaml or tasks/done/{id}.yaml — completing a task moves the
        file, so the commit that removes it can only be titled from the other
        location."""
        if not path.endswith(".yaml"):
            return None
        if len(parts) == 2:
            task_id = parts[1][:-5]
        elif len(parts) == 3 and parts[1] == "done":
            task_id = parts[2][:-5]
        else:
            return None
        data = self._history_read_yaml(path, action == "D")
        if not data:
            alt = f"tasks/done/{task_id}.yaml" if len(parts) == 2 else f"tasks/{task_id}.yaml"
            data = self._history_read_yaml(alt, False)
        return self._history_change(
            action, path, "tasks", "Tasks", task_id, data.get("title") or task_id, f"/tasks/{task_id}/edit"
        )

    def _history_notes(self, path: str, parts: list[str], action: str) -> "dict | None":
        """notes/{id}.yaml or notes/archive/{id}.yaml — an archived note has no
        detail page of its own."""
        if not path.endswith(".yaml"):
            return None
        if len(parts) == 2:
            note_id = parts[1][:-5]
            url = f"/notes/{note_id}"
        elif len(parts) == 3 and parts[1] == "archive":
            note_id = parts[2][:-5]
            url = "/notes/archive"
        else:
            return None
        data = self._history_read_yaml(path, action == "D")
        return self._history_change(action, path, "notes", "Notes", note_id, data.get("subject") or note_id, url)

    def _history_links(self, path: str, parts: list[str], action: str) -> "dict | None":
        """links/{id}.yaml or links/{section}/{id}.yaml — links moved between
        flat and sectioned layouts, so both spellings still occur in history."""
        if not path.endswith(".yaml"):
            return None
        if len(parts) == 2:
            link_id, section = parts[1][:-5], ""
        elif len(parts) == 3:
            link_id, section = parts[2][:-5], parts[1]
        else:
            return None
        data = self._history_read_yaml(path, action == "D")
        if not data and action != "D":
            for alt in (f"links/default/{link_id}.yaml", f"links/{link_id}.yaml"):
                if alt == path:
                    continue
                alt_data = self._history_read_yaml(alt, False)
                if alt_data:
                    data = alt_data
                    section = alt.split("/")[1] if alt.count("/") == 2 else ""
                    break
        title = data.get("title") or data.get("url") or link_id
        edit_url = f"/links/{link_id}/edit" + (f"?section={section}" if section else "")
        return self._history_change(
            action, path, "links", "Links", link_id, title, "/links" if action == "D" else edit_url
        )

    _HISTORY_SPECIAL = {
        "knowledge": _history_knowledge,
        "tasks": _history_tasks,
        "notes": _history_notes,
        "links": _history_links,
    }

    def _parse_history_path(self, path: str, action: str) -> "dict | None":
        """Parse a changed file path into a history change dict, or None to skip.

        A path that matches no rule drops out of the history silently, so every
        module that writes to the repo needs an entry either in _HISTORY_SPECIAL
        or in _HISTORY_RULES (see test_history_rules.py)."""
        parts = path.split("/")
        special = self._HISTORY_SPECIAL.get(parts[0])
        if special is not None:
            return special(self, path, parts, action)

        for rule in _HISTORY_RULES:
            if not path.startswith(rule.prefix) or len(parts) != rule.depth:
                continue
            if rule.suffix and not path.endswith(rule.suffix):
                continue
            # removesuffix, not rsplit: an id containing a dot would otherwise
            # be truncated. Media files have no fixed suffix and keep rsplit.
            slug = parts[-1].removesuffix(rule.suffix) if rule.suffix else parts[-1].rsplit(".", 1)[0]
            data = self._history_read_yaml(path, action == "D") if rule.suffix == ".yaml" else {}
            return self._history_change(
                action,
                path,
                rule.module,
                rule.category,
                slug,
                rule.title(data, slug),
                rule.url.format(id=slug),
            )

        return None  # unknown / internal file — skip

    def get_history(self, since_dt: "datetime | None" = None, limit: int = 200) -> list[dict]:
        """Return commit history for all modules, newest first.
        Each entry: {hash, ts, author, subject, changes: [{action, path, module, category,
        slug, repo_id, title, deleted, url}]}
        """
        args = [
            "git",
            "log",
            "--format=COMMIT|%H|%ct|%an|%s",
            "--name-status",
            "--diff-filter=ADMR",
        ]
        if since_dt:
            args.append(f"--since={int(since_dt.timestamp())}")
        args.append(f"-n{limit * 4}")
        try:
            r = subprocess.run(
                args,
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=15,
            )
        except Exception:
            return []

        results: list[dict] = []
        current: dict | None = None
        for line in r.stdout.splitlines():
            if line.startswith("COMMIT|"):
                if current and current["changes"]:
                    results.append(current)
                    current = None
                    if len(results) >= limit:  # git was asked for more, as some commits have nothing to show
                        break
                parts = line.split("|", 4)
                if len(parts) == 5:
                    current = {
                        "hash": parts[1],
                        "ts": int(parts[2]),
                        "author": parts[3],
                        "subject": parts[4],
                        "changes": [],
                    }
                else:
                    current = None
            elif current and line and "\t" in line:
                # "R100<tab>old<tab>new": completing a task or archiving a note moves
                # the file. It is a change of the entry, shown at its new place.
                action, *paths = line.split("\t")
                path = paths[-1].strip()
                action = "M" if action.startswith("R") else action.strip()
                ch = self._parse_history_path(path, action)
                if ch:
                    current["changes"].append(ch)
        if current and current["changes"]:
            results.append(current)
        return results[:limit]

    def get_file_history(self, path: str, limit: int = 30) -> list[dict]:
        """Return commit history for a single file path (git log --follow).
        Each entry: {sha, date (datetime), author, message}
        """
        try:
            r = subprocess.run(
                [
                    "git",
                    "log",
                    "--follow",
                    "--format=COMMIT|%H|%ct|%an|%s",
                    f"-n{limit}",
                    "--",
                    path,
                ],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=10,
            )
        except Exception:
            return []
        entries = []
        for line in r.stdout.splitlines():
            if not line.startswith("COMMIT|"):
                continue
            parts = line.split("|", 4)
            if len(parts) == 5:
                entries.append(
                    {
                        "sha": parts[1],
                        "date": datetime.fromtimestamp(int(parts[2])),
                        "author": parts[3],
                        "message": parts[4],
                    }
                )
        return entries

    def get_file_diff(self, sha: str, path: str) -> str:
        """Return unified diff for a specific commit and file path."""
        # Basic SHA validation to prevent injection
        if not sha or not all(c in "0123456789abcdefABCDEF" for c in sha):
            return ""
        try:
            r = subprocess.run(
                ["git", "show", "--unified=3", f"{sha}", "--", path],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=10,
            )
        except Exception:
            return ""
        return r.stdout if r.returncode == 0 else ""

    def get_recent_activity(self, limit: int = 10) -> dict:
        """Return last N added and last N modified knowledge entries."""
        history = self.get_history(limit=limit * 6)
        added: list[dict] = []
        modified: list[dict] = []
        seen_added: set[str] = set()
        seen_modified: set[str] = set()
        for commit in history:
            for ch in commit["changes"]:
                key = f"{ch['category']}/{ch['slug']}"
                if ch["action"] == "A" and key not in seen_added:
                    seen_added.add(key)
                    added.append({**ch, "ts": commit["ts"]})
                elif ch["action"] == "M" and key not in seen_modified:
                    seen_modified.add(key)
                    modified.append({**ch, "ts": commit["ts"]})
                if len(added) >= limit and len(modified) >= limit:
                    break
            if len(added) >= limit and len(modified) >= limit:
                break
        return {"added": added[:limit], "modified": modified[:limit]}

    # ── Attachments ────────────────────────────────────────────────────────────

    def _attachment_dir(self, category: str, slug: str) -> Path:
        self._reject_traversal(category, "Category")
        self._reject_traversal(slug, "Slug")
        return self.knowledge_path / category / slug

    def list_attachments(self, category: str, slug: str) -> list[str]:
        att_dir = self._attachment_dir(category, slug)
        if not att_dir.is_dir():
            return []
        return sorted(f.name for f in att_dir.iterdir() if f.is_file())

    def save_attachment(self, category: str, slug: str, filename: str, data: bytes) -> None:
        self._reject_traversal(filename, "Filename")
        with self.write_lock():
            self._pull()
            att_dir = self._attachment_dir(category, slug)
            att_dir.mkdir(parents=True, exist_ok=True)
            (att_dir / filename).write_bytes(data)
            self._commit_and_push(
                f"docs: attach '{filename}' to {category}/{slug}", force=[f"knowledge/{category}/{slug}/{filename}"]
            )
        cache.invalidate_repo(self.repo_id)

    def get_attachment(self, category: str, slug: str, filename: str) -> bytes | None:
        self._reject_traversal(filename, "Filename")
        att_file = self._attachment_dir(category, slug) / filename
        return att_file.read_bytes() if att_file.is_file() else None

    def delete_attachment(self, category: str, slug: str, filename: str) -> bool:
        self._reject_traversal(filename, "Filename")
        with self.write_lock():
            self._pull()
            att_file = self._attachment_dir(category, slug) / filename
            if not att_file.is_file():
                return False
            att_file.unlink()
            att_dir = self._attachment_dir(category, slug)
            if att_dir.is_dir() and not any(att_dir.iterdir()):
                att_dir.rmdir()
            self._commit_and_push(f"docs: remove attachment '{filename}' from {category}/{slug}")
        cache.invalidate_repo(self.repo_id)
        return True

    def save_entry(self, category: str, title: str, content: str) -> dict:
        title = not_blank(title, "Title")
        self._validate_category(category)
        with self.write_lock():
            category_dir = self.knowledge_path / category
            category_dir.mkdir(parents=True, exist_ok=True)

            slug = self._slug(title)
            md_file = category_dir / f"{slug}.md"

            # The free-slug search reads the directory and the write claims it —
            # two concurrent creates with the same title would otherwise pick the
            # same filename and one entry would be lost.
            counter = 1
            # An entry of the same title is another entry, not an update: it used to be
            # replaced without a word.
            while md_file.exists() or (category_dir / md_file.stem).is_dir():
                md_file = category_dir / f"{slug}-{counter}.md"
                counter += 1
            slug = md_file.stem

            post = frontmatter.Post(
                content,
                title=title,
                category=category,
                created=datetime.now().strftime("%Y-%m-%d"),
            )
            md_file.write_text(frontmatter.dumps(post), encoding="utf-8")
            self._commit_and_push(f"docs: add '{title}' in {category}", force=[f"knowledge/{category}/{slug}.md"])
        cache.invalidate_repo(self.repo_id)
        return {"repo_id": self.repo_id, "slug": slug, "category": category}

    def update_entry(self, category: str, slug: str, title: str, content: str) -> dict:
        title = not_blank(title, "Title")
        self._validate_category(category)
        with self.write_lock():
            self._pull()
            md_file = self.knowledge_path / category / f"{slug}.md"
            if not md_file.exists():
                raise GitStorageError(f"Entry not found: {category}/{slug}")
            # Changed in place, so that fields of other tools (tags, author) survive.
            post = _load_post(md_file.read_bytes(), f"{category}/{slug}")
            post.content = content
            post["title"], post["category"] = title, category
            post.metadata.setdefault("created", datetime.now().strftime("%Y-%m-%d"))
            md_file.write_text(frontmatter.dumps(post), encoding="utf-8")
            self._commit_and_push(f"docs: update '{title}' in {category}")
        cache.invalidate_repo(self.repo_id)
        return {"repo_id": self.repo_id, "slug": slug, "category": category}

    def search(self, query: str) -> list[dict]:
        if not query.strip():
            return []
        key = f"kb:{self.repo_id}:{self.head()[:12]}:search:{query.lower()}"
        cached = cache.get(key)
        if cached is not None:
            return cached
        query_lower = query.lower()
        paths = self.list_committed_recursive("knowledge")
        results = []
        for git_path in sorted(paths):
            if not git_path.endswith(".md"):
                continue
            content = self.read_committed(git_path)
            if content is None:
                continue
            try:
                post = frontmatter.loads(content.decode("utf-8"))
                haystack = (post.get("title", "") + " " + post.content).lower()
                if query_lower not in haystack:
                    continue
                parts = git_path.split("/")
                category = parts[1] if len(parts) >= 3 else ""
                slug = parts[-1].replace(".md", "")
                idx = haystack.find(query_lower)
                snippet_start = max(0, idx - 80)
                snippet_end = min(len(post.content), idx + 120)
                snippet = post.content[snippet_start:snippet_end].strip()
                results.append(
                    {
                        "repo_id": self.repo_id,
                        "title": post.get("title", slug),
                        "category": post.get("category", category),
                        "slug": slug,
                        "path": "/".join(parts[1:]),
                        "snippet": snippet,
                        # The date filter on /search reads this. Without it the
                        # filter silently passed every knowledge hit through.
                        "created": str(post.get("created", "")),
                    }
                )
            except Exception as exc:
                logger.warning("Search skipped unreadable knowledge entry %s in %s: %s", git_path, self.repo_id, exc)
                continue
        cache.set(key, results)
        return results

    def toggle_pin(self, category: str, slug: str) -> dict:
        git_path = f"knowledge/{category}/{slug}.md"
        # Read and write have to sit in one transaction: the new state is derived
        # from the committed one, so an interleaved toggle would be inverted back.
        with self.write_lock():
            content = self.read_committed(git_path)
            if content is None:
                raise GitStorageError(f"Entry not found: {category}/{slug}")
            post = _load_post(content, git_path)
            new_pinned = not bool(post.get("pinned", False))
            md_file = self.knowledge_path / category / f"{slug}.md"
            post["pinned"] = new_pinned
            if not new_pinned:
                del post["pinned"]
            md_file.write_text(frontmatter.dumps(post), encoding="utf-8")
            action = "pin" if new_pinned else "unpin"
            self._commit_and_push(f"docs: {action} '{post.get('title', slug)}'")
        cache.invalidate_repo(self.repo_id)
        return {"repo_id": self.repo_id, "slug": slug, "category": category, "pinned": new_pinned}

    def delete_entry(self, category: str, slug: str) -> bool:
        with self.write_lock():
            self._pull()
            git_path = f"knowledge/{category}/{slug}.md"
            content = self.read_committed(git_path)
            if content is None:
                return False
            try:
                title = _load_post(content, git_path).get("title", slug)
            except InvalidEntry:  # still has to be deletable
                title = slug
            md_file = self.knowledge_path / category / f"{slug}.md"
            if not md_file.exists():
                return False
            md_file.unlink()
            att_dir = self._attachment_dir(category, slug)
            if att_dir.is_dir():
                shutil.rmtree(att_dir)
            cat_dir = self.knowledge_path / category
            if cat_dir.is_dir() and not any(cat_dir.iterdir()):
                cat_dir.rmdir()
            self._commit_and_push(f"docs: remove '{title}' from {category}")
        cache.invalidate_repo(self.repo_id)
        return True

    def repo_health(self) -> dict:
        """Return quick health stats for this repo (no remote call for file/commit counts)."""
        result: dict = {
            "repo_id": self.repo_id,
            "last_commit_ts": None,
            "file_count": 0,
            "commits_7d": 0,
            "reachable": False,
            "ok": False,
        }
        try:
            r = subprocess.run(
                ["git", "log", "-1", "--format=%ct"],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=5,
            )
            if r.returncode == 0 and r.stdout.strip():
                result["last_commit_ts"] = int(r.stdout.strip())

            r = subprocess.run(
                ["git", "ls-tree", "-r", "--name-only", "HEAD"],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=5,
            )
            if r.returncode == 0:
                result["file_count"] = len([ln for ln in r.stdout.splitlines() if ln.strip()])

            r = subprocess.run(
                ["git", "log", "--since=7.days", "--oneline"],
                cwd=self.local_path,
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=5,
            )
            if r.returncode == 0:
                result["commits_7d"] = len([ln for ln in r.stdout.splitlines() if ln.strip()])

            r = subprocess.run(
                ["git", "ls-remote", "--heads", "--", self._effective_url()],
                capture_output=True,
                text=True,
                env=self._build_env(),
                timeout=6,
            )
            result["reachable"] = r.returncode == 0
            result["ok"] = True
        except subprocess.TimeoutExpired:
            result["reachable"] = False
        except Exception:
            pass
        return result

    def cleanup(self):
        for path in [self._ssh_key_file, self._ca_cert_file, self._askpass_file]:
            if path:
                try:
                    Path(path).unlink()
                except Exception:
                    pass
        if self._gpg_home:
            try:
                # Kill gpg-agent for this homedir before removing
                subprocess.run(
                    ["gpgconf", "--homedir", self._gpg_home, "--kill", "gpg-agent"],
                    capture_output=True,
                )
                shutil.rmtree(self._gpg_home, ignore_errors=True)
            except Exception:
                pass


REPO_RETRY_INTERVAL_SECONDS = int(os.environ.get("REPO_RETRY_INTERVAL_SECONDS", "30"))


def _has_unpushed_work(clone: Path) -> bool:
    """Commits in any branch that no remote branch contains. A clone too damaged
    to tell counts as well: the answer decides whether it is deleted."""
    result = subprocess.run(
        ["git", "log", "--branches", "--not", "--remotes", "--format=%h", "-1"],
        cwd=clone,
        capture_output=True,
        text=True,
    )
    return result.returncode != 0 or bool(result.stdout.strip())


def _ready_without_waiting(repo_id: str) -> bool:
    """A finished clone that no other thread is working on right now."""
    if not (DATA_DIR / "repos" / repo_id / ".git").exists():
        return False
    lock = _write_lock_for(repo_id)
    if not lock.acquire(blocking=False):
        return False
    lock.release()
    return True


class MultiRepoStorage:
    """Manages multiple GitStorage instances, routes reads/writes by repo_id."""

    def __init__(self, cfg: dict, clone_missing: bool = True):
        """clone_missing=False leaves repos without a local clone to the background
        loop: for callers on the event loop, which must not wait for the network."""
        self._cfg = cfg
        self._stores: dict[str, GitStorage] = {}
        # repo_id -> {"repo": dict, "error": str, "network": bool, "last_attempt": float}
        # Repos that failed to init (e.g. network unreachable) land here instead of
        # being dropped silently — retry_failed() re-attempts them periodically so
        # the app self-heals once connectivity returns, without a manual sync/restart.
        self._failed: dict[str, dict] = {}
        for repo in cfg.get("repos", []):
            if not repo.get("enabled", True):
                continue
            if not clone_missing and not _ready_without_waiting(str(repo["id"])):
                try:
                    _assert_repo(repo["id"], repo["url"])
                    self._record_failure(repo, "not cloned yet", network=True, last_attempt=float("-inf"))
                except GitStorageError as e:
                    self._record_failure(repo, str(e), network=False, last_attempt=time.monotonic())
                continue
            self._init_repo(repo)
        self._cleanup_orphaned_repos(cfg)

    # Both dicts are replaced, never changed in place: the background thread
    # updates them while requests iterate over them.
    def _record_failure(self, repo: dict, error: str, network: bool, last_attempt: float) -> None:
        info = {"repo": repo, "error": error, "network": network, "last_attempt": last_attempt}
        self._failed = {**self._failed, repo["id"]: info}

    def _global_settings(self) -> dict:
        return {
            "git_user_name": self._cfg.get("git_user_name", "Daily Helper"),
            "git_user_email": self._cfg.get("git_user_email", "daily@helper.local"),
        }

    def _init_repo(self, repo: dict) -> bool:
        """Try to init a single repo's GitStorage. Records failures in self._failed."""
        rid = repo["id"]
        repo_settings = dict(repo)
        repo_settings["_global"] = self._global_settings()
        try:
            store = GitStorage(
                repo_id=rid,
                repo_url=repo["url"],
                settings=repo_settings,
            )
            self._stores = {**self._stores, rid: store}
            self._failed = {k: v for k, v in self._failed.items() if k != rid}
            return True
        except Exception as e:  # also a full disk or bad data: one repo must not take the others down
            logger.error("Failed to init repo %s (%s): %s", rid, repo.get("name"), e)
            self._record_failure(repo, str(e), network=_is_network_error(str(e)), last_attempt=time.monotonic())
            return False

    def retry_failed(self) -> None:
        """Re-attempt init for repos that previously failed (e.g. network down).

        Called periodically from the background maintenance loop so a repo
        that failed to clone at startup (VPN not connected yet, DNS not
        ready, ...) comes online on its own once the network recovers.
        """
        now = time.monotonic()
        for rid in list(self._failed):
            info = self._failed[rid]
            if now - info["last_attempt"] < REPO_RETRY_INTERVAL_SECONDS:
                continue
            if self._init_repo(info["repo"]):
                logger.info("Repo %s recovered after retry", rid)

    def degraded_repos(self) -> list[dict]:
        """Repos currently failed/unreachable, for status banners."""
        return [
            {
                "id": rid,
                "name": info["repo"].get("name", rid),
                "error": info["error"],
                "network": info["network"],
                "last_attempt": info["last_attempt"],
            }
            for rid, info in self._failed.items()
        ]

    def _cleanup_orphaned_repos(self, cfg: dict) -> None:
        """Remove cloned repos that are no longer in the config."""
        repos_root = DATA_DIR / "repos"
        if not repos_root.is_dir():
            return
        known_ids = {r["id"] for r in cfg.get("repos", [])}
        for entry in repos_root.iterdir():
            if entry.is_dir() and entry.name not in known_ids and not entry.name.startswith(".cloning-"):
                try:
                    with _write_lock_for(entry.name):
                        if _has_unpushed_work(entry):
                            target = DATA_DIR / "repos-orphaned" / f"{entry.name}-{time.strftime('%Y%m%d-%H%M%S')}"
                            target.parent.mkdir(exist_ok=True)
                            entry.rename(target)
                            logger.error("Removed repo %s has unpushed changes, kept in %s", entry.name, target)
                            continue
                        shutil.rmtree(entry)
                    logger.info("Cleaned up orphaned repo clone: %s", entry.name)
                except Exception as e:
                    logger.warning("Failed to remove orphaned repo %s: %s", entry.name, e)

    def get_store(self, repo_id: str) -> GitStorage | None:
        return self._stores.get(repo_id)

    def writable_repos(self) -> list[dict]:
        cfg = self._cfg
        return [r for r in cfg.get("repos", []) if r.get("permissions", {}).get("write") and r["id"] in self._stores]

    def get_categories(self) -> list[dict]:
        """Returns list of {repo_id, repo_name, category}."""
        result = []
        repo_map = {r["id"]: r.get("name", r["id"]) for r in self._cfg.get("repos", [])}
        for rid, store in self._stores.items():
            try:
                for cat in store.get_categories():
                    result.append(
                        {
                            "repo_id": rid,
                            "repo_name": repo_map.get(rid, rid),
                            "category": cat,
                        }
                    )
            except Exception as e:
                logger.warning("get_categories failed for repo %s: %s", rid, e)
        return result

    def get_entries(self, repo_id: str | None = None, category: str | None = None) -> list[dict]:
        if repo_id:
            store = self._stores.get(repo_id)
            return store.get_entries(category) if store else []
        entries = []
        for store in self._stores.values():
            try:
                entries.extend(store.get_entries(category))
            except Exception as e:
                logger.warning("get_entries failed for repo %s: %s", store.repo_id, e)
        return entries

    def get_entry(self, repo_id: str, category: str, slug: str) -> dict | None:
        store = self._stores.get(repo_id)
        return store.get_entry(category, slug) if store else None

    def search(self, query: str, category: str = "") -> list[dict]:
        results = []
        for store in self._stores.values():
            try:
                results.extend(store.search(query))
            except Exception as e:
                logger.warning("search failed for repo %s: %s", store.repo_id, e)
        if category:
            results = [r for r in results if r.get("category") == category]
        return results

    def save_entry(self, repo_id: str, category: str, title: str, content: str) -> dict:
        store = self._stores.get(repo_id)
        if not store:
            raise GitStorageError(f"Repo not found or not initialized: {repo_id}")
        return store.save_entry(category, title, content)

    def update_entry(self, repo_id: str, category: str, slug: str, title: str, content: str) -> dict:
        store = self._stores.get(repo_id)
        if not store:
            raise GitStorageError(f"Repo not found or not initialized: {repo_id}")
        return store.update_entry(category, slug, title, content)

    def toggle_pin(self, repo_id: str, category: str, slug: str) -> dict:
        store = self._stores.get(repo_id)
        if not store:
            raise GitStorageError(f"Repo not found or not initialized: {repo_id}")
        return store.toggle_pin(category, slug)

    def delete_entry(self, repo_id: str, category: str, slug: str) -> bool:
        store = self._stores.get(repo_id)
        return store.delete_entry(category, slug) if store else False

    def get_history(self, since_dt: "datetime | None" = None, limit: int = 200) -> list[dict]:
        """Aggregate history across all repos, sorted by timestamp descending."""
        all_commits: list[dict] = []
        for store in self._stores.values():
            all_commits.extend(store.get_history(since_dt=since_dt, limit=limit))
        all_commits.sort(key=lambda c: c["ts"], reverse=True)
        return all_commits[:limit]

    def get_recent_activity(self, limit: int = 10) -> dict:
        added_all: list[dict] = []
        modified_all: list[dict] = []
        seen_added: set[str] = set()
        seen_modified: set[str] = set()
        merged = self.get_history(limit=limit * 8)
        for commit in merged:
            for ch in commit["changes"]:
                key = f"{ch['repo_id']}/{ch['category']}/{ch['slug']}"
                if ch["action"] == "A" and key not in seen_added:
                    seen_added.add(key)
                    added_all.append({**ch, "ts": commit["ts"]})
                elif ch["action"] == "M" and key not in seen_modified:
                    seen_modified.add(key)
                    modified_all.append({**ch, "ts": commit["ts"]})
                if len(added_all) >= limit and len(modified_all) >= limit:
                    break
            if len(added_all) >= limit and len(modified_all) >= limit:
                break
        return {"added": added_all[:limit], "modified": modified_all[:limit]}

    def list_attachments(self, repo_id: str, category: str, slug: str) -> list[str]:
        store = self._stores.get(repo_id)
        return store.list_attachments(category, slug) if store else []

    def save_attachment(self, repo_id: str, category: str, slug: str, filename: str, data: bytes) -> None:
        store = self._stores.get(repo_id)
        if not store:
            raise GitStorageError(f"Repo not found: {repo_id}")
        store.save_attachment(category, slug, filename, data)

    def get_attachment(self, repo_id: str, category: str, slug: str, filename: str) -> bytes | None:
        store = self._stores.get(repo_id)
        return store.get_attachment(category, slug, filename) if store else None

    def delete_attachment(self, repo_id: str, category: str, slug: str, filename: str) -> bool:
        store = self._stores.get(repo_id)
        return store.delete_attachment(category, slug, filename) if store else False

    def repo_health(self, repo_id: str) -> dict:
        store = self._stores.get(repo_id)
        if not store:
            return {"repo_id": repo_id, "ok": False, "error": "not initialized"}
        return store.repo_health()

    def repos_status(self) -> list[dict]:
        """Return online/pending status for all repos (no remote call)."""
        repo_map = {r["id"]: r.get("name", r["id"]) for r in self._cfg.get("repos", [])}
        return [
            {
                "id": rid,
                "name": repo_map.get(rid, rid),
                "pending_push": store.has_pending_push,
            }
            for rid, store in self._stores.items()
        ]

    def retry_all_pending(self) -> None:
        """Attempt to push for every repo that has queued offline changes."""
        for store in self._stores.values():
            if store.has_pending_push:
                try:
                    store.retry_pending_push()
                except Exception as exc:
                    logger.debug("Retry push error for %s: %s", store.repo_id, exc)

    def maintain(self) -> None:
        """Everything that talks to the remotes without a user waiting for it.
        Runs in a worker thread, see main._maintenance_loop()."""
        self.retry_all_pending()
        self.retry_failed()
        for store in self._stores.values():
            try:
                store.pull_in_background()
            except Exception as e:
                logger.warning("Background pull of repo %s failed: %s", store.repo_id, e)

    def cleanup(self):
        for store in self._stores.values():
            store.cleanup()
        self._stores.clear()
