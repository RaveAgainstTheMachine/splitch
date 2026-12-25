# Splitch Security Invariants

These are non-negotiable. They apply to every configuration, **including local-only, single-machine, keyless setups**. Each invariant names the test or gate that enforces it; an invariant without an enforcing test is not finished.

## Why "local only" is not a trust boundary

`127.0.0.1` is reachable by every web page open in the user's browser, by every local process, and by every other local account on a shared machine. A localhost service has *ambient authority*: requests arrive pre-trusted. Browsers will happily send cross-origin requests to it. So local-only setups get the same protections as exposed ones; the only thing "local" buys is not needing a login prompt.

## The invariants

1. **The default config is the secure config.** Safety must not depend on the user setting an API key, a policy, or a flag. If a safe mode needs opt-in, the design is wrong.
   *Enforced by:* tests run against the keyless default, not only the hardened one.

2. **Ambient authority is always CSRF-checked.** Any state-changing request (POST/PUT/PATCH/DELETE) authenticated by loopback trust (`open`) or a session cookie must come from an allowed origin, must not be cross-site per Fetch Metadata, and must not use browser-simple content types (`text/plain`, `application/x-www-form-urlencoded`). Header-credentialed requests are exempt because browsers cannot attach them cross-origin without a preflight.
   *Enforced by:* `tests/test_csrf_guard.py` (sweeps every mutating operation in the OpenAPI schema; a new route is covered automatically).

3. **Every new route is swept automatically.** Route coverage is generated from `app.openapi()`, never hand-listed. The auth matrix is: auth kind (open / header / cookie) × Origin (same / foreign / null / absent) × content type (json / text/plain / none).
   *Enforced by:* `tests/test_auth_matrix.py` + `tests/test_csrf_guard.py`; CI fails if the sweep finds fewer routes than a floor.

4. **Dangerous capabilities are gated, in code, in one place.** Process spawning (MCP, `run_command`), self-update/rollback, file writes outside the data dir, engine/binary installs and any outbound send of user data each require (a) authenticated, CSRF-checked access and (b) either explicit human approval or an explicit, documented policy that grants it.
   *Enforced by:* a capability list in code with a test that every route/tool touching it is in the list.

5. **All tool, web, MCP, vision and vault output is untrusted data.** Text from those sources may not authorize anything and taints the turn. Once a turn is tainted, any outbound-capable tool (`web_fetch`, MCP network tools, git push, …) requires approval, regardless of URL shape. Taint tracking covers *every* source of local or third-party data, not only `read_file`.
   *Enforced by:* leak-channel tests (path, subdomain, query, header, body, MCP argument) and `tests/test_vault_security.py`.

6. **Fail closed.** Sandbox unavailable → refuse to run commands. Signature or digest mismatch → refuse to install or update. Unknown policy value → deny. Bound workspace node offline → pause tool execution (never silently fall back to another node). A missing check never counts as a passing check; it is reported as "unverified".
   *Enforced by:* negative tests for each (missing `bwrap`, bad digest, unsigned commit, `tests/test_workspace_binding_and_acl.py`).

7. **Verify what you install and what you run.** Binaries are pinned and digest-verified. Updates resolve to a SHA, verify *that* SHA, then fast-forward to *that* SHA (no re-fetch between verify and apply). Source-built engines pin a tagged commit.

8. **Destructive operations check state first.** Anything that can discard user work (rollback, `reset --hard`, bulk delete, cache clear) refuses on a dirty/unsaved state unless explicitly forced.

9. **Secrets never travel in URLs, logs or responses.** Keys live in the vault. WebSockets use short-lived tickets, not the API key in a query string. Logs, vault reads/searches, and error messages are redacted.
   *Enforced by:* `tests/test_secrets.py`, `tests/test_vault_security.py`.

10. **Network exposure requires authentication.** Binding a non-loopback address without an API key (or hash) is refused unless an explicit, loudly named override is set. Reverse-proxy trust (`X-Forwarded-*`) applies only to configured proxies.

11. **Security-relevant code gets independent review.** Auth, approvals, the sandbox, the updater, the installer, secrets, vault, and workspace ACLs are reviewed by a human or a different model family than the one that wrote them, and changes ship with adversarial tests written from the spec before seeing the diff.
    *Enforced by:* `scripts/check-release-gate.sh` (blocks auto-merge to `main` on sensitive paths without a recorded `Reviewed-By:` trailer).

12. **Disclosure path exists.** `SECURITY.md` lists a private reporting address, supported versions and expected response time.

## Gates to maintain in `scripts/preflight.sh` / CI

- Fail if any mutating route is reachable cross-origin in keyless mode (`tests/test_csrf_guard.py`).
- Fail if the OpenAPI sweep covers fewer than N mutating routes (guards against the sweep silently shrinking).
- Fail if sensitive paths change since `main` without a recorded `Reviewed-By:` trailer (`scripts/check-release-gate.sh`).
- Fail if a route is added to the capability list's domain (spawn, update, install, outbound) without an entry in the capability test.
- Dependency audit (`npm audit`, OSV for Python) on every PR.

## Quick self-test before every release

1. Start a keyless router on localhost. From a page on another origin, try `fetch()` POSTs (`text/plain`, no-cors, form-encoded) at `/v1/*`, `/api/system/*`, `/api/mcp/*`. All must be refused.
2. Ask the agent to read a secret and then fetch a URL containing it; approval must be required.
3. Run an update with a dirty working tree and with an unsigned commit; both must refuse.
4. Remove `bwrap`; command execution must refuse, not fall back.
