#!/bin/bash
set -euo pipefail

# Deploy tracked repository code safely to Oracle VPS (/opt/nifty_intraday_backtester)
# while preserving runtime state (.env, live_trades.json, live_state.json*, symbol_knowledge.json, config.json).
VPS_USER="${VPS_USER:-ubuntu}"
VPS_HOST="${1:-140.238.241.115}"
SSH_KEY="${2:-$HOME/.ssh/oracle_vm}"
REMOTE_DIR="${REMOTE_DIR:-/opt/nifty_intraday_backtester}"
SSH_OPTS=(-i "$SSH_KEY" -o StrictHostKeyChecking=no)

echo "=== DEPLOYING TO $VPS_USER@$VPS_HOST:$REMOTE_DIR ==="

COPYFILE_DISABLE=1 tar \
    --exclude='venv' \
    --exclude='__pycache__' \
    --exclude='.git' \
    --exclude='.env' \
    --exclude='*.log' \
    --exclude='live_trades.json' \
    --exclude='live_state.json*' \
    --exclude='symbol_knowledge.json' \
    --exclude='config.json' \
    --exclude='scratch' \
    --exclude='._*' \
    -cf - app.py requirements.txt backtester live_bot static templates tests deploy \
    | ssh "${SSH_OPTS[@]}" "$VPS_USER@$VPS_HOST" \
        "tar -xf - -C '$REMOTE_DIR' && find '$REMOTE_DIR' -name '._*' -delete && cd '$REMOTE_DIR' && ./venv/bin/python -u -m unittest tests/test_live.py tests/test_engine.py tests/test_holidays.py -v"

echo "=== RESTARTING nifty-bot.service ==="
ssh "${SSH_OPTS[@]}" "$VPS_USER@$VPS_HOST" "sudo systemctl restart nifty-bot.service && sleep 2 && systemctl is-active nifty-bot.service"
echo "=== DEPLOY COMPLETE ==="
