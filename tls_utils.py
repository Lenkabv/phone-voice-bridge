"""Local self-signed TLS certificate management for Phone Voice Bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
import ssl
from typing import Iterable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_TLS_DIR = BASE_DIR / "certs"
DEFAULT_CERT_PATH = DEFAULT_TLS_DIR / "server.crt"
DEFAULT_KEY_PATH = DEFAULT_TLS_DIR / "server.key"


def get_cert_sha256(cert_path: Path) -> str:
    """Read a PEM X.509 certificate and return its uppercase 64-char SHA-256 hex fingerprint."""
    cert = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
    return cert.fingerprint(hashes.SHA256()).hex().upper()


def _load_valid_existing_cert(cert_path: Path, key_path: Path) -> str | None:
    if not (cert_path.is_file() and key_path.is_file()):
        return None
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        expiry = getattr(cert, "not_valid_after_utc", None)
        if expiry is None:
            expiry = cert.not_valid_after.replace(tzinfo=timezone.utc)
        if expiry <= datetime.now(timezone.utc) + timedelta(days=7):
            return None
        return cert.fingerprint(hashes.SHA256()).hex().upper()
    except Exception:
        return None


def ensure_self_signed_cert(
    cert_path: Path = DEFAULT_CERT_PATH,
    key_path: Path = DEFAULT_KEY_PATH,
    extra_ips: Iterable[str] | None = None,
    force_regenerate: bool = False,
) -> tuple[Path, Path, str]:
    """Ensure a valid local self-signed TLS cert & key exist and return (cert_path, key_path, sha256_hex)."""
    cert_file = Path(cert_path)
    key_file = Path(key_path)

    if not force_regenerate:
        existing_fp = _load_valid_existing_cert(cert_file, key_file)
        if existing_fp:
            return cert_file, key_file, existing_fp

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "Phone Voice Bridge"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Phone Voice Bridge Local"),
        ]
    )

    san_entries: list[x509.GeneralName] = [x509.DNSName("localhost")]
    seen_ips: set[str] = set()
    for raw_ip in ("127.0.0.1", "::1", *(extra_ips or ())):
        candidate = (raw_ip or "").strip()
        if not candidate:
            continue
        try:
            parsed_ip = ip_address(candidate)
        except ValueError:
            continue
        norm = str(parsed_ip)
        if norm not in seen_ips:
            seen_ips.add(norm)
            san_entries.append(x509.IPAddress(parsed_ip))

    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(private_key, hashes.SHA256())
    )

    key_file.parent.mkdir(parents=True, exist_ok=True)
    cert_file.parent.mkdir(parents=True, exist_ok=True)

    key_file.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    sha256_hex = cert.fingerprint(hashes.SHA256()).hex().upper()
    return cert_file, key_file, sha256_hex


def build_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Create a TLS 1.2+ server SSLContext from local PEM certificate and private key."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx
