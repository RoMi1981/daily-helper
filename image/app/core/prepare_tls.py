"""Called by entrypoint.sh before uvicorn, as the user the app runs as.

Writes the custom certificate to /data/tls/ and prints the mode to start in. If the
configured one cannot work, that is "http:<code>": entrypoint.sh hands the code on, and
the app shows the reason on top of every page, where it can be corrected.
"""

import json
import os
import sys
from datetime import UTC, datetime

from cryptography import x509
from cryptography.fernet import Fernet

from core import tls

SETTINGS = tls.DATA_DIR / "settings.json"
KEY_PATH = tls.DATA_DIR / ".secret_key"
ENC_PREFIX = "enc:"


def _decrypt(value: str) -> str:
    if not value.startswith(ENC_PREFIX):
        return value
    secret = os.environ.get("SECRET_KEY", "").strip().encode() or KEY_PATH.read_bytes().strip()
    return Fernet(secret).decrypt(value[len(ENC_PREFIX) :].encode()).decode()


def _write(path, text: str) -> None:
    if path.exists() and path.read_text() == text:
        return  # also starts with a full disk
    path.touch(mode=0o600)
    path.write_text(text)


def _prepare() -> str:
    cfg = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    mode = cfg.get("tls_mode", "http")
    if mode == "selfsigned":
        tls.check_files(tls.SERVER_CERT_PATH, tls.SERVER_KEY_PATH)
        return mode
    if mode != "custom":
        return "http"
    crt, key = (_decrypt(cfg.get(name, "")) for name in ("tls_custom_crt", "tls_custom_key"))
    tls.check_pair(crt, key)
    until = x509.load_pem_x509_certificate(crt.encode()).not_valid_after_utc
    if until < datetime.now(UTC):
        print(f"WARNING: the TLS certificate expired on {until:%Y-%m-%d}", file=sys.stderr)
    _write(tls.CUSTOM_CERT_PATH, crt)
    _write(tls.CUSTOM_KEY_PATH, key)
    tls.CUSTOM_KEY_PATH.chmod(0o600)
    return mode


def main() -> None:
    try:
        tls.TLS_DIR.mkdir(parents=True, exist_ok=True)
        mode = _prepare()
    except Exception as e:
        # Never silently: whatever it was, HTTPS is off now.
        print(f"ERROR: starting without HTTPS: {str(e) or type(e).__name__}", file=sys.stderr)
        mode = f"http:{e.code if isinstance(e, tls.TlsProblem) else 'unknown'}"
    print(mode)


if __name__ == "__main__":
    main()
