"""
Splitch Native TLS / HTTPS, Cluster Root CA & Let's Encrypt Certificate Manager.

Uses pure-Python `cryptography.x509` (ECDSA P-256) with zero `openssl` CLI dependency,
working identically across Linux, macOS, and Windows:
  1. Router-as-Cluster-CA (`cluster-ca.pem` + `0600 cluster-ca.key`) signing both the
     router leaf cert (`router.crt`) and every enrolled worker node's CSR (`agent.crt`).
  2. `splitch tls init` initializes the Cluster Root CA + CA-signed router cert
     (`cluster-ca.pem` + `router.crt`), while `generate_self_signed_cert()` remains
     as a fallback for pre-join remote worker nodes without a local CA key.
  3. Custom / enterprise CA or Let's Encrypt certificates (`--ssl-certfile/--ssl-keyfile`
     or `splitch tls letsencrypt <domain>`).
  4. External HTTPS reverse proxy termination (`--behind-proxy`).
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import ipaddress
import os
import re
import shutil
import socket
import ssl
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from backend.router.config import default_data_root
from backend.shared.subproc import run_hidden

DOMAIN_RE = re.compile(
    r"^(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$",
    re.IGNORECASE,
)
SAFE_DNS_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,251}[a-z0-9])?$", re.IGNORECASE)
MAX_CSR_SANS = 12


def default_certs_dir() -> Path:
    return default_data_root() / "certs"


def _guess_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = str(s.getsockname()[0])
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        return None
    return None


def _chmod_private(path: Path) -> None:
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            path.chmod(0o600)
    else:
        from backend.shared.secrets import _harden_windows_private_path

        _harden_windows_private_path(path)


def _chmod_public(path: Path) -> None:
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            path.chmod(0o644)


def _ensure_certs_dir(certs_dir: Path | None = None) -> Path:
    d = (certs_dir or default_certs_dir()).expanduser().resolve()
    d.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            d.chmod(0o700)
    return d


def _collect_san_names(
    domains: list[str] | None = None,
    ips: list[str] | None = None,
) -> tuple[str, list[x509.GeneralName]]:
    dns_entries: list[str] = ["localhost"]
    hostname = socket.gethostname().strip()
    if hostname and hostname not in dns_entries:
        dns_entries.append(hostname)
        if "." not in hostname:
            dns_entries.append(f"{hostname}.local")
    for d in domains or []:
        cleaned = d.strip()
        if cleaned and cleaned not in dns_entries:
            if re.search(r"[\r\n,=]", cleaned):
                raise ValueError(f"Invalid DNS SAN entry: {cleaned!r}")
            dns_entries.append(cleaned)

    ip_entries: list[str] = ["127.0.0.1", "::1"]
    lan_ip = _guess_lan_ip()
    if lan_ip and lan_ip not in ip_entries:
        ip_entries.append(lan_ip)
    for raw_ip in ips or []:
        cleaned_ip = raw_ip.strip()
        if not cleaned_ip:
            continue
        ipaddress.ip_address(cleaned_ip)
        if cleaned_ip not in ip_entries:
            ip_entries.append(cleaned_ip)

    san_list: list[x509.GeneralName] = [x509.DNSName(d) for d in dns_entries]
    san_list.extend(x509.IPAddress(ipaddress.ip_address(ip)) for ip in ip_entries)
    cn = (domains[0].strip() if domains else (lan_ip or hostname or "localhost"))[:64]
    return cn, san_list


def _write_key_and_cert(
    key_path: Path,
    key_obj: ec.EllipticCurvePrivateKey,
    cert_path: Path,
    cert_obj: x509.Certificate,
) -> None:
    key_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_bytes = key_obj.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = cert_obj.public_bytes(serialization.Encoding.PEM)
    key_path.write_bytes(key_bytes)
    cert_path.write_bytes(cert_bytes)
    _chmod_private(key_path)
    _chmod_public(cert_path)


def _load_key_and_cert(
    key_path: Path, cert_path: Path
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    priv = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(priv, ec.EllipticCurvePrivateKey):
        raise TypeError(f"Expected ECDSA private key in {key_path}")
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return priv, cert


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def ensure_cluster_ca(
    certs_dir: Path | None = None,
    *,
    days: int = 3650,
    force: bool = False,
) -> tuple[Path, Path, bool]:
    """Ensure a real ECDSA P-256 Cluster Root CA (`cluster-ca.pem` + `0600 cluster-ca.key`) exists."""
    d = _ensure_certs_dir(certs_dir)
    ca_cert_path = d / "cluster-ca.pem"
    ca_key_path = d / "cluster-ca.key"

    if ca_cert_path.is_file() and ca_key_path.is_file() and not force:
        with contextlib.suppress(ValueError, TypeError, OSError):
            _, existing_cert = _load_key_and_cert(ca_key_path, ca_cert_path)
            bc = existing_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
            if bc.ca:
                _chmod_private(ca_key_path)
                return ca_cert_path, ca_key_path, False

    # Preserve legacy self-signed cert bundle if present without a CA private key.
    if ca_cert_path.is_file() and not ca_key_path.is_file():
        legacy_backup = d / "cluster-ca.legacy.pem"
        with contextlib.suppress(OSError):
            shutil.copy2(ca_cert_path, legacy_backup)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = _utc_now()
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "Splitch Cluster Root CA"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Splitch Local AI"),
        ]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=max(1, min(days, 3650))))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_key_and_cert(ca_key_path, ca_key, ca_cert_path, ca_cert)
    return ca_cert_path, ca_key_path, True


def _sign_leaf_cert(
    *,
    ca_key: ec.EllipticCurvePrivateKey,
    ca_cert: x509.Certificate,
    subject_cn: str,
    public_key: Any,
    san_list: list[x509.GeneralName],
    days: int = 825,
) -> x509.Certificate:
    now = _utc_now()
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, subject_cn[:64]),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Splitch Local AI"),
        ]
    )
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=max(1, min(days, 3650))))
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
        .add_extension(x509.SubjectAlternativeName(san_list), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key),
            critical=False,
        )
    )
    with contextlib.suppress(x509.ExtensionNotFound):
        ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
            critical=False,
        )
    return builder.sign(ca_key, hashes.SHA256())


def ensure_router_cert(
    certs_dir: Path | None = None,
    *,
    domains: list[str] | None = None,
    ips: list[str] | None = None,
    days: int = 825,
    force: bool = False,
) -> tuple[Path, Path, bool]:
    """Ensure Cluster Root CA exists and sign the router HTTPS leaf cert (`router.crt` + `router.key`)."""
    d = _ensure_certs_dir(certs_dir)
    ca_cert_path, ca_key_path, ca_created = ensure_cluster_ca(d)
    router_cert_path = d / "router.crt"
    router_key_path = d / "router.key"

    if router_cert_path.is_file() and router_key_path.is_file() and not force and not ca_created:
        _chmod_private(router_key_path)
        return router_cert_path, router_key_path, False

    ca_key, ca_cert = _load_key_and_cert(ca_key_path, ca_cert_path)
    cn, san_list = _collect_san_names(domains=domains, ips=ips)
    router_key = ec.generate_private_key(ec.SECP256R1())
    router_cert = _sign_leaf_cert(
        ca_key=ca_key,
        ca_cert=ca_cert,
        subject_cn=cn,
        public_key=router_key.public_key(),
        san_list=san_list,
        days=days,
    )
    _write_key_and_cert(router_key_path, router_key, router_cert_path, router_cert)
    return router_cert_path, router_key_path, True


def generate_agent_csr(
    key_path: Path | None = None,
    *,
    node_id: str = "",
    domains: list[str] | None = None,
    ips: list[str] | None = None,
) -> tuple[Path, str]:
    """Generate/reuse worker ECDSA P-256 `agent.key` (0600, stays local) and return `(key_path, csr_pem)`."""
    d = _ensure_certs_dir(key_path.parent if key_path else None)
    eff_key_path = (key_path or (d / "agent.key")).expanduser().resolve()
    if eff_key_path.is_file():
        loaded = serialization.load_pem_private_key(eff_key_path.read_bytes(), password=None)
        if not isinstance(loaded, ec.EllipticCurvePrivateKey):
            agent_key = ec.generate_private_key(ec.SECP256R1())
        else:
            agent_key = loaded
    else:
        agent_key = ec.generate_private_key(ec.SECP256R1())
        eff_key_path.write_bytes(
            agent_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        _chmod_private(eff_key_path)

    cn_default, san_list = _collect_san_names(domains=domains, ips=ips)
    cn = (node_id.strip() or cn_default)[:64]
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.COMMON_NAME, cn),
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Splitch Local AI"),
                ]
            )
        )
        .add_extension(x509.SubjectAlternativeName(san_list), critical=False)
        .sign(agent_key, hashes.SHA256())
    )
    return eff_key_path, csr.public_bytes(serialization.Encoding.PEM).decode("utf-8")


def _sanitize_csr_sans(csr: x509.CertificateSigningRequest) -> list[x509.GeneralName]:
    san_list: list[x509.GeneralName] = []
    try:
        ext = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]

    for name in ext:
        if len(san_list) >= MAX_CSR_SANS:
            break
        if isinstance(name, x509.DNSName):
            val = name.value.strip()
            if not val or "*" in val or not SAFE_DNS_RE.fullmatch(val):
                raise ValueError(f"Rejected invalid or wildcard DNS SAN in CSR: {val!r}")
            san_list.append(x509.DNSName(val))
        elif isinstance(name, x509.IPAddress):
            san_list.append(x509.IPAddress(name.value))
        else:
            raise TypeError(f"Unsupported SAN type in CSR: {type(name).__name__}")
    if not san_list:
        raise ValueError("CSR must contain at least one valid DNS or IP SAN")
    return san_list


def build_node_san_list(
    *,
    node_id: str = "",
    urls: Sequence[str] = (),
    extra_hosts: Sequence[str] = (),
) -> tuple[str, list[x509.GeneralName]]:
    """Build server-authoritative certificate `(subject_cn, san_list)` bound to a node's URLs and ID."""
    dns_entries: list[str] = []
    ip_entries: list[str] = []
    include_loopback = False

    def _add_host(raw_host: str) -> None:
        nonlocal include_loopback
        val = (raw_host or "").strip().lower()
        if not val:
            return
        if "*" in val or re.search(r"[\r\n,=\s@]", val):
            raise ValueError(f"Rejected invalid or wildcard host SAN: {raw_host!r}")
        if val.startswith("[") and val.endswith("]"):
            val = val[1:-1]
        try:
            ip_obj = ipaddress.ip_address(val)
        except ValueError:
            if not SAFE_DNS_RE.fullmatch(val):
                raise ValueError(f"Rejected invalid DNS host SAN: {raw_host!r}") from None
            if val == "localhost":
                include_loopback = True
            if val not in dns_entries:
                dns_entries.append(val)
        else:
            if ip_obj.is_loopback:
                include_loopback = True
            norm_ip = str(ip_obj)
            if norm_ip not in ip_entries:
                ip_entries.append(norm_ip)

    for raw_url in urls:
        cleaned = (raw_url or "").strip()
        if not cleaned:
            continue
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid node URL for SAN binding: {raw_url!r}")
        _add_host(parsed.hostname)

    for raw_host in extra_hosts:
        _add_host(raw_host)

    clean_node_id = (node_id or "").strip().lower()
    if clean_node_id:
        if "*" in clean_node_id or not SAFE_DNS_RE.fullmatch(clean_node_id):
            raise ValueError(f"Rejected invalid node_id for SAN binding: {node_id!r}")
        if clean_node_id == "localhost":
            include_loopback = True
        if clean_node_id not in dns_entries:
            dns_entries.append(clean_node_id)

    if include_loopback:
        if "localhost" not in dns_entries:
            dns_entries.insert(0, "localhost")
        for lb_ip in ("127.0.0.1", "::1"):
            if lb_ip not in ip_entries:
                ip_entries.append(lb_ip)

    san_list: list[x509.GeneralName] = [x509.DNSName(d) for d in dns_entries]
    san_list.extend(x509.IPAddress(ipaddress.ip_address(ip)) for ip in ip_entries)
    if not san_list:
        raise ValueError("Node SAN list must contain at least one valid DNS or IP SAN")
    cn = (clean_node_id or (dns_entries[0] if dns_entries else ip_entries[0]))[:64]
    return cn, san_list


def sign_agent_csr(
    csr_pem: str,
    *,
    certs_dir: Path | None = None,
    days: int = 825,
    node_id: str = "",
    allowed_urls: Sequence[str] | None = None,
    allowed_hosts: Sequence[str] | None = None,
) -> tuple[str, str, str]:
    """Validate a worker PKCS#10 CSR and sign it with the Cluster Root CA.

    When `allowed_urls` or `allowed_hosts` is provided, caller-claimed CSR SANs/CN are
    ignored and replaced strictly with server-authoritative node-bound SANs.
    Returns `(agent_cert_pem, ca_bundle_pem, not_after_iso)`.
    """
    raw = csr_pem.strip().encode("utf-8")
    if not raw:
        raise ValueError("Empty CSR PEM")
    csr = x509.load_pem_x509_csr(raw)
    if not csr.is_signature_valid:
        raise ValueError("CSR signature verification failed")

    if allowed_urls is not None or allowed_hosts is not None:
        # Always reject malformed/wildcard CSR SANs before substituting server-authoritative SANs
        _sanitize_csr_sans(csr)
        cn, san_list = build_node_san_list(
            node_id=node_id,
            urls=allowed_urls or (),
            extra_hosts=allowed_hosts or (),
        )
    else:
        san_list = _sanitize_csr_sans(csr)
        cn = node_id.strip()[:64] or "splitch-agent"
        if not node_id.strip():
            for attr in csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
                cand = str(attr.value).strip()
                if cand and not re.search(r"[\r\n]", cand):
                    cn = cand[:64]
                    break

    ca_cert_path, ca_key_path, _ = ensure_cluster_ca(certs_dir)
    ca_key, ca_cert = _load_key_and_cert(ca_key_path, ca_cert_path)
    leaf = _sign_leaf_cert(
        ca_key=ca_key,
        ca_cert=ca_cert,
        subject_cn=cn,
        public_key=csr.public_key(),
        san_list=san_list,
        days=days,
    )
    cert_pem = leaf.public_bytes(serialization.Encoding.PEM).decode("utf-8")
    ca_pem = ca_cert_path.read_text(encoding="utf-8")
    return cert_pem, ca_pem, leaf.not_valid_after_utc.isoformat()


def generate_self_signed_cert(
    *,
    cert_path: Path | None = None,
    key_path: Path | None = None,
    domains: list[str] | None = None,
    ips: list[str] | None = None,
    days: int = 825,
    force: bool = False,
) -> tuple[Path, Path]:
    """Generate a pure-Python ECDSA P-256 self-signed X.509 certificate with full SANs."""
    certs_dir = _ensure_certs_dir()
    cert_file = (cert_path or (certs_dir / "splitch-selfsigned.crt")).expanduser().resolve()
    key_file = (key_path or (certs_dir / "splitch-selfsigned.key")).expanduser().resolve()
    if cert_file.exists() and key_file.exists() and not force:
        _chmod_private(key_file)
        return cert_file, key_file

    cn, san_list = _collect_san_names(domains=domains, ips=ips)
    priv = ec.generate_private_key(ec.SECP256R1())
    now = _utc_now()
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, cn),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Splitch Local AI"),
        ]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(priv.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=max(1, min(days, 3650))))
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
        .add_extension(x509.SubjectAlternativeName(san_list), critical=False)
        .sign(priv, hashes.SHA256())
    )
    _write_key_and_cert(key_file, priv, cert_file, cert)
    return cert_file, key_file


def find_letsencrypt_cert(domain: str) -> tuple[Path, Path] | None:
    """Locate existing Let's Encrypt certbot or Splitch-managed ACME cert/key for `domain`."""
    clean = domain.strip().lower()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        return None
    candidates = [
        (
            Path(f"/etc/letsencrypt/live/{clean}/fullchain.pem"),
            Path(f"/etc/letsencrypt/live/{clean}/privkey.pem"),
        ),
        (
            default_certs_dir() / "letsencrypt" / clean / "fullchain.pem",
            default_certs_dir() / "letsencrypt" / clean / "privkey.pem",
        ),
    ]
    for cert_p, key_p in candidates:
        if cert_p.is_file() and key_p.is_file():
            return cert_p, key_p
    return None


def issue_letsencrypt_cert(
    domain: str,
    *,
    email: str,
    method: str = "standalone",
    webroot: str | None = None,
    staging: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Issue or renew a Let's Encrypt certificate via `certbot`."""
    clean = domain.strip().lower()
    if not DOMAIN_RE.fullmatch(clean):
        raise ValueError(f"Invalid domain name for Let's Encrypt: {domain!r}")
    if "@" not in email or len(email.strip()) < 5:
        raise ValueError("A valid --email address is required by Let's Encrypt ACME")

    certbot = shutil.which("certbot")
    cmd: list[str] = [
        certbot or "certbot",
        "certonly",
        "--non-interactive",
        "--agree-tos",
        "--email",
        email.strip(),
        "-d",
        clean,
    ]
    if method == "webroot":
        if not webroot:
            raise ValueError("--webroot path is required when --method=webroot")
        cmd.extend(["--webroot", "-w", str(Path(webroot).expanduser())])
    else:
        cmd.append("--standalone")
    if staging:
        cmd.append("--staging")

    cert_path = Path(f"/etc/letsencrypt/live/{clean}/fullchain.pem")
    key_path = Path(f"/etc/letsencrypt/live/{clean}/privkey.pem")

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "command": " ".join(cmd),
            "certfile": str(cert_path),
            "keyfile": str(key_path),
        }

    if not certbot:
        raise RuntimeError(
            "certbot not found on PATH. Install certbot (e.g. `sudo apt install certbot` / "
            "`brew install certbot`) or terminate Let's Encrypt via Caddy / Nginx / Traefik."
        )

    proc = run_hidden(cmd, capture_output=True, text=True, timeout=180.0, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"certbot failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[-600:]}"
        )
    return {
        "ok": True,
        "dry_run": False,
        "command": " ".join(cmd),
        "certfile": str(cert_path),
        "keyfile": str(key_path),
    }


def inspect_certificate(cert_path: Path) -> dict[str, Any]:
    """Return parsed X.509 certificate metadata via pure-Python `cryptography.x509`."""
    if not cert_path.is_file():
        return {"exists": False, "path": str(cert_path)}
    info: dict[str, Any] = {"exists": True, "path": str(cert_path)}
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    except (OSError, ValueError) as exc:
        info["error"] = str(exc)
        return info
    info["subject"] = cert.subject.rfc4514_string()
    info["issuer"] = cert.issuer.rfc4514_string()
    info["not_before"] = cert.not_valid_before_utc.isoformat()
    info["not_after"] = cert.not_valid_after_utc.isoformat()
    with contextlib.suppress(x509.ExtensionNotFound):
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        info["is_ca"] = bool(bc.ca)
    with contextlib.suppress(x509.ExtensionNotFound):
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        parts = [f"DNS:{d}" for d in san.get_values_for_type(x509.DNSName)]
        parts.extend(f"IP Address:{ip}" for ip in san.get_values_for_type(x509.IPAddress))
        if parts:
            info["san"] = ", ".join(parts)
    return info


def resolve_tls_files(
    *,
    certfile: str | None = None,
    keyfile: str | None = None,
    letsencrypt_domain: str | None = None,
    self_signed: bool = True,
    behind_proxy: bool = False,
    role: Literal["router", "agent"] = "router",
) -> tuple[str | None, str | None]:
    """Resolve effective `(ssl_certfile, ssl_keyfile)` from CLI flags, env vars, or defaults."""
    eff_cert = (certfile or os.getenv("SPLITCH_TLS_CERT", "")).strip()
    eff_key = (keyfile or os.getenv("SPLITCH_TLS_KEY", "")).strip()
    if eff_cert or eff_key:
        if not (eff_cert and eff_key):
            raise ValueError("Both TLS certificate and private key must be provided together")
        cp = Path(eff_cert).expanduser()
        kp = Path(eff_key).expanduser()
        if not cp.is_file():
            raise FileNotFoundError(f"TLS certificate not found: {cp}")
        if not kp.is_file():
            raise FileNotFoundError(f"TLS private key not found: {kp}")
        return str(cp), str(kp)

    le_dom = (letsencrypt_domain or os.getenv("SPLITCH_LETSENCRYPT_DOMAIN", "")).strip()
    if le_dom:
        found = find_letsencrypt_cert(le_dom)
        if not found:
            raise FileNotFoundError(
                f"No Let's Encrypt cert found for '{le_dom}'. "
                f"Run `splitch tls letsencrypt {le_dom} --email you@example.com` first."
            )
        return str(found[0]), str(found[1])

    env_proxy = os.getenv("SPLITCH_BEHIND_PROXY", "").strip().lower() in ("1", "true", "yes")
    if behind_proxy or env_proxy:
        return None, None

    if role == "agent":
        certs_dir = default_certs_dir()
        agent_cert = certs_dir / "agent.crt"
        agent_key = certs_dir / "agent.key"
        if agent_cert.is_file() and agent_key.is_file():
            _chmod_private(agent_key)
            return str(agent_cert), str(agent_key)
        # Co-located router + agent on the same host: auto-sign agent.crt from local Cluster CA.
        ca_cert = certs_dir / "cluster-ca.pem"
        ca_key = certs_dir / "cluster-ca.key"
        if ca_cert.is_file() and ca_key.is_file():
            _, csr_pem = generate_agent_csr(key_path=agent_key, node_id=socket.gethostname())
            signed_pem, _, _ = sign_agent_csr(csr_pem, certs_dir=certs_dir)
            agent_cert.write_text(signed_pem, encoding="utf-8")
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    os.chmod(agent_cert, 0o644)
            return str(agent_cert), str(agent_key)

    env_self = os.getenv("SPLITCH_TLS_SELF_SIGNED", "").strip().lower() in ("1", "true", "yes")
    if self_signed or env_self:
        if role == "router":
            cp, kp, _ = ensure_router_cert()
            return str(cp), str(kp)
        cp, kp = generate_self_signed_cert()
        return str(cp), str(kp)

    return None, None


def ensure_tls_cert(
    *,
    force: bool = False,
    rotate_ca: bool = False,
) -> tuple[Path, Path, bool]:
    """Ensure Cluster Root CA + CA-signed router cert exist; returns `(cert, key, created_or_rotated)`."""
    if rotate_ca:
        ensure_cluster_ca(force=True)
    return ensure_router_cert(force=force or rotate_ca)


_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def get_cluster_ca_path_and_sha256(
    certs_dir: Path | None = None,
) -> tuple[Path, str] | None:
    """Return `(ca_path, sha256_hex)` for the active public Cluster CA cert, or `None`."""
    d = (certs_dir or default_certs_dir()).expanduser()
    for name in ("cluster-ca.pem", "ca.crt", "splitch-selfsigned.crt"):
        candidate = d / name
        if not candidate.is_file():
            continue
        try:
            pem = candidate.read_bytes()
            if b"PRIVATE KEY" in pem:
                continue
            cert = x509.load_pem_x509_certificate(pem)
            digest = cert.fingerprint(hashes.SHA256()).hex().lower()
            return candidate, digest
        except (OSError, ValueError):
            continue
    return None


def get_server_cert_spki_pin_b64(cert_path: Path) -> str:
    """Return base64-encoded SHA-256 of SubjectPublicKeyInfo DER (for `curl --pinnedpubkey`)."""
    pem = cert_path.read_bytes()
    cert = x509.load_pem_x509_certificate(pem)
    spki = cert.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")


def fetch_and_verify_cluster_ca(
    router_url: str,
    expected_sha256: str,
    dest_path: Path,
    *,
    timeout: float = 10.0,
) -> Path:
    """Download `<router_url>/ca.crt`, verify exact DER SHA-256 digest (fail closed), and write atomically."""
    import httpx

    clean_sha = (expected_sha256 or "").strip().lower()
    if not _HEX_SHA256_RE.fullmatch(clean_sha):
        raise ValueError("expected_sha256 must be a 64-character hexadecimal SHA-256 digest")

    url = f"{router_url.rstrip('/')}/ca.crt"
    # Bootstrapping a private CA requires fetching /ca.crt before trusting it;
    # security is enforced by exact DER SHA-256 match immediately below (fail closed).
    verify_ctx: bool | ssl.SSLContext = False
    if url.startswith("https://"):
        verify_ctx = False
    resp = httpx.get(url, verify=verify_ctx, timeout=timeout)
    if resp.status_code != 200:
        raise ValueError(f"Failed to download CA cert from {url} (HTTP {resp.status_code})")

    pem = resp.content
    if b"PRIVATE KEY" in pem:
        raise ValueError("Refusing CA payload containing private key material")
    cert = x509.load_pem_x509_certificate(pem)
    actual_sha = cert.fingerprint(hashes.SHA256()).hex().lower()
    if not hashlib.sha256(actual_sha.encode()).digest() == hashlib.sha256(clean_sha.encode()).digest():
        raise ValueError(
            f"Cluster CA SHA-256 mismatch (expected {clean_sha}, got {actual_sha})"
        )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
    tmp_path.write_bytes(pem)
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o644)
    os.replace(tmp_path, dest_path)
    return dest_path
