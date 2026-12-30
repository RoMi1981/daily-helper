"""TLS certificates: generating self-signed ones, checking what the server is to use."""

import ipaddress
import os
import ssl
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from core.validation import InvalidEntry

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TLS_DIR = DATA_DIR / "tls"

CA_KEY_PATH = TLS_DIR / "ca.key"
CA_CERT_PATH = TLS_DIR / "ca.crt"
SERVER_KEY_PATH = TLS_DIR / "server.key"
SERVER_CERT_PATH = TLS_DIR / "server.crt"
CUSTOM_KEY_PATH = TLS_DIR / "custom.key"
CUSTOM_CERT_PATH = TLS_DIR / "custom.crt"


class TlsProblem(InvalidEntry):
    """code: the part after "tls.problem." in the locales."""

    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code = code


def check_files(crt: Path, key: Path) -> None:
    """Load both exactly as uvicorn will. It ended with a traceback on every start
    when they did not fit, and the page to correct them was gone with it."""
    if not crt.exists() or not key.exists():
        raise TlsProblem("missing", "Certificate or private key is missing")
    try:
        # Without the password callback OpenSSL would ask on the terminal.
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(crt, key, password=lambda: "")
    except ssl.SSLError as e:
        reason = e.reason or "no PEM"
        # The third one is what a key of another type (RSA, EC) leads to.
        if reason in ("KEY_VALUES_MISMATCH", "KEY_TYPE_MISMATCH", "NO_CERTIFICATE_ASSIGNED"):
            text = "Certificate and private key do not belong together, or the chain comes before the certificate"
            raise TlsProblem("mismatch", text) from None
        if "TOO_SMALL" in reason or "TOO_WEAK" in reason:
            raise TlsProblem("weak", f"The key is too short or too weak ({reason})") from None
        text = f"Certificate or private key is not readable PEM, or has a password ({reason})"
        raise TlsProblem("unreadable", text) from None


def check_pair(crt: str, key: str) -> None:
    if not crt.strip() or not key.strip():
        raise TlsProblem("missing", "Certificate or private key is missing")
    with tempfile.TemporaryDirectory() as d:  # readable by this user only
        paths = Path(d, "crt"), Path(d, "key")
        for path, text in zip(paths, (crt, key), strict=True):
            path.write_text(text)
        check_files(*paths)


def startup_problem() -> str:
    """Code of the reason why this start runs without HTTPS, or "". It comes from
    prepare_tls through entrypoint.sh, not through a file: the disk may be the reason."""
    return os.environ.get("TLS_PROBLEM", "")


def parse_sans(text: str) -> tuple[list[str], list[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    """Parse comma/newline-separated SAN text into (dns_names, ip_addresses)."""
    dns_names: list[str] = []
    ip_addresses = []
    for entry in text.replace(",", "\n").split("\n"):
        entry = entry.strip()
        if not entry:
            continue
        try:
            ip_addresses.append(ipaddress.ip_address(entry))
        except ValueError:
            dns_names.append(entry)
    return dns_names, ip_addresses


def _generate_rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def generate_ca_and_server_cert(san_text: str) -> dict:
    """Generate CA + server cert from SAN text. Returns paths and expiry info."""
    TLS_DIR.mkdir(parents=True, exist_ok=True)

    dns_names, ip_addresses = parse_sans(san_text)
    cn = dns_names[0] if dns_names else (str(ip_addresses[0]) if ip_addresses else "localhost")

    now = datetime.now(UTC)

    # ── CA ──────────────────────────────────────────
    ca_key = _generate_rsa_key()
    ca_name = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "Daily Helper CA"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Daily Helper"),
        ]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    # ── Server cert ──────────────────────────────────
    server_key = _generate_rsa_key()
    san_entries: list[x509.GeneralName] = [x509.DNSName(d) for d in dns_names]
    san_entries += [x509.IPAddress(ip) for ip in ip_addresses]
    if not san_entries:
        san_entries = [x509.DNSName("localhost")]

    server_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    # ── Write files ──────────────────────────────────
    CA_KEY_PATH.write_bytes(
        ca_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    CA_CERT_PATH.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    SERVER_KEY_PATH.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    SERVER_CERT_PATH.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))

    for p in (CA_KEY_PATH, SERVER_KEY_PATH):
        p.chmod(0o600)

    expiry = (now + timedelta(days=365)).strftime("%Y-%m-%d")
    return {"cn": cn, "expiry": expiry, "sans": dns_names + [str(ip) for ip in ip_addresses]}


def get_ca_cert_pem() -> str:
    """Return CA cert PEM if it exists, else empty string."""
    return CA_CERT_PATH.read_text() if CA_CERT_PATH.exists() else ""


def get_cert_expiry() -> str:
    """Return server cert expiry date string, or empty string."""
    if not SERVER_CERT_PATH.exists():
        return ""
    try:
        cert = x509.load_pem_x509_certificate(SERVER_CERT_PATH.read_bytes())
    except ValueError:  # the settings page has to open, a new one is generated there
        return ""
    return cert.not_valid_after_utc.strftime("%Y-%m-%d")
