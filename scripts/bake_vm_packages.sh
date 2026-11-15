#!/usr/bin/env bash
# Safely bake guest packages into a new qcow2 candidate.
# The source image is read-only and the output must not already exist.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

SOURCE_PATH="${1:-$PROJECT_DIR/docker_vm_data/Ubuntu_with_tinyproxy.qcow2}"
OUTPUT_PATH="${2:-}"
if [[ -z "$OUTPUT_PATH" ]]; then
    echo "Usage: $0 SOURCE.qcow2 OUTPUT-CANDIDATE.qcow2 [extra bake options]" >&2
    echo "OUTPUT-CANDIDATE must be a new path; in-place baking is refused." >&2
    exit 2
fi
shift 2

exec conda run -n osworld python "$PROJECT_DIR/scripts/python/bake_vm_packages.py" \
    --vm_path "$SOURCE_PATH" \
    --output-vm-path "$OUTPUT_PATH" \
    --packages qemu-guest-agent \
    --skip-mss-install \
    --skip-gimp-cache-warm \
    "$@"
