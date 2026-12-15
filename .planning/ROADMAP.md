# Theta Gang 2 — Production Rollout Roadmap

**Goal**: Safely transition `Theta_Gang_2` from `LIVE` (live-feed paper trading) to `LIVE_REAL` (real capital on Zerodha Kite Connect) with verified execution safety, resolved CE-leg drag, and secure operations.

> See [MASTER_PLAN.md](./MASTER_PLAN.md) for the complete 4-workstream execution blueprint backed by 311-trade empirical counterfactuals.

## Phases

### Phase 1: `LIVE_REAL` Execution Hardening *(Completed)*
- [x] Add NSE `0.05` tick-size rounding (`round_to_tick`) across all `LIMIT` and `SL-L` prices/triggers (`live_bot/live_feed.py`).
- [x] Add Entry Fill Verification Gate (`_resolve_entry_order_real`): only transition state and arm `SL-L` if entry fills; cancel stale `OPEN` orders cleanly and handle 1-lot partial fills safely.
- [x] Add SL-L Completion Verification & Double-Buy Guard (`_close_position_real`): query `kite.order_history(sl_order_id)` on SL hits, 15:15 square-off, and panic exit so already-filled exchange SLs never double-buy.
- [x] Fix Prospective Pre-Trade Margin Guard (`calculate_margins` with `extra_leg`/`extra_lots` + realistic `₹1.70L/lot` SPAN+Exposure fallback aligned with `get_margin_metrics`).
- [x] Add 5 mocked `LIVE_REAL` unit tests in `tests/test_live.py` (33/33 suite passing).
- [x] Fix remaining 6 `LIVE_REAL` operational blockers: `14:15` entry cutoff + `engine.py` rule parity, `is_resting_real` order poll throttling + `ws.on_order_update` + odd partial cleanup, `market_protection=-1` + `_close_position_real` residual sweep, `_instruments_lock` + NFO pre-warmup + Watchdog `_sync_in_progress` guard.

### Phase 2: Forward Validation & CE-Leg Backtest Analysis *(Code/Backtest Done; Forward Sample Ongoing)*
- [x] Run empirical + 1-month spot backtest comparison in `.planning/PHASE2_ANALYSIS.md` (`PE_SELL` PF `2.00` / MaxDD `1.35%` vs `BOTH` PF `1.29` / MaxDD `3.80%`).
- [ ] Accumulate 10 `LIVE` clean parity validation sessions before switching `config.json` to `LIVE_REAL`.

### Phase 3: Security & Controlled Real-Money Rollout *(Nginx & Completion Parity Done; Validation Gate Ongoing)*
- [x] Add HTTPS reverse proxy template (`deploy/Caddyfile`), bind Nginx to `127.0.0.1:8001` (`deploy/nginx-nifty-dashboard.conf`) for SSH tunnel access, and step-by-step rollout checklist (`deploy/PHASE3_ROLLOUT.md`).
- [x] Deploy Phase 1 code to Oracle VPS (`140.238.241.115`) and apply `127.0.0.1:8001` Nginx bind with HttpOnly session cookies & CSRF protection.
- [x] Complete final `LIVE_REAL` execution, backtester/playback `65x` charge parity, `min_day_high=90.0` floor, slippage/health EOD telemetry, and `/live` + `/` guardrail UI exposure (`85/85` tests).
- [x] Complete Part 1 audit remediation & self-healing fixes (`_sync_session` fallback, `1-vs-2` lot drift heal, `2027` holiday table + custom overlay + alert, `09:30` initial quote sync, net-PnL metrics, `/paper` guardrails, lazy Playwright import, `90/90` tests).
- [x] Complete Dec 15 Expiry ELM hardening & Option A `₹6,75,000` calibration (live flat `basket_order_margins()`, `initial` guard, `09:15` headroom diagnostic, `15m`/1-hr dedup, VPS orphan cleanup, stopped margin hydration, `HOLIDAY_CALENDAR_UNVERIFIED` weekly dedup).
- [ ] Complete remaining `5` of `10` clean `1:1` Virtual `LIVE` parity sessions (`5/10` done: `2026-12-09..15`) under `₹6.75L` Option A sizing, finalize `2027` NSE circular, run supervised `1`-lot `LIVE_REAL` smoke test, then begin full `LIVE_REAL` burn-in.
