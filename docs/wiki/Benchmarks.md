# Live Multi-Node Benchmarks (`v0.89.0`)

All numbers below were measured empirically on a live, warmed-up two-node **Splitch `v0.89.0`** cluster over CA-verified HTTPS with loopback-only `llama-server` (`127.0.0.1:8081`) proxied via Ed25519 `req3:` `/engine/proxy/*` (`--slot-save-path`, `--parallel 1` on Node A) + concurrent Apple Silicon `mlx-lm` sidecar on Node B. Zero synthetic or mocked numbers.

## Testbed Hardware

| Role | Hardware | Memory | Engine | Served Model |
| :--- | :--- | :--- | :--- | :--- |
| **Node A (Primary GPU)** | NVIDIA GeForce RTX 4090 | 24,564 MB VRAM | `llama-server` (loopback via `/engine/proxy/*`) | `Qwen3.8-27B-UD-Q4_K_XL` |
| **Node B (Standby / Fast)** | Apple M4 | 12,288 MB Unified | `mlx-lm` sidecar (concurrent with `llama-server`) | `lmstudio-community/Qwen3.5-9B-MLX-8bit` |
| **Router Control Plane** | `splitch-router v0.89.0` | — | FastAPI + HTTP/2 | Cluster Root CA HTTPS + Ed25519 `req3:` |

---

## 1. Raw Engine Baseline vs Splitch Router Overhead (`scripts/bench_compare.py --raw-engine-url`)

Measured on `Node A` (RTX 4090 24 GB, `Qwen3.8-27B-UD-Q4_K_XL`) comparing direct loopback `http://127.0.0.1:8081` against the full cluster path (CA-HTTPS → Router → Ed25519 `req3:` signed `/engine/proxy/*` → loopback `llama-server`):

| Path | Model | Completed | Avg TTFT | Avg Speed | Delta vs Raw |
| :--- | :--- | :---: | ---: | ---: | :--- |
| **Raw Engine (Direct `127.0.0.1:8081`)** | `Qwen3.8-27B-UD-Q4_K_XL` | 5/5 | 1,149.4 ms | 44.56 tok/s | baseline |
| **Splitch (`heavy` via `/engine/proxy/*`)** | `Qwen3.8-27B-UD-Q4_K_XL` | 5/5 | **744.0 ms** | **44.05 tok/s** | Speed `-0.51 tok/s (-1.14%)` |

*Takeaway:* Routing through Splitch's CA-verified HTTPS gateway + Ed25519 `req3:` signed agent proxy adds **~1.1% throughput overhead** (`44.05` vs `44.56 tok/s`), proving loopback-only engine isolation imposes negligible runtime cost.

---

## 2. KV-Prefix Resume (`scripts/bench_kv_resume.py`, Node A RTX 4090)

Measured on `Node A` (RTX 4090 24 GB) with `Qwen3.8-27B-UD-Q4_K_XL`, `--ctx-size 32768`, and `--slot-save-path` enabled (`--contexts 4096,16384` generating ~7k / ~27k real telemetry tokens):

| Target Context | Cold Prefill TTFT | Disk Save | Snapshot Size | Disk Restore | Warm Resume TTFT | Speedup | Trim-Branch TTFT | Status |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| **4,096 (~7k tok)** | 2,712.6 ms | 90.1 ms | 827.13 MB | 68.3 ms | **205.1 ms** | **13.23×** | 188.8 ms | OK |
| **16,384 (~27k tok)** | 5,753.3 ms | 210.1 ms | 1,656.24 MB | 150.9 ms | **253.2 ms** | **22.72×** | 230.7 ms | OK |

```mermaid
xychart-beta
    title "Cold Prefill vs Warm KV Resume TTFT (ms)"
    x-axis ["4096 (~7k tok)", "16384 (~27k tok)"]
    y-axis "TTFT (ms)"
    bar [2712.6, 5753.3]
    bar [205.1, 253.2]
```

*Note:* Pass `--unload-between` to additionally time full disk-snapshot reload after model eviction from VRAM.

---

## 3. Gaming-Mode Auto-Yield & Recovery (`Node A -> Node B -> Node A`)

Measured via `/api/control` (`gaming_mode` toggle) during `scripts/bench_compare.py --include-gaming-yield`:

| Phase | Control API Latency | Resolved Node | Served Model | TTFT |
| :--- | :---: | :---: | :--- | :---: |
| **Gaming Mode ON (`yield`)** | **23.6 ms** | Node B (Apple M4) | `Qwen3.5-9B-MLX-8bit` (`mlx-lm`) | **473.9 ms** |
| **Gaming Mode OFF (`recover`)** | **78.2 ms** | Node A (RTX 4090) | `Qwen3.8-27B-UD-Q4_K_XL` (`llama-server`) | — |

---

## 4. Routing Strategy & Concurrency (`scripts/bench_compare.py --concurrency 1,2,4`)

Measured across 5 mixed prompts (Q&A, code, long prompt, tool call, structured JSON) with Node A configured at `--parallel 1` (single active slot) and Node B running `mlx-lm`:

| Strategy | Alias | Completed | Avg TTFT | Avg Speed | Tool Eval | JSON Eval |
| :--- | :---: | :---: | ---: | ---: | :---: | :---: |
| **Splitch Auto** | `auto` | 5/5 | 2,507.8 ms | 18.13 tok/s | PASS | FAIL |
| **Always-Largest** | `heavy` | 5/5 | **744.0 ms** | **44.05 tok/s** | **PASS** | **PASS** |
| **Always-Fastest** | `fast` | 5/5 | 1,625.5 ms | 11.54 tok/s | PASS | FAIL |

| Target | Streams | Completed | Avg TTFT | Aggregate Speed | Wall Time |
| :--- | :---: | :---: | ---: | ---: | ---: |
| **Node A (`heavy`, `--parallel 1`)** | 2 | 2/2 | 964.6 ms | 40.23 tok/s | 3.18 s |
| **Node A (`heavy`, `--parallel 1`)** | 4 | 4/4 | 2,414.4 ms | 41.54 tok/s | 6.16 s |
| **Node B (`fast`, Apple M4 9B MLX)** | 2 | 2/2 | 3,094.3 ms | 10.66 tok/s | 11.16 s |
| **Node B (`fast`, Apple M4 9B MLX)** | 4 | 4/4 | 8,685.9 ms | 10.70 tok/s | 22.34 s |

*Note:* Increase `--parallel 4` in **Settings → Engine Runtime Config** to enable continuous multi-stream batching on high-VRAM GPUs (prior `v0.63.0` `--parallel 4` runs reached **120.71 tok/s** aggregate across 4 streams on the same RTX 4090).

---

## Reproducing Benchmarks on Your Cluster

Pass `--ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem` (or `--insecure` for ad-hoc self-signed tests):

```bash
# 1. Routing strategy comparison + raw-engine overhead + concurrency + Gaming-Mode yield
uv run python scripts/bench_compare.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem \
  --raw-engine-url http://127.0.0.1:8081 \
  --concurrency 1,2,4 \
  --include-gaming-yield \
  --out bench-compare.json

# 2. KV-Prefix Resume TTFT & chart (requires --slot-save-path on llama-server)
uv run python scripts/bench_kv_resume.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem \
  --node <node_id> \
  --model <node_id>/<model_id> \
  --contexts 4096,16384 \
  --test-trim-branch \
  --out bench-kv-resume.json
```
