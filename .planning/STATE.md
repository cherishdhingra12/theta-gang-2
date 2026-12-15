# Project State

- **Current Milestone**: Expiry Margin Hardening & Stopped Margin/Parity Remediation Complete (`95/95` tests) — dynamic `basket_order_margins()` flat UI margin card + persisted snapshot & stopped expiry/strategy fallback, `initial` margin guard, `09:15` pre-flight margin headroom check, `15m`/1-hr margin alert & anomaly dedup, `HOLIDAY_CALENDAR_UNVERIFIED` weekly dedup, `₹6,75,000` Option A capital sizing across `/`, `/paper`, `/live`, and VPS/local clutter cleanup.
- **Active Surveillance Config**: `mode="LIVE"`, `capital=675000.0`, `strategy_type="BOTH"`, `min_day_high=90.0`, `enable_2sl_trend_freeze=true`, `lock_leg_after_target_win=true`, `post_sl_cooldown_seconds=20`, `realistic_paper_charges=true`, `daily_loss_limit_pct=6.0`, `resting_limit_entries=true`, `entry_cutoff_time="14:15"`
- **Next Gate**: Remaining `5` of `10` clean `1:1` Virtual `LIVE` validation sessions (`5/10` done: `2026-12-09`, `2026-12-10`, `2026-12-11`, `2026-12-14`, `2026-12-15`) -> Stage C funded `1`-lot `LIVE_REAL` smoke session
- **Date**: 2026-12-15
