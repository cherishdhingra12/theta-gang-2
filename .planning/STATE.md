# Project State

- **Current Milestone**: `LIVE_REAL` Readiness & Strategy Parity — `14:15` entry cutoff + `engine.py` parity, resting limit poll throttling + `ws.on_order_update`, `market_protection=-1` + residual exit sweep, `_instruments_lock` + NFO warmup + Watchdog sync guard, `127.0.0.1:8001` Nginx SSH tunnel bind
- **Active Surveillance Config**: `mode="LIVE"`, `strategy_type="BOTH"`, `enable_2sl_trend_freeze=true`, `lock_leg_after_target_win=true`, `post_sl_cooldown_seconds=20`, `realistic_paper_charges=true`, `daily_loss_limit_pct=6.0`, `resting_limit_entries=true`, `entry_cutoff_time="14:15"`
- **Next Gate**: Remaining `9` of `10` clean `1:1` Virtual `LIVE` validation sessions -> `LIVE_REAL` launch (Nginx bound to `127.0.0.1:8001` + SSH tunnel)
- **Date**: 2026-12-10
