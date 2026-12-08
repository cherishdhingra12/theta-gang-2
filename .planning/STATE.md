# Project State

- **Current Milestone**: Pre-Market Readiness & Full VPS Parity — Passive Token Consumer (single external minter), `engine.py` `80/90/95%` trail sync, isolated tests, Waitress/Nginx SSE & rate-limit hardening (54/54 tests)
- **Active Surveillance Config**: `mode="LIVE"`, `strategy_type="BOTH"`, `enable_2sl_trend_freeze=true`, `lock_leg_after_target_win=true`, `post_sl_cooldown_seconds=20`, `realistic_paper_charges=true`, `daily_loss_limit_pct=6.0`, `resting_limit_entries=true`
- **Next Gate**: 10-session clean `1:1` Virtual `LIVE` validation -> `LIVE_REAL` launch + closed HTTP port `8001` (SSH tunnel / Caddy TLS)
- **Date**: 2026-12-08
