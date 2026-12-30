"""Start with a custom certificate: prepare_tls runs before uvicorn, and what it lets
through has to work. A key that did not fit ended every start with a traceback, and
the page to correct it was gone with it."""

import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import main
import pytest
from core import settings_store, tls
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

APP = Path(main.__file__).parent


def _pair(password: bytes | None = None, key=None, days=1) -> tuple[str, str]:
    key = key or ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.now(UTC)
    crt = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=9))
        .not_valid_after(now + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    how = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, how)
    return crt.public_bytes(serialization.Encoding.PEM).decode(), pem.decode()


@pytest.fixture()
def data(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("TLS_PROBLEM", raising=False)
    importlib.reload(settings_store)
    monkeypatch.setattr(main, "settings_store", settings_store)
    folder = tmp_path / "tls"
    monkeypatch.setattr(tls, "TLS_DIR", folder)
    for const, name in (
        ("SERVER_CERT_PATH", "server.crt"),
        ("SERVER_KEY_PATH", "server.key"),
        ("CA_CERT_PATH", "ca.crt"),
        ("CA_KEY_PATH", "ca.key"),
    ):
        monkeypatch.setattr(tls, const, folder / name)
    return tmp_path


def _store(mode, crt="", key=""):
    settings_store.save({**settings_store.load(), "tls_mode": mode, "tls_custom_crt": crt, "tls_custom_key": key})


def _start(data) -> tuple[str, str]:
    """As entrypoint.sh calls it: only stdout decides."""
    env = {**os.environ, "DATA_DIR": str(data)}
    r = subprocess.run(
        [sys.executable, "-m", "core.prepare_tls"],
        cwd=APP,
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip(), r.stderr


def test_matching_pair_is_used(data):
    crt, key = _pair()
    _store("custom", crt, key)
    assert _start(data) == ("custom", "")
    tls.check_files(data / "tls/custom.crt", data / "tls/custom.key")
    assert stat.S_IMODE((data / "tls/custom.key").stat().st_mode) == 0o600


def _broken(kind):
    crt, key = _pair()
    return {
        "mismatch": (crt, _pair()[1]),
        "missing": (crt, ""),
        "unreadable": (crt, "no pem"),
        "password": (crt, _pair(b"secret")[1]),
        "type": (crt, _pair(key=rsa.generate_private_key(65537, 2048))[1]),
        "chain first": (_pair()[0] + crt, key),
        "weak": _pair(key=rsa.generate_private_key(65537, 1024)),
    }[kind]


CODES = {"password": "unreadable", "type": "mismatch", "chain first": "mismatch"}


def _banner() -> str:
    return TestClient(main.app).get("/api/repos-status-banner").text


@pytest.mark.parametrize("kind", ["mismatch", "missing", "unreadable", "password", "type", "chain first", "weak"])
def test_broken_pair_starts_without_https_and_says_why(data, monkeypatch, kind):
    crt, key = _broken(kind)
    _store("custom", crt, key)
    mode, log = _start(data)
    code = CODES.get(kind, kind)
    assert mode == f"http:{code}" and "starting without HTTPS" in log and "PRIVATE KEY" not in log
    from core.i18n import t

    monkeypatch.setenv("TLS_PROBLEM", code)  # what entrypoint.sh does with it
    assert any(t(f"tls.problem.{code}", lang) in _banner() for lang in ("de", "en"))
    _store("http")  # switched off: nothing to complain about any more
    assert _banner() == ""


def test_any_other_failure_is_not_silent_either(data, monkeypatch):
    """A full disk or a changed SECRET_KEY left the app without HTTPS and without a word."""
    _store("custom", *_pair())
    (data / "tls/custom.crt").mkdir(parents=True)  # cannot be written
    mode, log = _start(data)
    assert mode == "http:unknown" and "starting without HTTPS" in log
    (data / "tls/custom.crt").rmdir()
    (data / ".secret_key").chmod(0o600)
    (data / ".secret_key").write_bytes(Fernet.generate_key())
    mode, log = _start(data)
    assert mode == "http:unknown" and "InvalidToken" in log


def test_files_already_in_place_are_not_written_again(data):
    """So that the usual start needs no free space."""
    _store("custom", *_pair())
    _start(data)
    files = [data / "tls/custom.crt", data / "tls/custom.key"]
    before = [f.stat().st_mtime_ns for f in files]
    assert _start(data)[0] == "custom" and [f.stat().st_mtime_ns for f in files] == before
    _store("custom", *_pair())
    assert _start(data)[0] == "custom" and all(f.stat().st_mtime_ns > b for f, b in zip(files, before, strict=True))


def test_expired_certificate_is_used_but_logged(data):
    _store("custom", *_pair(days=-2))
    mode, log = _start(data)
    assert mode == "custom" and "expired on" in log


def test_damaged_self_signed_certificate_can_be_replaced(data):
    """The notice leads to the settings, and that page answered with an error."""
    client = TestClient(main.app)
    tls.TLS_DIR.mkdir()
    tls.SERVER_CERT_PATH.write_text("")
    assert client.get("/settings").status_code == 200
    r = client.post("/settings/tls", data={"tls_mode": "selfsigned"}, follow_redirects=False)
    assert "Generate" in r.headers["location"]
    tls.generate_ca_and_server_cert("localhost")
    r = client.post("/settings/tls", data={"tls_mode": "selfsigned"}, follow_redirects=False)
    assert "saved=1" in r.headers["location"]


def test_self_signed_and_plain_start(data):
    assert _start(data) == ("http", "")  # no settings yet
    _store("http")
    assert _start(data) == ("http", "")
    _store("selfsigned")
    assert _start(data)[0] == "http:missing"
    tls.generate_ca_and_server_cert("localhost")
    assert _start(data) == ("selfsigned", "")


@pytest.mark.parametrize("kind", ["mismatch", "missing", "unreadable"])
def test_broken_pair_is_not_saved(data, kind):
    crt, key = _broken(kind)
    form = {"tls_mode": "custom", "tls_custom_crt": crt, "tls_custom_key": key}
    r = TestClient(main.app).post("/settings/tls", data=form, follow_redirects=False)
    assert "error=" in r.headers["location"] and settings_store.load()["tls_mode"] == "http"


def test_only_the_new_certificate_has_to_be_pasted(data):
    """An empty field keeps the stored value, so the check needs both."""
    client = TestClient(main.app)
    crt, key = _pair()
    form = {"tls_mode": "custom", "tls_custom_crt": crt, "tls_custom_key": key}
    assert "saved=1" in client.post("/settings/tls", data=form, follow_redirects=False).headers["location"]
    r = client.post("/settings/tls", data={"tls_mode": "custom"}, follow_redirects=False)
    assert "saved=1" in r.headers["location"]
    r = client.post("/settings/tls", data={"tls_mode": "custom", "tls_custom_crt": _pair()[0]}, follow_redirects=False)
    assert "do+not+belong+together" in r.headers["location"]
    assert settings_store.load()["tls_custom_crt"] == crt.strip()


@pytest.mark.parametrize("mode", ["selfsigned", "nonsense"])
def test_mode_that_cannot_work_is_refused(data, mode):
    r = TestClient(main.app).post("/settings/tls", data={"tls_mode": mode}, follow_redirects=False)
    assert "error=" in r.headers["location"] and settings_store.load()["tls_mode"] == "http"


def test_secret_key_from_the_environment_opens_the_certificate(data, monkeypatch):
    """With SECRET_KEY in docker-compose.yml there is no .secret_key file at all."""
    monkeypatch.setenv("SECRET_KEY", Fernet.generate_key().decode())
    _store("custom", *_pair())
    assert not (data / ".secret_key").exists()
    assert _start(data) == ("custom", "")


@pytest.mark.parametrize("secret", ["file lost", "not a key"])
def test_unusable_secret_key_is_not_silent(data, monkeypatch, secret):
    _store("custom", *_pair())
    if secret == "file lost":
        (data / ".secret_key").unlink()
    else:
        monkeypatch.setenv("SECRET_KEY", secret)
    mode, log = _start(data)
    assert mode == "http:unknown" and "starting without HTTPS" in log


def test_existing_key_file_becomes_private(data):
    (data / "tls").mkdir()
    (data / "tls/custom.key").write_text("old")
    (data / "tls/custom.key").chmod(0o644)
    _store("custom", *_pair())
    _start(data)
    assert stat.S_IMODE((data / "tls/custom.key").stat().st_mode) == 0o600


@pytest.mark.parametrize("damage", ["missing", "mismatch"])
def test_damaged_self_signed_pair_does_not_stop_the_start(data, damage):
    tls.TLS_DIR.mkdir(exist_ok=True)
    tls.generate_ca_and_server_cert("localhost")
    _store("selfsigned")
    if damage == "missing":
        tls.SERVER_KEY_PATH.unlink()
    else:
        tls.SERVER_KEY_PATH.write_bytes(tls.CA_KEY_PATH.read_bytes())  # RSA as well
    assert _start(data)[0] == f"http:{damage}"


def test_missing_certificate_is_called_missing(data):
    _store("custom", "", _pair()[1])
    assert _start(data)[0] == "http:missing"


def test_custom_without_any_certificate_is_refused(data):
    r = TestClient(main.app).post("/settings/tls", data={"tls_mode": "custom"}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert settings_store.load()["tls_mode"] == "http"
