#!/bin/bash

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/GTA1_server_policy_qwen_30b_a3b_awq.sh" "$@"
