#!/usr/bin/env python3
"""Auto-tune vLLM memory parameters based on available GPU memory.

Usage:
    python3 auto_tune_vllm.py --gpu_ids 0,1,2,3 --model Qwen/Qwen3-VL-8B-Instruct [--max_len 24000]

Outputs shell-compatible KEY=VALUE lines to stdout (eval-able by bash).
Probes actual free GPU memory via nvidia-smi and calculates optimal:
  - KV cache size (GiB)
  - MM processor cache (GiB)
  - max_num_batched_tokens
  - max_num_seqs (batch size)
  - gpu_memory_utilization

Known model weight sizes (approximate, in GiB, FP16/FP8 as loaded by vLLM):
"""

import argparse
import json
import subprocess
import sys

# Model weight sizes in GiB (approximate, per-GPU with TP=1)
# For TP>1, divide by TP size (weights are sharded across GPUs)
MODEL_WEIGHTS_GB = {
    # 8B class
    "Qwen/Qwen3-VL-8B-Instruct": 16.5,
    "Qwen/Qwen2.5-VL-7B-Instruct": 15.0,
    # 30B MoE (FP8) — only ~3B active but full weights loaded
    "Qwen/Qwen3-VL-30B-A3B-Instruct-FP8": 16.0,  # FP8 = ~half of FP16
    "Qwen/Qwen3-VL-30B-A3B-Instruct": 32.0,
    # 27B dense (Qwen3.5)
    "Qwen/Qwen3.5-27B": 54.0,
    "Qwen/Qwen3.5-27B-FP8": 27.0,
    # 72B class
    "Qwen/Qwen2.5-VL-72B-Instruct": 145.0,
    "Qwen/Qwen2.5-VL-72B-Instruct-AWQ": 40.0,
    # Grounding models
    "inclusionAI/UI-Venus-1.5-8B": 16.5,
}

# vLLM internal overhead per GPU (CUDA context, framework buffers, etc.)
VLLM_OVERHEAD_GB = 2.0

# Minimum reserves
MIN_KV_GB = 2.0
MIN_MM_GB = 5.0
MIN_BATCH_TOKENS = 10000
MIN_BATCH_SIZE = 5


def get_gpu_free_memory(gpu_ids: list[int]) -> list[float]:
    """Query free memory (GiB) for each GPU via nvidia-smi."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        gpu_free = {}
        for line in result.stdout.strip().split("\n"):
            parts = line.strip().split(",")
            if len(parts) == 2:
                idx = int(parts[0].strip())
                free_mib = float(parts[1].strip())
                gpu_free[idx] = free_mib / 1024.0  # Convert MiB to GiB
        return [gpu_free.get(gid, 0.0) for gid in gpu_ids]
    except Exception as e:
        print(f"# WARNING: nvidia-smi failed: {e}", file=sys.stderr)
        return [0.0] * len(gpu_ids)


def get_gpu_total_memory(gpu_ids: list[int]) -> list[float]:
    """Query total memory (GiB) for each GPU via nvidia-smi."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        gpu_total = {}
        for line in result.stdout.strip().split("\n"):
            parts = line.strip().split(",")
            if len(parts) == 2:
                idx = int(parts[0].strip())
                total_mib = float(parts[1].strip())
                gpu_total[idx] = total_mib / 1024.0
        return [gpu_total.get(gid, 0.0) for gid in gpu_ids]
    except Exception:
        return [80.0] * len(gpu_ids)  # fallback: assume 80GB


def auto_tune(
    model: str, gpu_ids: list[int], max_len: int = 24000, gpu_frac: float = 0.95
) -> dict:
    """Calculate optimal vLLM parameters based on GPU memory and user-set gpu_frac."""
    tp = len(gpu_ids)
    free_per_gpu = get_gpu_free_memory(gpu_ids)
    total_per_gpu = get_gpu_total_memory(gpu_ids)
    min_free = min(free_per_gpu) if free_per_gpu else 0.0
    min_total = min(total_per_gpu) if total_per_gpu else 80.0

    # Model weight size per GPU (sharded across TP GPUs)
    total_weight = MODEL_WEIGHTS_GB.get(model)
    if total_weight is None:
        # Guess from model name
        name_lower = model.lower()
        if "72b" in name_lower or "70b" in name_lower:
            total_weight = 145.0 if "awq" not in name_lower else 40.0
        elif "30b" in name_lower or "32b" in name_lower:
            total_weight = 16.0 if "fp8" in name_lower else 32.0
        elif "27b" in name_lower:
            # Dense 27B (e.g. Qwen3.5-VL-27B): ~54 GiB FP16, ~27 GiB FP8
            total_weight = 27.0 if "fp8" in name_lower else 54.0
        elif "8b" in name_lower or "7b" in name_lower:
            total_weight = 16.5
        elif "3b" in name_lower or "4b" in name_lower:
            total_weight = 8.0
        else:
            total_weight = 20.0  # conservative guess
    weight_per_gpu = total_weight / tp

    # Available memory = what vLLM can use (gpu_frac * total) minus weights and overhead
    usable_per_gpu = min_total * gpu_frac
    avail_per_gpu = usable_per_gpu - weight_per_gpu - VLLM_OVERHEAD_GB

    if avail_per_gpu < MIN_KV_GB + MIN_MM_GB:
        print(
            f"# ERROR: Not enough GPU memory. Total={min_total:.1f}G, gpu_frac={gpu_frac}, usable={usable_per_gpu:.1f}G, weights={weight_per_gpu:.1f}G/gpu, avail={avail_per_gpu:.1f}G",
            file=sys.stderr,
        )
        print(
            f"# Need at least {weight_per_gpu + VLLM_OVERHEAD_GB + MIN_KV_GB + MIN_MM_GB:.0f}G usable per GPU",
            file=sys.stderr,
        )
        print(
            f"# Try: increase --gpu_frac, use more GPUs (--gpu_ids), or use a smaller model",
            file=sys.stderr,
        )
        sys.exit(1)

    # Allocate: ~55% to KV cache, ~30% to MM cache, ~15% buffer
    kv_gb = avail_per_gpu * 0.55
    mm_gb = avail_per_gpu * 0.30
    buffer_gb = avail_per_gpu * 0.15

    # Clamp
    kv_gb = max(MIN_KV_GB, kv_gb)
    mm_gb = max(MIN_MM_GB, mm_gb)

    # Batch size: ~1 seq per 0.3 GB of KV cache (rough heuristic for VLM with images)
    batch_size = max(MIN_BATCH_SIZE, int(kv_gb / 0.3))
    # Cap batch size to avoid diminishing returns
    batch_size = min(batch_size, 200)

    # Max batched tokens: scale with KV cache
    max_bl = max(MIN_BATCH_TOKENS, int(kv_gb * 5000))
    max_bl = min(max_bl, 500000)

    # Round for cleanliness
    kv_gb = round(kv_gb)
    mm_gb = round(mm_gb)
    max_bl = (max_bl // 1000) * 1000  # round to nearest 1000

    return {
        "KV_CACHE_GB": str(kv_gb),
        "MM_CACHE_GB": str(mm_gb),
        "MAX_NUM_SEQS": str(batch_size),
        "MAX_BATCH_TOKENS": str(max_bl),
        "MAX_MODEL_LEN": str(max_len),
        # Info for display
        "_gpu_frac": gpu_frac,
        "_free_per_gpu": [round(f, 1) for f in free_per_gpu],
        "_total_per_gpu": [round(t, 1) for t in total_per_gpu],
        "_weight_per_gpu": round(weight_per_gpu, 1),
        "_avail_per_gpu": round(avail_per_gpu, 1),
        "_buffer_gb": round(buffer_gb, 1),
    }


def main():
    parser = argparse.ArgumentParser(description="Auto-tune vLLM memory parameters")
    parser.add_argument(
        "--gpu_ids", required=True, help="Comma-separated GPU IDs (e.g. 0,1,2,3)"
    )
    parser.add_argument(
        "--model", required=True, help="Model name (e.g. Qwen/Qwen3-VL-8B-Instruct)"
    )
    parser.add_argument(
        "--gpu_frac",
        type=float,
        default=0.95,
        help="GPU memory utilization 0..1 (default: 0.95)",
    )
    parser.add_argument(
        "--max_len", type=int, default=24000, help="Max model length (default: 24000)"
    )
    parser.add_argument(
        "--json", action="store_true", help="Output as JSON instead of shell variables"
    )
    args = parser.parse_args()

    gpu_ids = [int(x) for x in args.gpu_ids.split(",")]
    result = auto_tune(args.model, gpu_ids, args.max_len, args.gpu_frac)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        # Output shell-compatible KEY=VALUE lines
        info_keys = {k for k in result if k.startswith("_")}
        for k, v in result.items():
            if k in info_keys:
                print(f"# {k}={v}")
            else:
                print(f"{k}={v}")

    # Print summary to stderr so it's visible but doesn't pollute eval output
    print(f"\n# === Auto-tune summary ===", file=sys.stderr)
    print(f"# Model: {args.model}", file=sys.stderr)
    print(
        f"# GPUs: {args.gpu_ids} (TP={len(gpu_ids)}), gpu_frac={args.gpu_frac}",
        file=sys.stderr,
    )
    print(
        f"# GPU total: {result['_total_per_gpu']} GiB, free: {result['_free_per_gpu']} GiB",
        file=sys.stderr,
    )
    print(
        f"# Model weights/gpu: {result['_weight_per_gpu']} GiB, overhead: {VLLM_OVERHEAD_GB} GiB",
        file=sys.stderr,
    )
    print(
        f"# Usable/gpu: {min(result['_total_per_gpu']) * args.gpu_frac:.1f} GiB, available for caches: {result['_avail_per_gpu']} GiB",
        file=sys.stderr,
    )
    print(
        f"# → kv={result['KV_CACHE_GB']}G, mm={result['MM_CACHE_GB']}G, batch={result['MAX_NUM_SEQS']}, max_bl={result['MAX_BATCH_TOKENS']}, buffer={result['_buffer_gb']}G",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
