#!/usr/bin/env python3
"""Profile the full screenshot round-trip: host → guest → host.

Usage:
    python scripts/python/diagnostics/profile_screenshot.py <vm_server_url> [--iterations N]

Examples:
    python scripts/python/diagnostics/profile_screenshot.py http://localhost:12001
    python scripts/python/diagnostics/profile_screenshot.py http://10.0.0.5:5000 --iterations 10

This script measures:
  1. Guest-side profiling   (/screenshot_profile — per-phase breakdown)
  2. Full round-trip timing (GET /screenshot — old PNG path)
  3. Full round-trip timing (GET /screenshot?fast=1 — new JPEG path)
  4. Full round-trip timing (GET /screenshot?fast=1&quality=50)
  5. Network overhead estimate (round-trip minus guest-side time)
"""

import argparse
import sys
import time

import requests


def _fmt_ms(ms):
    if ms < 0:
        return "N/A"
    return f"{ms:.1f}ms"


def _fmt_kb(b):
    if b < 0:
        return "N/A"
    return f"{b / 1024:.1f}KB"


def profile_guest_side(server_url, iterations):
    """Call /screenshot_profile on the guest to get per-phase timing."""
    url = f"{server_url}/screenshot_profile?iterations={iterations}"
    print(f"\n{'=' * 70}")
    print(f"GUEST-SIDE PROFILING  ({iterations} iterations)")
    print(f"{'=' * 70}")
    try:
        t0 = time.time()
        r = requests.get(url, timeout=60)
        rtt = (time.time() - t0) * 1000
        if r.status_code != 200:
            print(f"  ERROR: /screenshot_profile returned {r.status_code}")
            return None
        data = r.json()
    except Exception as e:
        print(f"  ERROR: {e}")
        print(f"  (Guest may not have /screenshot_profile endpoint — re-bake VM)")
        return None

    print(f"\n  HTTP round-trip for profile request: {rtt:.0f}ms\n")

    phases = [
        ("1. Xcursor query", "xcursor_ms"),
        ("2. pyautogui.screenshot()", "pyautogui_screenshot_ms"),
        ("3. Cursor paste", "cursor_paste_ms"),
        ("4. PNG encode+disk write", "png_encode_disk_ms"),
        ("   PNG file size", "png_filesize_bytes"),
        ("5. JPEG q=70 encode mem", "jpeg70_encode_mem_ms"),
        ("   JPEG q=70 file size", "jpeg70_filesize_bytes"),
        ("6. JPEG q=50 encode mem", "jpeg50_encode_mem_ms"),
        ("   JPEG q=50 file size", "jpeg50_filesize_bytes"),
        ("7. mss capture", "mss_capture_ms"),
        ("   mss → PIL convert", "mss_to_pil_ms"),
        ("8. Disk read-back", "send_file_read_ms"),
    ]

    for label, key in phases:
        val = data.get(key, {})
        if isinstance(val, dict):
            if "bytes" in key:
                print(
                    f"  {label:35s}  avg={_fmt_kb(val['avg']):>10s}  min={_fmt_kb(val['min']):>10s}  max={_fmt_kb(val['max']):>10s}"
                )
            else:
                print(
                    f"  {label:35s}  avg={_fmt_ms(val['avg']):>10s}  min={_fmt_ms(val['min']):>10s}  max={_fmt_ms(val['max']):>10s}"
                )

    print(f"\n  --- Totals (guest-side only, excludes HTTP round-trip) ---")
    print(
        f"  Old path (PNG+cursor+disk):     {_fmt_ms(data.get('_total_old_path_ms', -1))}"
    )
    print(
        f"  Fast path (pyautogui+JPEG):     {_fmt_ms(data.get('_total_fast_pyautogui_jpeg70_ms', -1))}"
    )
    mss_total = data.get("_total_fast_mss_jpeg70_ms", -1)
    if isinstance(mss_total, str):
        print(f"  Fast path (mss+JPEG):           {mss_total}")
    else:
        print(f"  Fast path (mss+JPEG):           {_fmt_ms(mss_total)}")

    return data


def profile_round_trip(server_url, path, label, iterations):
    """Measure full host→guest→host round-trip for a screenshot endpoint."""
    url = f"{server_url}{path}"
    times_ms = []
    sizes_bytes = []

    for i in range(iterations):
        t0 = time.time()
        try:
            r = requests.get(url, timeout=30)
            elapsed_ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                times_ms.append(elapsed_ms)
                sizes_bytes.append(len(r.content))
            else:
                print(f"  [{label}] iteration {i + 1}: HTTP {r.status_code}")
        except Exception as e:
            print(f"  [{label}] iteration {i + 1}: {e}")

    if not times_ms:
        return None

    avg_ms = sum(times_ms) / len(times_ms)
    min_ms = min(times_ms)
    max_ms = max(times_ms)
    avg_kb = sum(sizes_bytes) / len(sizes_bytes) / 1024

    return {
        "label": label,
        "avg_ms": avg_ms,
        "min_ms": min_ms,
        "max_ms": max_ms,
        "avg_kb": avg_kb,
        "n": len(times_ms),
    }


def main():
    parser = argparse.ArgumentParser(description="Profile screenshot round-trip")
    parser.add_argument("server_url", help="VM server URL, e.g. http://localhost:12001")
    parser.add_argument(
        "--iterations",
        "-n",
        type=int,
        default=5,
        help="Number of iterations (default 5)",
    )
    args = parser.parse_args()

    server = args.server_url.rstrip("/")
    n = args.iterations

    # 1. Guest-side profiling
    guest_data = profile_guest_side(server, n)

    # 2. Full round-trip measurements
    endpoints = [
        ("/screenshot", "Old (PNG+cursor)"),
        ("/screenshot?fast=1", "Fast (JPEG q=70)"),
        ("/screenshot?fast=1&quality=50", "Fast (JPEG q=50)"),
    ]

    print(f"\n{'=' * 70}")
    print(f"FULL ROUND-TRIP PROFILING  ({n} iterations each)")
    print(f"{'=' * 70}\n")

    results = []
    for path, label in endpoints:
        result = profile_round_trip(server, path, label, n)
        if result:
            results.append(result)
            print(
                f"  {label:30s}  avg={result['avg_ms']:7.1f}ms  "
                f"min={result['min_ms']:7.1f}ms  max={result['max_ms']:7.1f}ms  "
                f"size={result['avg_kb']:7.1f}KB"
            )

    # 3. Network overhead estimate
    if guest_data and results:
        print(f"\n{'=' * 70}")
        print(f"NETWORK OVERHEAD ESTIMATE")
        print(f"{'=' * 70}\n")

        old_guest = guest_data.get("_total_old_path_ms", 0)
        old_rt = results[0]["avg_ms"] if results else 0
        old_net = old_rt - old_guest
        print(
            f"  Old path:  round-trip={old_rt:.0f}ms - guest={old_guest:.0f}ms = network={old_net:.0f}ms"
        )
        if len(results) >= 2:
            fast_guest = guest_data.get("_total_fast_pyautogui_jpeg70_ms", 0)
            fast_rt = results[1]["avg_ms"]
            fast_net = fast_rt - fast_guest
            print(
                f"  Fast path: round-trip={fast_rt:.0f}ms - guest={fast_guest:.0f}ms = network={fast_net:.0f}ms"
            )

    # 4. Summary with speedup
    if len(results) >= 2:
        print(f"\n{'=' * 70}")
        print(f"SPEEDUP SUMMARY")
        print(f"{'=' * 70}\n")
        old = results[0]["avg_ms"]
        for r in results[1:]:
            speedup = old / r["avg_ms"] if r["avg_ms"] > 0 else 0
            savings = old - r["avg_ms"]
            size_ratio = (
                r["avg_kb"] / results[0]["avg_kb"] if results[0]["avg_kb"] > 0 else 0
            )
            print(
                f"  {r['label']:30s}  {speedup:.1f}x faster  "
                f"(saves {savings:.0f}ms/screenshot, {3 * savings:.0f}ms for 3 candidates)  "
                f"size: {size_ratio:.0%} of original"
            )

    print()


if __name__ == "__main__":
    main()
