# Project State

- **Current Milestone**: `LIVE_REAL` Execution, Parity, Telemetry & Guardrail Exposure Complete (`85/85` tests) — SL-L pre-reduction & fast poll, breakeven SL exclusion, 65x charge parity, `min_day_high=90.0` default, restart `consec_sl` replay, `LIVE_REAL` balance fix, EOD slippage & health scoring, and `/live` + `/` guardrail UI controls.
- **Active Surveillance Config**: `mode="LIVE"`, `strategy_type="BOTH"`, `min_day_high=90.0`, `enable_2sl_trend_freeze=true`, `lock_leg_after_target_win=true`, `post_sl_cooldown_seconds=20`, `realistic_paper_charges=true`, `daily_loss_limit_pct=6.0`, `resting_limit_entries=true`, `entry_cutoff_time="14:15"`
- **Next Gate**: Remaining `8` of `10` clean `1:1` Virtual `LIVE` validation sessions (`2/10` done: `2026-12-09`, `2026-12-10`) -> `1`-lot `LIVE_REAL` smoke session -> full `LIVE_REAL` launch (`127.0.0.1:8001` SSH tunnel)
- **Date**: 2026-12-10
