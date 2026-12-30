"""Secret vault, API key rotation, and Ed25519 keypair management CLI command."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from backend.router.auth import (
    ensure_router_api_key,
    read_stored_router_api_key,
    rotate_router_api_key,
)
from backend.router.config import default_data_root
from backend.shared.secrets import (
    SecretVault,
    generate_ed25519_keypair,
    hash_secret_scrypt,
    hash_secret_sha256,
)


def _cmd_secret(args: argparse.Namespace) -> int:
    data_dir = Path(os.getenv("SPLITCH_DATA_DIR", str(default_data_root() / "data")))

    if args.secret_cmd == "hash":
        val = args.value
        if val is None:
            if sys.stdin.isatty():
                val = getpass.getpass("Enter secret to hash: ")
            else:
                val = sys.stdin.read().strip()
        if not val:
            print("[splitch] Secret value must not be empty.", file=sys.stderr)
            return 1
        hashed = hash_secret_sha256(val) if args.algo == "sha256" else hash_secret_scrypt(val)
        print(hashed)
        return 0

    if args.secret_cmd == "set":
        val = args.value
        if val is None:
            if sys.stdin.isatty():
                val = getpass.getpass(f"Enter secret value for '{args.name}': ")
            else:
                val = sys.stdin.read().strip()
        if not val:
            print("[splitch] Secret value must not be empty.", file=sys.stderr)
            return 1
        vault = SecretVault(data_dir)
        raw_hosts = getattr(args, "allowed_host", None)
        try:
            ref = vault.set(args.name, val, allowed_hosts=raw_hosts)
        except ValueError as exc:
            print(f"[splitch] {exc}", file=sys.stderr)
            return 1
        bound_hosts = vault.get_allowed_hosts(args.name)
        print(f"  ✓ Stored encrypted in {vault.vault_path} (AES-256-GCM)")
        print(f"  ✓ Reference: {ref}")
        if bound_hosts:
            print(f"  ✓ Allowed hosts: {', '.join(bound_hosts)}")
        return 0

    if args.secret_cmd == "list":
        vault = SecretVault(data_dir)
        names = vault.list_names()
        if not names:
            print("  (no secrets stored in vault)")
            return 0
        for name in names:
            hosts = vault.get_allowed_hosts(name)
            suffix = f" [allowed_hosts: {', '.join(hosts)}]" if hosts else ""
            print(f"  vault:{name}{suffix}")
        return 0

    if args.secret_cmd == "delete":
        vault = SecretVault(data_dir)
        if vault.delete(args.name):
            print(f"  ✓ Deleted vault:{args.name}")
            return 0
        print(f"[splitch] Secret '{args.name}' not found in vault.", file=sys.stderr)
        return 1

    if args.secret_cmd == "init-keys":
        raw_key, _, created_now = ensure_router_api_key(data_dir)
        priv_path, pub_compact = generate_ed25519_keypair(
            data_dir / "router_ed25519.pem",
            data_dir / "router_ed25519.pub",
            force=bool(getattr(args, "force", False)),
        )
        if created_now and raw_key:
            print(f"  ✓ Generated Router API Key (0600): {raw_key}")
        else:
            print(f"  ✓ Router API Key Hash Ready:      {data_dir / 'router_api_key.hash'}")
        print(f"  ✓ Router Private Key (0600):      {priv_path}")
        print(f"  ✓ Agent Public Key:               {pub_compact}")
        return 0

    if args.secret_cmd == "show-key":
        stored = read_stored_router_api_key(data_dir)
        if stored:
            print(stored)
            return 0
        if os.getenv("SPLITCH_API_KEY", "").strip() or os.getenv("SPLITCH_API_KEY_HASH", "").strip():
            print(
                "[splitch] API key is managed via SPLITCH_API_KEY / SPLITCH_API_KEY_HASH env var.",
                file=sys.stderr,
            )
            return 1
        print("[splitch] No stored API key found. Run `splitch secret init-keys` first.", file=sys.stderr)
        return 1

    if args.secret_cmd == "rotate-key":
        new_key, _ = rotate_router_api_key(data_dir)
        print(f"  ✓ Rotated Router API Key (0600): {new_key}")
        print("  Restart `splitch` or use Settings -> Security & System -> Rotate API Key to apply live.")
        return 0

    # init-agent-keys
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else data_dir
    priv_path, pub_compact = generate_ed25519_keypair(
        out_dir / "router_ed25519.pem",
        out_dir / "router_ed25519.pub",
        force=bool(args.force),
    )
    print(f"  ✓ Router Private Key (0600): {priv_path}")
    print(f"  ✓ Agent Public Key:          {pub_compact}")
    print("\nConfigure router (auto-loaded if placed in SPLITCH_DATA_DIR/router_ed25519.pem):")
    print(f"  export SPLITCH_ROUTER_PRIVATE_KEY={priv_path}")
    print("\nConfigure each worker agent (safe non-secret public key):")
    print(f"  export SPLITCH_ROUTER_PUBLIC_KEY={pub_compact}")
    return 0
