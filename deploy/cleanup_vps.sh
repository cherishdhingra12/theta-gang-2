#!/bin/bash
set -euo pipefail

# Remove stale untracked scratch CSVs, backups, and pre-flight notes on Oracle VPS
# while preserving live ledgers (.env, config.json, live_trades.json, live_state.json, symbol_knowledge.json, _backups).
VPS_USER="${VPS_USER:-ubuntu}"
VPS_HOST="${1:-140.238.241.115}"
SSH_KEY="${2:-$HOME/.ssh/oracle_vm}"
REMOTE_DIR="${REMOTE_DIR:-/opt/nifty_intraday_backtester}"

ssh -i "$SSH_KEY" -o StrictHostKeyChecking=no "$VPS_USER@$VPS_HOST" bash -s <<EOF
set -euo pipefail
cd "$REMOTE_DIR"
rm -f backtest_trades_1mo.csv config.json.bak-* pre_flight_certification_*.md nifty_bot_memory.md project_memory.md
rm -f live_bot/live_feed.py.bak_* live_bot/market_client.py
find "$REMOTE_DIR" -name '._*' -delete
echo "Cleaned stale VPS scratch artifacts in $REMOTE_DIR"
ls -la "$REMOTE_DIR"
EOF
