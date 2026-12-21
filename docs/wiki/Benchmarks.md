# Live Multi-Node Benchmarks (`v0.63.0`)

All numbers below were measured empirically on a live two-node **Splitch `v0.63.0`** cluster running `llama-server` (`b13547`) over CA-verified HTTPS. Zero synthetic or mocked numbers.

## Testbed Hardware

| Role | Hardware | Memory | Engine | Served Model |
| :--- | :--- | :--- | :--- | :--- |
| **Node A (Primary GPU)** | NVIDIA GeForce RTX 4090 | 24,564 MB VRAM | `llama-server` | `Qwen3.8-27B-UD-Q4_K_XL` (non-abliterated) |
| **Node B (Standby / Fast)** | Apple M4 | 12,288 MB Unified | `llama-server` | 9B Fast (`Q4_K_M`) |
| **Router Control Plane** | `splitch-router v0.63.0` | — | FastAPI + HTTP/2 | Cluster Root CA HTTPS + Alias Policy |

---

## 1. Routing Strategy Comparison (`scripts/bench_compare.py`)

Measured with 5 mixed prompts (Q&A, code, long prompt, tool call, structured JSON) across `auto`, `heavy`, and `fast`:

| Strategy | Alias | Completed | Avg TTFT | Avg Speed | Tool Eval | JSON Eval |
| :--- | :---: | :---: | ---: | ---: | :---: | :---: |
| **Splitch Auto** | `auto` | 5/5 | 7503.1 ms | 17.91 tok/s | PASS | FAIL |
| **Always-Largest** | `heavy` | 5/5 | **778.5 ms** | **49.13 tok/s** | **PASS** | **PASS** |
| **Always-Fastest** | `fast` | 5/5 | 1738.6 ms | 10.18 tok/s | PASS | FAIL |

*Notes:* Thinking models emit `reasoning_content` tokens before final `content`, which affects JSON-only adherence checks on strict single-shot prompts. `heavy` (`Qwen3.8-27B-UD-Q4_K_XL` on RTX 4090) passed both tool-calling and structured JSON evals.

---

## 2. Gaming-Mode Auto-Yield & Recovery (`Node A -> Node B -> Node A`)

Measured via `/api/control` (`gaming_mode` toggle) during `scripts/bench_compare.py --include-gaming-yield`:

| Phase | Control API Latency | Resolved Node | TTFT |
| :--- | :---: | :---: | :---: |
| **Gaming Mode ON (`yield`)** | **40.4 ms** | Node B (Apple M4) | **327.6 ms** |
| **Gaming Mode OFF (`recover`)** | **27.9 ms** | Node A (RTX 4090) | — |

---

## 3. Cold Prefill Latency (`scripts/bench_kv_resume.py`)

Measured on `Node A` (RTX 4090 24 GB) with `Qwen3.8-27B-UD-Q4_K_XL`:

| Context (tok) | Cold Prefill TTFT | Cold Total | Disk KV Save/Restore Status |
| ---: | ---: | ---: | :--- |
| **8,192** | **4,872.1 ms** | 5,328.2 ms | Requires `--slot-save-path` on `llama-server` |
| **32,768** | **16,360.1 ms** | 16,905.9 ms | Requires `--slot-save-path` on `llama-server` |

> **Honest note:** In this run, `llama-server` on Node A was not launched with `--slot-save-path`, so `/api/kv/nodes/<id>/save` properly returned HTTP 501 (`"This server does not support slots action. Start it with --slot-save-path"`). Enable `--slot-save-path` on your `llama-server` service to measure disk KV save/restore speedup directly.

---

## 4. Historical Baseline (`v0.38.0` Same-GPU Concurrency)

Measured previously on the same RTX 4090 24 GB + Apple M4 12 GB testbed (`128` max output tokens/stream, `temperature=0.1`):

| Hardware | 1 Stream | 2 Streams | 4 Streams |
| :--- | :---: | :---: | :---: |
| **RTX 4090 24 GB (27B Q4_K_M)** | 39.27 tok/s (191.1 ms TTFT) | 72.34 tok/s (1.84x) | **125.22 tok/s (3.19x)** |
| **Apple M4 12 GB (9B Q4_K_M)** | 15.28 tok/s (405.6 ms TTFT) | **21.28 tok/s (1.39x)** | 19.85 tok/s (1.30x) |

---

## Reproducing Benchmarks on Your Cluster

Pass `--ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem` (or `--insecure` for ad-hoc self-signed tests):

```bash
# 1. Routing strategy comparison: Splitch Auto vs Always-Largest vs Always-Fastest
uv run python scripts/bench_compare.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem \
  --concurrency 1,2,4 \
  --include-gaming-yield \
  --out bench-compare.json

# 2. KV-Prefix Resume TTFT & chart (8k / 32k; requires --slot-save-path on llama-server)
uv run python scripts/bench_kv_resume.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem \
  --node <node_id> \
  --model <model_id> \
  --contexts 8192,32768 \
  --test-trim-branch \
  --out bench-kv-resume.json
```
