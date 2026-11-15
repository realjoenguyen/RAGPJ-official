#!/bin/bash
# Start automatic SSH tunnels for Judge vLLM server (port 8003)
# This sets up reverse SSH tunnels from AWS instances to local judge vLLM server
# Use this when running with --judge_seperate_vllm and evaluation is on AWS (same as planner/grounding tunnels)
#
# Usage: ./GTA1_tunnels_judge.sh

# Get the directory where this script is located and parent directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Load configuration from .env file (check both script dir and parent dir)
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    source "$SCRIPT_DIR/.env"
    set +a
elif [ -f "$PARENT_DIR/.env" ]; then
    set -a
    source "$PARENT_DIR/.env"
    set +a
fi

# Default values (SSH_KEY from .env or derived from AWS_KEY_NAME)
SSH_KEY=${SSH_KEY:-"$PARENT_DIR/osworld-key-oregon.pem"}
SSH_USER=${SSH_USER:-"ubuntu"}
JUDGE_PORT=8003  # Judge always uses port 8003
AWS_REGION=${AWS_REGION:-"us-west-2"}

# These tunnels are for AWS only. With Singularity, VMs run locally/same network and don't need tunnels.
if [ ! -f "$SSH_KEY" ]; then
    echo "⚠️  SSH key not found: $SSH_KEY"
    echo "    These tunnels are for the AWS provider (so EC2 instances can reach your local vLLM)."
    echo "    With --provider_name singularity you don't need them; exiting."
    exit 0
fi

echo "🔗 Setting up SSH tunnels for Judge vLLM server..."
echo "📡 Local Port: $JUDGE_PORT"
echo "🌍 Region: $AWS_REGION"
echo ""

cd "$PARENT_DIR"
python auto_setup_vllm_tunnels.py \
    --ssh-key ${SSH_KEY} \
    --ssh-user ${SSH_USER} \
    --local-port ${JUDGE_PORT} \
    --remote-port ${JUDGE_PORT} \
    --region ${AWS_REGION}
