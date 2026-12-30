"""Cluster CA, self-signed TLS, Let's Encrypt, and agent CSR enrollment CLI commands."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import httpx

from backend.cli_commands.common import _guess_lan_ip, _slugify
from backend.desktop.shortcuts import resolve_desktop_api_key
from backend.shared.subproc import run_hidden
from backend.shared.tls import (
    default_certs_dir,
    ensure_router_cert,
    generate_agent_csr,
    inspect_certificate,
    issue_letsencrypt_cert,
)
from backend.shared.updater import _restart_active_services


def _cmd_tls(args: argparse.Namespace) -> int:
    if args.tls_cmd == "init":
        out_dir = Path(args.out_dir).expanduser() if args.out_dir else default_certs_dir()
        try:
            cert, key, _ = ensure_router_cert(
                certs_dir=out_dir,
                domains=args.domain or None,
                ips=args.ip or None,
                days=args.days,
                force=bool(args.force),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"[splitch] TLS init failed: {exc}", file=sys.stderr)
            return 1
        ca_cert = out_dir / "cluster-ca.pem"
        info = inspect_certificate(cert)
        print(f"  [ok] Cluster Root CA:    {ca_cert}")
        print(f"  [ok] Router Certificate: {cert}")
        print(f"  [ok] Private Key:        {key} (0600)")
        if info.get("san"):
            print(f"  [ok] SANs:               {info['san']}")
        if info.get("not_after"):
            print(f"  [ok] Valid Until:        {info['not_after']}")
        print(f"\nStart HTTPS directly:\n  splitch router --ssl-certfile {cert} --ssl-keyfile {key}")
        return 0

    if args.tls_cmd == "trust":
        out_dir = Path(args.out_dir).expanduser() if getattr(args, "out_dir", None) else default_certs_dir()
        ca_cert = out_dir / "cluster-ca.pem"
        if not ca_cert.is_file():
            try:
                ensure_router_cert(certs_dir=out_dir)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"[splitch] Failed to initialize Cluster CA: {exc}", file=sys.stderr)
                return 1
        if sys.platform == "win32":
            if os.getenv("SSH_CONNECTION") or os.getenv("SSH_TTY"):
                print(
                    "[splitch] Detected headless SSH session on Windows: `certutil -user -addstore Root` "
                    "requires an interactive desktop confirmation dialog.",
                    file=sys.stderr,
                )
                print(
                    f"  Run locally on the Windows desktop or from an elevated admin shell:\n"
                    f"    certutil -addstore Root \"{ca_cert}\"",
                    file=sys.stderr,
                )
                return 1
            certutil = shutil.which("certutil") or "certutil.exe"
            try:
                proc = run_hidden(
                    [certutil, "-user", "-addstore", "Root", str(ca_cert)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15.0,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                print(
                    "[splitch] certutil timed out waiting for the Windows Security Warning dialog. "
                    f"Run locally or from an elevated shell: certutil -addstore Root \"{ca_cert}\"",
                    file=sys.stderr,
                )
                return 1
            if proc.returncode != 0:
                print(f"[splitch] certutil failed: {proc.stderr or proc.stdout}", file=sys.stderr)
                return 1
            print(f"  [ok] Trusted Cluster Root CA in Windows CurrentUser\\Root store: {ca_cert}")
            return 0
        if sys.platform == "darwin":
            keychain = str(Path.home() / "Library" / "Keychains" / "login.keychain-db")
            proc = run_hidden(
                ["security", "add-trusted-cert", "-r", "trustRoot", "-k", keychain, str(ca_cert)],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if proc.returncode != 0:
                print(f"[splitch] security add-trusted-cert failed: {proc.stderr or proc.stdout}", file=sys.stderr)
                return 1
            print(f"  [ok] Trusted Cluster Root CA in macOS login keychain: {ca_cert}")
            return 0
        print(f"  Cluster Root CA: {ca_cert}")
        print(
            f"  Linux (Debian/Ubuntu): sudo cp {ca_cert} "
            "/usr/local/share/ca-certificates/splitch-ca.crt && sudo update-ca-certificates"
        )
        print(f"  Linux (Fedora/Arch):   sudo trust anchor {ca_cert}")
        return 0

    if args.tls_cmd == "letsencrypt":
        try:
            res = issue_letsencrypt_cert(
                args.domain,
                email=args.email,
                method=args.method,
                webroot=args.webroot,
                staging=bool(args.staging),
                dry_run=bool(args.dry_run),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"[splitch] Let's Encrypt error: {exc}", file=sys.stderr)
            return 1
        print(f"  [ok] Command:     {res['command']}")
        print(f"  [ok] Certificate: {res['certfile']}")
        print(f"  [ok] Private Key: {res['keyfile']}")
        print(f"\nStart Splitch with Let's Encrypt:\n  splitch router --letsencrypt-domain {args.domain}")
        return 0

    if args.tls_cmd == "enroll":
        import ssl as _ssl

        router_url = args.router_url.strip().rstrip("/")
        node_id = _slugify(args.node_id or platform.node().split(".")[0] or "worker")
        lan_ip = (args.advertise_host or "").strip() or _guess_lan_ip()
        api_key = (
            (args.api_key or "").strip()
            or os.getenv("SPLITCH_API_KEY", "").strip()
            or (resolve_desktop_api_key() or "")
        )
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        verify_opt: bool | _ssl.SSLContext = True
        if args.insecure:
            verify_opt = False
        elif (args.ca_bundle or "").strip():
            verify_opt = _ssl.create_default_context(cafile=args.ca_bundle.strip())
        try:
            cdir = default_certs_dir()
            key_path, csr_pem = generate_agent_csr(
                cdir / "agent.key",
                node_id=node_id,
                ips=[lan_ip] if lan_ip else None,
            )
            r = httpx.post(
                f"{router_url}/api/system/tls/sign-csr",
                json={"csr_pem": csr_pem, "node_id": node_id},
                headers=headers,
                verify=verify_opt,
                timeout=15.0,
            )
            r.raise_for_status()
            data = r.json()
            cert_pem = str(data.get("cert_pem") or "").strip()
            ca_pem = str(data.get("ca_bundle_pem") or "").strip()
            if not cert_pem or not ca_pem:
                raise RuntimeError("Router returned empty cert_pem or ca_bundle_pem")
            cert_path = cdir / "agent.crt"
            ca_path = cdir / "cluster-ca.pem"
            cert_path.write_text(cert_pem, encoding="utf-8")
            ca_path.write_text(ca_pem, encoding="utf-8")
            if os.name != "nt":
                os.chmod(cert_path, 0o644)
                os.chmod(ca_path, 0o644)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            print(f"[splitch] TLS enroll failed: {exc}", file=sys.stderr)
            return 1
        print(f"  [ok] Enrolled CA-signed cert: {cert_path}")
        print(f"  [ok] Private Key (local):     {key_path} (0600)")
        print(f"  [ok] Cluster Root CA saved:   {ca_path}")
        if not args.no_restart:
            restarted = _restart_active_services()
            if restarted:
                print(f"  [ok] Restarted services:      {', '.join(restarted)}")
        return 0

    # status
    cert_arg = getattr(args, "cert", None) or os.getenv("SPLITCH_TLS_CERT", "").strip()
    if cert_arg:
        target = Path(cert_arg).expanduser()
    else:
        cdir = default_certs_dir()
        candidates = (
            cdir / "router.crt",
            cdir / "agent.crt",
            cdir / "splitch-selfsigned.crt",
        )
        target = next((p for p in candidates if p.is_file()), cdir / "router.crt")
    info = inspect_certificate(target)
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    if not info.get("exists"):
        print(f"  [i] No certificate found at {target}")
        print("      Generate one with: splitch tls init")
        return 0
    print(f"  [ok] Path:        {info['path']}")
    if info.get("subject"):
        print(f"  [ok] Subject:     {info['subject']}")
    if info.get("issuer"):
        print(f"  [ok] Issuer:      {info['issuer']}")
    if info.get("san"):
        print(f"  [ok] SANs:        {info['san']}")
    if info.get("not_after"):
        print(f"  [ok] Expires:     {info['not_after']}")
    return 0
