#!/usr/bin/env python3
"""
Pre-cache all HuggingFace files referenced by OSWorld task configs.

Usage:
    python scripts/precache_hf_files.py --cache_namespace shared

Then set OSWORLD_CACHE_NAMESPACE=shared when running tasks so they find the cache.

Downloads:
  1. Setup "download" type files (cached as uuid5(url)_basename)
  2. Evaluator "cloud_file" type files (cached as dest filename)
  3. Chrome browser history SQLite (cached as history_new.sqlite per task that needs it)
"""

import argparse
import glob
import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from task_helpers import task_config_bases  # noqa: E402


def extract_urls_from_configs(examples_dir):
    """Extract all HF download URLs from task config JSONs.

    Returns:
        List of (task_id, url, cache_filename, cache_type) tuples.
        cache_type is 'setup' (uuid5 naming) or 'cloud' (dest naming) or 'chrome' (fixed naming).
    """
    # Every copy, ours and upstream: precaching a superset is harmless.
    configs = [
        c
        for d in examples_dir
        for c in glob.glob(os.path.join(d, "**", "*.json"), recursive=True)
    ]
    entries = []
    chrome_task_ids = set()

    for config_path in configs:
        with open(config_path) as f:
            data = json.load(f)
        task_id = data["id"]

        # Setup downloads
        for cfg in data.get("config", []):
            if cfg.get("type") == "download":
                for file_info in cfg.get("parameters", {}).get("files", []):
                    url = file_info.get("url", "")
                    path = file_info.get("path", "")
                    if url and "huggingface" in url:
                        cache_name = "{:}_{:}".format(
                            uuid.uuid5(uuid.NAMESPACE_URL, url),
                            os.path.basename(path),
                        )
                        entries.append((task_id, url, cache_name, "setup"))

            # Track tasks that use chrome browser history setup
            if cfg.get("type") == "update_browse_history":
                chrome_task_ids.add(task_id)

        # Evaluator cloud_file downloads
        evaluator = data.get("evaluator", {})
        if isinstance(evaluator, list):
            ev_list = evaluator
        else:
            ev_list = [evaluator]

        for ev_item in ev_list:
            for key in ["expected", "result"]:
                item = ev_item.get(key, {})
                if isinstance(item, list):
                    items = item
                else:
                    items = [item]
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    if it.get("type") != "cloud_file":
                        continue
                    paths = it.get("path", "")
                    dests = it.get("dest", "")
                    if isinstance(paths, list):
                        for p, d in zip(paths, dests):
                            if "huggingface" in p:
                                entries.append((task_id, p, d, "cloud"))
                    elif isinstance(paths, str) and "huggingface" in paths:
                        entries.append((task_id, paths, dests, "cloud"))

    # Chrome history downloads
    chrome_url = "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/resolve/main/chrome/44ee5668-ecd5-4366-a6ce-c1c9b8d4e938/history_empty.sqlite?download=true"
    for task_id in chrome_task_ids:
        entries.append((task_id, chrome_url, "history_new.sqlite", "chrome"))

    return entries


def download_file(url, cache_path, max_retries=3):
    """Download a file with retries. Returns (success, error_msg)."""
    if os.path.exists(cache_path):
        return True, "cached"

    for attempt in range(max_retries):
        try:
            response = requests.get(url, stream=True, timeout=300)
            response.raise_for_status()
            # Write to temp file first to avoid partial downloads
            tmp_path = cache_path + ".tmp"
            with open(tmp_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            os.rename(tmp_path, cache_path)
            return True, "downloaded"
        except Exception as e:
            if os.path.exists(cache_path + ".tmp"):
                os.remove(cache_path + ".tmp")
            if attempt == max_retries - 1:
                return False, str(e)
    return False, "max retries exceeded"


def main():
    parser = argparse.ArgumentParser(description="Pre-cache HuggingFace files for OSWorld tasks")
    parser.add_argument(
        "--cache_namespace",
        default="shared",
        help="Cache namespace (set OSWORLD_CACHE_NAMESPACE to this value when running tasks)",
    )
    parser.add_argument(
        "--cache_dir",
        default="cache",
        help="Base cache directory (default: cache)",
    )
    parser.add_argument(
        "--examples_dir",
        default="evaluation_examples/examples",
        help="Path to task config examples directory",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Number of parallel download workers (default: 8)",
    )
    parser.add_argument(
        "--dry_run",
        action="store_true",
        help="Just list files to download without downloading",
    )
    args = parser.parse_args()

    examples_dir = (
        [os.path.join(b, "examples") for b in task_config_bases()]
        if args.examples_dir == "evaluation_examples/examples"
        else [os.path.abspath(args.examples_dir)]
    )
    cache_base = os.path.abspath(os.path.join(args.cache_dir, args.cache_namespace))

    print(f"Examples dir: {examples_dir}")
    print(f"Cache base: {cache_base}")

    entries = extract_urls_from_configs(examples_dir)
    print(f"Found {len(entries)} files to pre-cache across {len(set(e[0] for e in entries))} tasks")

    if args.dry_run:
        for task_id, url, cache_name, cache_type in entries:
            task_cache_dir = os.path.join(cache_base, task_id)
            cache_path = os.path.join(task_cache_dir, cache_name)
            exists = "EXISTS" if os.path.exists(cache_path) else "MISSING"
            print(f"  [{exists}] {cache_type}: {task_id}/{cache_name}")
        return

    # Build download jobs: (url, cache_path)
    jobs = []
    for task_id, url, cache_name, _ in entries:
        task_cache_dir = os.path.join(cache_base, task_id)
        os.makedirs(task_cache_dir, exist_ok=True)
        cache_path = os.path.join(task_cache_dir, cache_name)
        jobs.append((url, cache_path))

    # Deduplicate by cache_path (same file may be referenced by multiple tasks)
    seen = set()
    unique_jobs = []
    for url, cache_path in jobs:
        if cache_path not in seen:
            seen.add(cache_path)
            unique_jobs.append((url, cache_path))

    already_cached = sum(1 for _, p in unique_jobs if os.path.exists(p))
    to_download = len(unique_jobs) - already_cached
    print(f"Unique files: {len(unique_jobs)} ({already_cached} cached, {to_download} to download)")

    if to_download == 0:
        print("All files already cached!")
        return

    downloaded = 0
    failed = 0
    errors = []

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {}
        for url, cache_path in unique_jobs:
            if not os.path.exists(cache_path):
                future = executor.submit(download_file, url, cache_path)
                futures[future] = (url, cache_path)

        for future in as_completed(futures):
            url, cache_path = futures[future]
            success, msg = future.result()
            if success:
                downloaded += 1
                if downloaded % 50 == 0 or downloaded == to_download:
                    print(f"  Progress: {downloaded}/{to_download} downloaded")
            else:
                failed += 1
                errors.append((url, msg))
                print(f"  FAILED: {os.path.basename(cache_path)} - {msg}")

    print(f"\nDone! Downloaded: {downloaded}, Failed: {failed}, Already cached: {already_cached}")
    if errors:
        print(f"\n{len(errors)} failures:")
        for url, msg in errors:
            print(f"  {url}: {msg}")
        sys.exit(1)

    print(f"\nTo use pre-cached files, set: export OSWORLD_CACHE_NAMESPACE={args.cache_namespace}")


if __name__ == "__main__":
    main()
