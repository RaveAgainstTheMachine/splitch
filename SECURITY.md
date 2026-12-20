# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in Splitch, **please do not open a public GitHub issue**.

Report it privately using GitHub Security Advisories:
- **Advisory Form:** https://github.com/RaveAgainstTheMachine/splitch/security/advisories/new

Include:
1. Affected Splitch version and OS/engine configuration.
2. Reproduction steps or a minimal proof of concept.
3. Expected vs. actual behavior and potential impact.

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.55.x` and newer | Yes (security fixes) |
| `< 0.55.0` | No (please upgrade) |

## Response Timeline

- **Acknowledgement:** Within 72 hours.
- **Triage & Fix Plan:** Best-effort within 7 days for confirmed High/Critical issues.
- **Disclosure:** Coordinated after a patched release and CI verification are published.

## Core Security Invariants

Splitch applies the same baseline protections to single-machine localhost and multi-node LAN deployments:
- **Always-On Auth:** Router API key (`sp_...`, salted `scrypt` hash in `0600` storage) and Ed25519 agent signing keys are auto-generated at install/first boot if not supplied via environment variables.
- **HTTPS by Default:** Native ECDSA P-256 SAN TLS certificates are auto-generated and served by default (`--http` / `--behind-proxy` opt-out only for external TLS-terminating reverse proxies).
- **CSRF Defense in Depth:** Mutating `/v1/*`, `/api/*`, and `/infill` routes enforce `Origin`, `Sec-Fetch-Site: cross-site`, and reject browser-simple content types on ambient-authority requests.
- **Fail-Closed OS Command Sandbox:** Workspace tools are opt-in (`--enable-tools`). `run_command` defaults to `SPLITCH_CMD_SANDBOX=required` (`bwrap` on Linux, Seatbelt `sandbox-exec` on macOS) and fails closed to human approval if no sandbox is available.
- **Tainted Outbound Fetches & SSRF Protection:** `web_fetch` enforces turn taint tracking across local/command/MCP/`@` sources and pins resolved public IPs to prevent DNS rebinding.
- **Signed Requests & Safe Upgrades:** Router → agent calls and HITL tool approvals are signed with Ed25519; updates verify immutable commit SHAs and rollbacks refuse dirty working trees unless `--force` is passed.
- **Supply-Chain Verification:** Pinned `uv` and Node.js installer archives verify hardcoded SHA-256 digests; engine archives pass streaming traversal/link/zip-bomb checks (`safe_extract_archive`).

For full threat-model details, approval policy semantics, and troubleshooting, see [docs/wiki/Security-and-Troubleshooting.md](docs/wiki/Security-and-Troubleshooting.md).
