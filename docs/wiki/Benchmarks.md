# Live Multi-Node Benchmarks (`v0.63.0`)

All numbers below were measured empirically on a live, warmed-up two-node **Splitch `v0.63.0`** cluster over CA-verified HTTPS (`llama.cpp b13547` + concurrent Apple Silicon `mlx-lm` sidecar). Zero synthetic or mocked numbers.

## Testbed Hardware

| Role | Hardware | Memory | Engine | Served Model |
| :--- | :--- | :--- | :--- | :--- |
| **Node A (Primary GPU)** | NVIDIA GeForce RTX 4090 | 24,564 MB VRAM | `llama-server` (`--slot-save-path`) | `Qwen3.8-27B-UD-Q4_K_XL` |
| **Node B (Standby / Fast)** | Apple M4 | 12,288 MB Unified | `mlx-lm` sidecar (concurrent with `llama-server`) | `lmstudio-community/Qwen3.5-9B-MLX-8bit` |
| **Router Control Plane** | `splitch-router v0.63.0` | — | FastAPI + HTTP/2 | Cluster Root CA HTTPS + Alias Policy |

---

## 1. KV-Prefix Resume (`scripts/bench_kv_resume.py`, Node A RTX 4090)

Measured on `Node A` (RTX 4090 24 GB) with `Qwen3.8-27B-UD-Q4_K_XL` and `--slot-save-path` enabled:

| Context (tok) | Cold Prefill TTFT | Warm Resume TTFT | Speedup | Trim-Branch TTFT | Status |
| ---: | ---: | ---: | ---: | ---: | :---: |
| **8,192** | 4,637.6 ms | **164.7 ms** | **28.2×** | 126.7 ms | OK |
| **32,768** | 17,001.1 ms | **207.6 ms** | **81.9×** | 179.2 ms | OK |

```mermaid
xychart-beta
    title "Cold Prefill vs Warm KV Resume TTFT (ms)"
    x-axis ["8k tokens", "32k tokens"]
    y-axis "TTFT (ms)"
    bar [4637.6, 17001.1]
    bar [164.7, 207.6]
```

*Note:* Measured without `--unload-between` (warm slot KV-prefix reuse + trim-branch). Pass `--unload-between` to additionally time full disk-snapshot reload after model eviction.

---

## 2. Same-GPU Concurrency Scaling (`scripts/bench_compare.py --concurrency 1,2,4`)

Measured on warmed-up `Node A` (`heavy`: RTX 4090 24 GB, `Qwen3.8-27B-UD-Q4_K_XL`) and `Node B` (`fast`: Apple M4 12 GB, `Qwen3.5-9B-MLX-8bit`):

| Target | Streams | Completed | Avg TTFT | Aggregate Speed | Wall Time |
| :--- | :---: | :---: | ---: | ---: | ---: |
| **Node A (`heavy`, RTX 4090 27B)** | 1 | 5/5 | 824.8 ms | **46.38 tok/s** | — |
| **Node A (`heavy`, RTX 4090 27B)** | 2 | 2/2 | 465.1 ms | **68.95 tok/s** | 1.86 s |
| **Node A (`heavy`, RTX 4090 27B)** | 4 | 4/4 | 398.5 ms | **120.71 tok/s** | 2.12 s |
| **Node B (`fast`, Apple M4 9B MLX)** | 1 | 5/5 | 1,706.0 ms | **9.98 tok/s** | — |
| **Node B (`fast`, Apple M4 9B MLX)** | 2 | 2/2 | 3,261.5 ms | **9.97 tok/s** | 11.64 s |
| **Node B (`fast`, Apple M4 9B MLX)** | 4 | 4/4 | 9,188.4 ms | **10.28 tok/s** | 23.63 s |

*Takeaway:* `llama-server` continuous batching on RTX 4090 scales 4 concurrent panes to **120.71 tok/s aggregate** (**2.60×**) at **398.5 ms** avg TTFT, while `mlx-lm` on Apple M4 12 GB serializes cleanly at ~10 tok/s aggregate without OOM.

---

## 3. Gaming-Mode Auto-Yield & Recovery (`Node A -> Node B -> Node A`)

Measured via `/api/control` (`gaming_mode` toggle) during `scripts/bench_compare.py --include-gaming-yield`:

| Phase | Control API Latency | Resolved Node | Served Model | TTFT |
| :--- | :---: | :---: | :--- | :---: |
| **Gaming Mode ON (`yield`)** | **30.4 ms** | Node B (Apple M4) | `Qwen3.5-9B-MLX-8bit` (`mlx-lm`) | **325.6 ms** |
| **Gaming Mode OFF (`recover`)** | **23.1 ms** | Node A (RTX 4090) | `Qwen3.8-27B-UD-Q4_K_XL` (`llama-server`) | — |

---

## 4. Routing Strategy Comparison (`Splitch Auto` vs `Always-Largest` vs `Always-Fastest`)

Measured across 5 mixed prompts (Q&A, code, long prompt, tool call, structured JSON) after warming up both nodes:

| Strategy | Alias | Completed | Avg TTFT | Avg Speed | Tool Eval | JSON Eval |
| :--- | :---: | :---: | ---: | ---: | :---: | :---: |
| **Splitch Auto** | `auto` | 5/5 | 2,272.6 ms | 18.45 tok/s | PASS | FAIL |
| **Always-Largest** | `heavy` | 5/5 | **824.8 ms** | **46.38 tok/s** | **PASS** | **PASS** |
| **Always-Fastest** | `fast` | 5/5 | 1,706.0 ms | 9.98 tok/s | PASS | FAIL |

*Why `auto` is slower than `heavy` on this specific hardware pair:* Node A's RTX 4090 (`46.38 tok/s`) is 4.6× faster than Node B's Apple M4 (`9.98 tok/s`). `Splitch Auto` deliberately offloads short prompts to Node B to keep the gaming GPU idle and cool, reserving Node A for heavy/code/long prompts. Use `heavy` directly when you want maximum single-prompt speed on your primary GPU.

---

## Reproducing Benchmarks on Your Cluster

Pass `--ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem` (or `--insecure` for ad-hoc self-signed tests):

```bash
# 1. Routing strategy comparison + concurrency scaling + Gaming-Mode yield (includes auto warm-up)
uv run python scripts/bench_compare.py \
  --url https://your-router:8080 \
  --api-key "$SPLITCH_API_KEY" \
  --ca-bundle ~/.local/share/splitch/certs/cluster-ca.pem \
  --concurrency 1,2,4 \
  --include-gaming-yield \
  --out bench-compare.json

# 2. KV-Prefix Resume TTFT & chart (requires --slot-save-path on llama-server)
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
