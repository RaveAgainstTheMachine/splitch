"""Independent CI protocol tests for scripts/bench_compare.py and scripts/bench_kv_resume.py."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


class _BenchLoopbackServer:
    """Real loopback HTTP server implementing Splitch SSE, status, control, and KV endpoints."""

    def __init__(
        self,
        *,
        expected_api_key: str = "",
        force_error: bool = False,
        reasoning_field: str | None = None,
        omit_usage: bool = False,
        save_ok_false_error: str | None = None,
        restore_ok_false_error: str | None = None,
        fenced_json: bool = False,
    ) -> None:
        self.expected_api_key = expected_api_key
        self.force_error = force_error
        self.reasoning_field = reasoning_field
        self.omit_usage = omit_usage
        self.save_ok_false_error = save_ok_false_error
        self.restore_ok_false_error = restore_ok_false_error
        self.fenced_json = fenced_json
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.gaming_mode = False
        self.gaming_mode_history: list[bool] = []

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _check_auth(self) -> bool:
                if not parent.expected_api_key:
                    return True
                expected = f"Bearer {parent.expected_api_key}"
                if self.headers.get("Authorization") != expected:
                    self._send_json(401, {"detail": "unauthorized"})
                    return False
                return True

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))

            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_sse(self, node_id: str, model: str, chunks: list[dict[str, Any]]) -> None:
                lines: list[bytes] = []
                for chunk in chunks:
                    lines.append(f"data: {json.dumps(chunk)}\n\n".encode())
                lines.append(b"data: [DONE]\n\n")
                payload = b"".join(lines)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("x-splitch-node", node_id)
                self.send_header("x-splitch-model", model)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                with parent.lock:
                    parent.calls.append(("GET", path, None))
                if parent.force_error:
                    self._send_json(500, {"error": "forced server error"})
                    return
                if not self._check_auth():
                    return
                if path == "/api/status":
                    self._send_json(
                        200,
                        {
                            "version": "0.60.0",
                            "nodes": [
                                {
                                    "node_id": "pc",
                                    "role": "primary",
                                    "online": True,
                                    "telemetry": {
                                        "gpu_name": "RTX 4090",
                                        "vram_total_mb": 24576,
                                        "engine": "llama-server",
                                    },
                                }
                            ],
                        },
                    )
                    return
                self._send_json(404, {"detail": "not found"})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                body = self._read_json()
                with parent.lock:
                    parent.calls.append(("POST", path, body))
                if parent.force_error:
                    self._send_json(500, {"error": "forced server error"})
                    return
                if not self._check_auth():
                    return

                if path == "/api/control":
                    mode = bool(body.get("gaming_mode"))
                    with parent.lock:
                        parent.gaming_mode = mode
                        parent.gaming_mode_history.append(mode)
                    self._send_json(200, {"gaming_mode": mode})
                    return

                if path.startswith("/api/kv/nodes/") and path.endswith("/save"):
                    if parent.save_ok_false_error is not None:
                        self._send_json(
                            200,
                            {"ok": False, "error": parent.save_ok_false_error},
                        )
                        return
                    self._send_json(
                        200,
                        {"ok": True, "size_bytes": 10 * 1024 * 1024, "elapsed_ms": 12.5},
                    )
                    return

                if path.startswith("/api/kv/nodes/") and path.endswith("/restore"):
                    if parent.restore_ok_false_error is not None:
                        self._send_json(
                            200,
                            {"ok": False, "error": parent.restore_ok_false_error},
                        )
                        return
                    self._send_json(200, {"ok": True, "elapsed_ms": 4.2})
                    return

                if path.startswith("/api/nodes/") and path.endswith("/models/unload"):
                    self._send_json(200, {"ok": True})
                    return

                if path == "/v1/chat/completions":
                    with parent.lock:
                        active_node = "standby" if parent.gaming_mode else "pc"
                    model = str(body.get("model") or "test-m")
                    messages = body.get("messages") or []
                    last_content = str((messages[-1] if messages else {}).get("content") or "")

                    if "tools" in body:
                        chunks = [
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": 0,
                                                    "id": "call_1",
                                                    "type": "function",
                                                    "function": {
                                                        "name": "get_node_vram",
                                                        "arguments": '{"node_id":"gpu-rig","unit":"gb"}',
                                                    },
                                                }
                                            ]
                                        }
                                    }
                                ]
                            },
                            {
                                "choices": [],
                                "usage": {"prompt_tokens": 24, "completion_tokens": 10},
                            },
                        ]
                    elif "ONLY a valid JSON object" in last_content:
                        json_content = '{"status":"ok","node":"gpu-rig","score":1}'
                        if parent.fenced_json:
                            json_content = f"```json\n{json_content}\n```"
                        chunks = [
                            {
                                "choices": [
                                    {
                                        "delta": {
                                            "content": json_content
                                        }
                                    }
                                ]
                            },
                            {
                                "choices": [],
                                "usage": {"prompt_tokens": 20, "completion_tokens": 12},
                            },
                        ]
                    else:
                        # Single-message cold prefill takes longer than multi-turn warm/branch.
                        time.sleep(0.025 if len(messages) == 1 else 0.003)
                        if parent.reasoning_field:
                            r_key = parent.reasoning_field
                            if "p95 latency" in last_content:
                                # Reasoning-only stream (no delta.content at all)
                                chunks = [
                                    {"choices": [{"delta": {r_key: "R" * 40}}]},
                                ]
                            else:
                                chunks = [
                                    {"choices": [{"delta": {r_key: "R" * 40}}]},
                                    {"choices": [{"delta": {"content": "C" * 12}}]},
                                ]
                        else:
                            chunks = [
                                {
                                    "choices": [
                                        {"delta": {"content": "KV cache stores attention state. "}}
                                    ]
                                },
                                {"choices": [{"delta": {"content": "vram_free_mb=16384."}}]},
                            ]
                        if not parent.omit_usage:
                            chunks.append(
                                {
                                    "choices": [],
                                    "usage": {"prompt_tokens": 32, "completion_tokens": 14},
                                }
                            )

                    self._send_sse(active_node, model, chunks)
                    return

                self._send_json(404, {"detail": "not found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


@contextmanager
def _running_server(
    *,
    expected_api_key: str = "",
    force_error: bool = False,
    reasoning_field: str | None = None,
    omit_usage: bool = False,
    save_ok_false_error: str | None = None,
    restore_ok_false_error: str | None = None,
    fenced_json: bool = False,
) -> Iterator[_BenchLoopbackServer]:
    srv = _BenchLoopbackServer(
        expected_api_key=expected_api_key,
        force_error=force_error,
        reasoning_field=reasoning_field,
        omit_usage=omit_usage,
        save_ok_false_error=save_ok_false_error,
        restore_ok_false_error=restore_ok_false_error,
        fenced_json=fenced_json,
    )
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def test_bench_compare_success_protocol(tmp_path: Path) -> None:
    out_json = tmp_path / "compare.json"
    out_md = tmp_path / "compare.md"
    api_key = "test-bench-key-060"

    with _running_server(expected_api_key=api_key) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv.url,
                "--api-key",
                api_key,
                "--concurrency",
                "1,2",
                "--include-gaming-yield",
                "--out",
                str(out_json),
                "--md-out",
                str(out_md),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert out_json.is_file()
    assert out_md.is_file()

    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["version"] == "0.60.0"
    assert [s["alias"] for s in report["strategies"]] == ["auto", "heavy", "fast"]
    for strat in report["strategies"]:
        assert strat["ok_count"] == strat["total_count"] == 5
        assert strat["tool_eval_passed"] is True
        assert strat["json_eval_passed"] is True
        assert len(strat["concurrency"]) == 1
        assert strat["concurrency"][0]["concurrency"] == 2
        assert strat["concurrency"][0]["ok_count"] == 2

    assert srv.gaming_mode_history == [True, False]
    assert srv.gaming_mode is False
    assert report["gaming_yield"] is not None
    assert report["gaming_yield"]["yield_status_code"] == 200
    assert report["gaming_yield"]["recover_status_code"] == 200
    assert report["gaming_yield"]["yielded_node"] == "standby"

    md_text = out_md.read_text(encoding="utf-8")
    assert "Routing Strategy Comparison" in md_text
    assert "Gaming-Mode Yield & Recovery" in md_text


def test_bench_compare_http_500_exits_nonzero(tmp_path: Path) -> None:
    out_json = tmp_path / "compare_err.json"

    with _running_server(force_error=True) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv.url,
                "--out",
                str(out_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    assert proc.returncode == 1
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert all(s["ok_count"] == 0 for s in report["strategies"])


def test_bench_kv_resume_protocol_and_order(tmp_path: Path) -> None:
    out_json = tmp_path / "kv.json"
    out_md = tmp_path / "kv.md"
    api_key = "test-kv-key-060"

    with _running_server(expected_api_key=api_key) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_kv_resume.py"),
                "--url",
                srv.url,
                "--api-key",
                api_key,
                "--node",
                "pc",
                "--model",
                "test-m",
                "--contexts",
                "2048,4096",
                "--unload-between",
                "--test-trim-branch",
                "--out",
                str(out_json),
                "--md-out",
                str(out_md),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert out_json.is_file()
    assert out_md.is_file()

    kv_ops = [
        path
        for method, path, _ in srv.calls
        if method == "POST"
        and path
        in {
            "/api/kv/nodes/pc/save",
            "/api/nodes/pc/models/unload",
            "/api/kv/nodes/pc/restore",
        }
    ]
    assert kv_ops == [
        "/api/kv/nodes/pc/save",
        "/api/nodes/pc/models/unload",
        "/api/kv/nodes/pc/restore",
        "/api/kv/nodes/pc/save",
        "/api/nodes/pc/models/unload",
        "/api/kv/nodes/pc/restore",
    ]

    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["node_id"] == "pc"
    assert report["model"] == "test-m"
    results = report["results"]
    assert [r["context_tokens"] for r in results] == [2048, 4096]
    for row in results:
        assert row["ok"] is True
        assert row["speedup_x"] is not None and row["speedup_x"] > 0
        assert row["size_mb"] == 10.0
        assert row["branch_ttft_ms"] is not None and row["branch_ttft_ms"] > 0

    md_text = out_md.read_text(encoding="utf-8")
    assert "xychart-beta" in md_text


def test_bench_kv_resume_http_500_exits_nonzero(tmp_path: Path) -> None:
    out_json = tmp_path / "kv_err.json"

    with _running_server(force_error=True) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_kv_resume.py"),
                "--url",
                srv.url,
                "--node",
                "pc",
                "--model",
                "test-m",
                "--contexts",
                "2048",
                "--out",
                str(out_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    assert proc.returncode == 1
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["results"][0]["ok"] is False


@pytest.mark.parametrize("reasoning_field", ["reasoning_content", "reasoning"])
def test_bench_compare_reasoning_ttft_and_estimated_tokens(
    tmp_path: Path,
    reasoning_field: str,
) -> None:
    out_json = tmp_path / f"compare_{reasoning_field}.json"

    with _running_server(reasoning_field=reasoning_field, omit_usage=True) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv.url,
                "--out",
                str(out_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    report = json.loads(out_json.read_text(encoding="utf-8"))
    for strat in report["strategies"]:
        runs_by_id = {r["id"]: r for r in strat["runs"]}
        # Reasoning-only stream (40 chars reasoning, 0 chars content, no usage chunk)
        code_run = runs_by_id["medium_code"]
        assert code_run["ok"] is True
        assert code_run["ttft_ms"] is not None and code_run["ttft_ms"] > 0
        assert code_run["completion_tokens"] == 10
        assert code_run["tokens_per_sec"] is not None and code_run["tokens_per_sec"] > 0

        # Reasoning + content stream (40 chars reasoning + 12 chars content = 52 // 4 = 13)
        qa_run = runs_by_id["short_qa"]
        assert qa_run["ok"] is True
        assert qa_run["ttft_ms"] is not None and qa_run["ttft_ms"] > 0
        assert qa_run["completion_tokens"] == 13


@pytest.mark.parametrize("reasoning_field", ["reasoning_content", "reasoning"])
def test_bench_kv_resume_reasoning_ttft(
    tmp_path: Path,
    reasoning_field: str,
) -> None:
    out_json = tmp_path / f"kv_{reasoning_field}.json"

    with _running_server(reasoning_field=reasoning_field, omit_usage=True) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_kv_resume.py"),
                "--url",
                srv.url,
                "--node",
                "pc",
                "--model",
                "test-m",
                "--contexts",
                "2048",
                "--test-trim-branch",
                "--out",
                str(out_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    row = json.loads(out_json.read_text(encoding="utf-8"))["results"][0]
    assert row["ok"] is True
    assert row["cold_ttft_ms"] is not None and row["cold_ttft_ms"] > 0
    assert row["warm_ttft_ms"] is not None and row["warm_ttft_ms"] > 0
    assert row["branch_ttft_ms"] is not None and row["branch_ttft_ms"] > 0


def test_bench_kv_resume_http_200_ok_false_surfaces_error(tmp_path: Path) -> None:
    save_json = tmp_path / "kv_save_fail.json"
    with _running_server(save_ok_false_error="slot busy on save") as srv:
        proc_save = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_kv_resume.py"),
                "--url",
                srv.url,
                "--node",
                "pc",
                "--model",
                "test-m",
                "--contexts",
                "2048",
                "--out",
                str(save_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc_save.returncode == 1
    save_row = json.loads(save_json.read_text(encoding="utf-8"))["results"][0]
    assert save_row["ok"] is False
    assert "slot busy on save" in (save_row["error"] or "")
    assert not any(path.endswith("/restore") for _, path, _ in srv.calls)

    restore_json = tmp_path / "kv_restore_fail.json"
    with _running_server(restore_ok_false_error="checkpoint corrupt on restore") as srv_res:
        proc_res = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_kv_resume.py"),
                "--url",
                srv_res.url,
                "--node",
                "pc",
                "--model",
                "test-m",
                "--contexts",
                "2048",
                "--out",
                str(restore_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc_res.returncode == 1
    res_row = json.loads(restore_json.read_text(encoding="utf-8"))["results"][0]
    assert res_row["ok"] is False
    assert "checkpoint corrupt on restore" in (res_row["error"] or "")
    assert res_row["warm_ttft_ms"] is None


def test_bench_compare_warmup_default_and_no_warmup_flag(tmp_path: Path) -> None:
    out_default = tmp_path / "compare_warmup.json"
    with _running_server() as srv:
        proc_default = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv.url,
                "--out",
                str(out_default),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc_default.returncode == 0, f"stderr={proc_default.stderr}\nstdout={proc_default.stdout}"
    chat_calls = [
        body
        for method, path, body in srv.calls
        if method == "POST" and path == "/v1/chat/completions" and body is not None
    ]
    assert len(chat_calls) == 17
    assert [(c["model"], c["messages"][-1]["content"], c["max_tokens"]) for c in chat_calls[:2]] == [
        ("heavy", "Reply with OK.", 8),
        ("fast", "Reply with OK.", 8),
    ]
    assert chat_calls[2]["model"] == "auto"

    out_skip = tmp_path / "compare_no_warmup.json"
    with _running_server() as srv_skip:
        proc_skip = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv_skip.url,
                "--no-warmup",
                "--out",
                str(out_skip),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc_skip.returncode == 0, f"stderr={proc_skip.stderr}\nstdout={proc_skip.stdout}"
    skip_calls = [
        body
        for method, path, body in srv_skip.calls
        if method == "POST" and path == "/v1/chat/completions" and body is not None
    ]
    assert len(skip_calls) == 15
    assert all(c["messages"][-1]["content"] != "Reply with OK." for c in skip_calls)
    assert skip_calls[0]["model"] == "auto"


def test_bench_compare_fenced_json_passes(tmp_path: Path) -> None:
    out_json = tmp_path / "compare_fenced.json"
    with _running_server(fenced_json=True) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv.url,
                "--no-warmup",
                "--out",
                str(out_json),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    report = json.loads(out_json.read_text(encoding="utf-8"))
    for strat in report["strategies"]:
        assert strat["json_eval_passed"] is True
        json_run = next(r for r in strat["runs"] if r["id"] == "json_eval")
        assert json_run["check_passed"] is True


def test_bench_compare_concurrency_scaling_markdown(tmp_path: Path) -> None:
    out_md_scaled = tmp_path / "compare_scaled.md"
    with _running_server() as srv:
        proc_scaled = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv.url,
                "--no-warmup",
                "--concurrency",
                "1,2",
                "--md-out",
                str(out_md_scaled),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc_scaled.returncode == 0, f"stderr={proc_scaled.stderr}\nstdout={proc_scaled.stdout}"
    md_scaled = out_md_scaled.read_text(encoding="utf-8")
    assert "### Concurrency Scaling" in md_scaled
    assert "| Strategy | Streams | OK | Avg TTFT | Aggregate Speed | Wall Time |" in md_scaled
    assert "| **Splitch Auto** (`auto`) | 2 | 2/2 |" in md_scaled
    assert "| **Always-Largest** (`heavy`) | 2 | 2/2 |" in md_scaled
    assert "| **Always-Fastest** (`fast`) | 2 | 2/2 |" in md_scaled

    out_md_single = tmp_path / "compare_single.md"
    with _running_server() as srv_single:
        proc_single = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                srv_single.url,
                "--no-warmup",
                "--concurrency",
                "1",
                "--md-out",
                str(out_md_single),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc_single.returncode == 0, f"stderr={proc_single.stderr}\nstdout={proc_single.stdout}"
    assert "### Concurrency Scaling" not in out_md_single.read_text(encoding="utf-8")


def test_bench_compare_raw_engine_baseline_and_overhead(tmp_path: Path) -> None:
    out_json = tmp_path / "raw_compare.json"
    out_md = tmp_path / "raw_compare.md"

    with _running_server() as router_srv, _running_server() as raw_srv:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "bench_compare.py"),
                "--url",
                router_srv.url,
                "--raw-engine-url",
                raw_srv.url,
                "--raw-model",
                "qwen3-27b",
                "--no-warmup",
                "--concurrency",
                "1,2",
                "--out",
                str(out_json),
                "--md-out",
                str(out_md),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["raw_engine_url"] == raw_srv.url
    rb = data["raw_baseline"]
    assert rb is not None
    assert rb["strategy"] == "Raw Engine (Direct)"
    assert rb["alias"] == "qwen3-27b"
    assert rb["ok_count"] == rb["total_count"] == 5
    assert rb["avg_ttft_ms"] is not None
    assert rb["avg_tok_s"] is not None
    assert len(rb["concurrency"]) == 1 and rb["concurrency"][0]["concurrency"] == 2

    ov = data["router_overhead"]
    assert ov is not None
    assert ov["raw_model"] == "qwen3-27b"
    assert ov["splitch_avg_ttft_ms"] is not None
    assert ov["raw_avg_ttft_ms"] is not None
    assert ov["ttft_delta_ms"] == round(ov["splitch_avg_ttft_ms"] - ov["raw_avg_ttft_ms"], 1)
    assert ov["tok_s_delta"] == round(ov["splitch_avg_tok_s"] - ov["raw_avg_tok_s"], 2)

    md = out_md.read_text(encoding="utf-8")
    assert "### Raw Engine Baseline & Router Overhead" in md
    assert "| **Raw Engine (Direct)** | `qwen3-27b` | 5/5 |" in md
    assert "Overhead vs Raw" in md
