# Live Multi-Node Benchmarks (`v0.38.0`)

All numbers below were measured empirically on a live two-node **Splitch `v0.38.0`** cluster running `llama-server` over HTTPS (`128` max output tokens per stream, `temperature=0.1`, streaming SSE). Zero synthetic or mocked numbers.

## Testbed Hardware

| Role | Hardware | Memory | Engine | Served Model |
| :--- | :--- | :--- | :--- | :--- |
| **Node A (Primary GPU)** | NVIDIA GeForce RTX 4090 | 24,564 MB VRAM | `llama-server` | 27B Instruct Coder (`Q4_K_M`) |
| **Node B (Standby / Fast)** | Apple M4 | 12,288 MB Unified | `llama-server` | 9B Fast (`Q4_K_M`) |
| **Router Control Plane** | `splitch-router v0.38.0` | — | FastAPI + HTTP/2 | Alias + VRAM/Slot Fit Policy |

> **Sustained Health Verification:** 7 consecutive polling cycles over 31 seconds returned `HTTP 200` across `splitch-router` (`0.38.0`) and both node agents (`0.38.0`, `llama-server: healthy`), with `6.0–7.2 ms` RTT to Node B and `14.3–29.6 ms` RTT to Node A.

---

## 1. Same-GPU Concurrent Streaming (`Node A: RTX 4090 24 GB`, 27B Q4_K_M)

Measures Splitch's Same-GPU Slot/VRAM Fit scheduling + `llama-server` continuous batching under 1, 2, and 4 simultaneous streaming requests:

| Concurrency | Avg TTFT | Max TTFT | Per-Stream Speed | Aggregate Throughput | Wall Time (128 tok/stream) | Scaling |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1 stream** | 191.1 ms | 191.1 ms | 41.72 tok/s | **39.27 tok/s** | 3.26 s | 1.00x |
| **2 streams** | 201.4 ms | 236.5 ms | 38.49 tok/s | **72.34 tok/s** | 3.54 s | **1.84x** |
| **4 streams** | 331.9 ms | 435.3 ms | 34.48 tok/s | **125.22 tok/s** | 4.09 s | **3.19x** |

*Takeaway:* Continuous batching on a single RTX 4090 scales 4 concurrent Split/Tile agent panes to **125.22 tok/s aggregate** (**3.19x** single-stream throughput) while keeping per-pane generation at **34.48 tok/s** and TTFT under **440 ms**.

---

## 2. Unified Memory Concurrent Streaming (`Node B: Apple M4 12 GB`, 9B)

Measures continuous batching behavior on bandwidth-constrained Apple Silicon unified memory:

| Concurrency | Avg TTFT | Max TTFT | Per-Stream Speed | Aggregate Throughput | Wall Time (128 tok/stream) | Scaling |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1 stream** | 405.6 ms | 405.6 ms | 16.06 tok/s | **15.28 tok/s** | 8.38 s | 1.00x |
| **2 streams** | 770.4 ms | 878.7 ms | 11.40 tok/s | **21.28 tok/s** | 12.03 s | **1.39x** |
| **4 streams** | 1048.9 ms | 1049.3 ms | 5.17 tok/s | **19.85 tok/s** | 25.80 s | 1.30x |

*Takeaway:* On Apple M4 12 GB unified memory, aggregate throughput peaks at **2 concurrent streams (21.28 tok/s)** before memory bandwidth saturates at 4 concurrent streams.

---

## 3. Simultaneous Multi-Node Split (`2x Node A + 2x Node B`)

Four concurrent streams dispatched simultaneously across `coder` (Node A) and `fast` (Node B) aliases:

| Stream Target | Resolved Node | TTFT | Per-Stream Speed | Total Wall Time |
| :--- | :---: | :---: | :---: | :---: |
| `coder` (Stream 1) | **Node A (RTX 4090)** | 530.5 ms | 39.41 tok/s | 3.78 s |
| `coder` (Stream 2) | **Node A (RTX 4090)** | 417.7 ms | 38.37 tok/s | 3.75 s |
| `fast` (Stream 1) | **Node B (Apple M4)** | 823.9 ms | 11.51 tok/s | 11.95 s |
| `fast` (Stream 2) | **Node B (Apple M4)** | 823.6 ms | 11.51 tok/s | 11.95 s |

- **Node A completion:** Both 27B streams completed in **3.78 s** (~77.8 tok/s combined on Node A) with zero cross-node blocking.
- **Node B completion:** Both 9B streams completed in **11.95 s** (~23.0 tok/s combined on Node B).

---

## 4. Gaming-Mode Auto-Yield & Recovery (`Node A -> Node B -> Node A`)

Measured via `/api/control` (`gaming_mode` toggle) while streaming `coder` requests:

| Phase | Control API Latency | Resolved Node | Resolved Model | TTFT |
| :--- | :---: | :---: | :---: | :---: |
| **Pre-Yield Baseline** | — | Node A (RTX 4090) | 27B Q4_K_M | — |
| **Gaming Mode ON (`yield`)** | **28.3 ms** | **Node B (Apple M4)** | 9B Fast (fallback) | 435.0 ms |
| **Gaming Mode OFF (`recover`)** | **18.3 ms** | **Node A (RTX 4090)** | 27B Q4_K_M | **70.0 ms** |

---

## 5. Tool-Calling & Structured JSON Evaluation (`/api/bench/run`)

Measured via Splitch's built-in `/api/bench/run` harness (`BENCH_TOOL_SCHEMA` function calling + strict JSON schema compliance):

| Alias | Resolved Node | Tool-Calling Eval | Structured JSON Eval |
| :--- | :---: | :---: | :---: |
| `coder` | **Node A (RTX 4090, 27B)** | **PASS** (`get_node_vram`) | **PASS** |
| `fast` | **Node B (Apple M4, 9B)** | **PASS** (`get_node_vram`) | **PASS** |

---

## Reproducing Benchmarks on Your Cluster

Run the standalone reproducible scripts against any Splitch router (`--insecure` accepts Splitch's default self-signed HTTPS cert, or pass `--ca-bundle <path>`):

```bash
# 1. Routing strategy comparison: Splitch Auto vs Always-Largest vs Always-Fastest
uv run python scripts/bench_compare.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --insecure \
  --concurrency 1,2,4 \
  --include-gaming-yield \
  --out bench-compare.json

# 2. KV-Prefix Resume TTFT & break-even chart (8k / 32k / 128k)
uv run python scripts/bench_kv_resume.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --insecure \
  --node <node_id> \
  --model <model_id> \
  --contexts 8192,32768,131072 \
  --test-trim-branch \
  --out bench-kv-resume.json
```

Or run the built-in benchmark endpoint via CLI / HTTP API:

```bash
# CLI (against local or remote router)
splitch bench --models auto coder fast --concurrency 4 --max-tokens 128

# Or trigger via HTTP API
curl -X POST https://your-router:8080/api/bench/run \
  -H "Authorization: Bearer $SPLITCH_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"models":["coder","fast"],"max_tokens":96,"concurrency":1,"include_tool_eval":true,"include_json_eval":true}'
```
