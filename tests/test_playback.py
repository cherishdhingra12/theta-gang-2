import datetime
import os
import sys
import unittest

import pandas as pd
import pytz

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'backtester'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_bot'))

from playback import PlaybackManager


def _build_day_df(spot_fn):
    ist = pytz.timezone('Asia/Kolkata')
    base = ist.localize(datetime.datetime(2026, 12, 10, 9, 15, 0))
    rows = []
    for m in range(376):
        dt = base + datetime.timedelta(minutes=m)
        spot = float(spot_fn(m))
        rows.append({
            'Datetime': dt,
            'Open': spot,
            'High': spot + 2.0,
            'Low': spot - 2.0,
            'Close': spot,
            'Volume': 100,
        })
    return pd.DataFrame(rows)


class TestPlaybackParity(unittest.TestCase):
    def test_defaults_and_1415_entry_cutoff(self):
        pm = PlaybackManager()
        self.assertEqual(pm.lot_size, 65)
        self.assertTrue(pm.enable_2sl_trend_freeze)
        self.assertTrue(pm.lock_leg_after_target_win)
        self.assertEqual(pm.entry_cutoff_time, '14:15')

        # Spot flat before 14:16, then drops PE premium sharply afterwards
        df = _build_day_df(lambda m: 22950.0 if m < 301 else 23350.0)
        pm.strategy_type = 'PE_SELL'
        pm.iv = 0.20
        pm._init_strategy_state(df)
        cutoff = pm._parse_cutoff_time('14:15')
        for _, bar in df.iterrows():
            pm._process_playback_bar(bar, cutoff)
        self.assertEqual(pm.strategy_state['PE']['entry_count'], 0)

    def test_1_win_done_and_2sl_freeze_and_charges(self):
        # Test 1-Win-Done stops re-entry after Target (Lot 1)
        def win_then_dip(m):
            if m < 20:
                return 22850.0
            if m < 100:
                return 23300.0
            if m < 180:
                return 22850.0
            return 23300.0

        pm = PlaybackManager()
        pm.strategy_type = 'PE_SELL'
        pm.iv = 0.20
        df = _build_day_df(win_then_dip)
        pm._init_strategy_state(df)
        cutoff = pm._parse_cutoff_time('')
        for _, bar in df.iterrows():
            pm._process_playback_bar(bar, cutoff)
        self.assertEqual(pm.strategy_state['PE']['entry_count'], 1)
        self.assertTrue(pm.strategy_state['PE']['won_today'])
        # Exact 65x charge scaling: Target (Lot 1, 65 qty) + 15:15 square-off (65 qty) > ₹100 combined
        self.assertGreater(pm.realized_charges, 100.0)

        # min_day_high floor skips entries cleanly when threshold exceeds option Day High
        pm_floor = PlaybackManager()
        pm_floor.strategy_type = 'PE_SELL'
        pm_floor.iv = 0.20
        pm_floor.min_day_high = 5000.0
        pm_floor._init_strategy_state(df)
        for _, bar in df.iterrows():
            pm_floor._process_playback_bar(bar, cutoff)
        self.assertEqual(pm_floor.strategy_state['PE']['entry_count'], 0)

        # Test 2-SL Trend Freeze halts after 2 consecutive losing SLs (isolate BS option whipsaws cleanly)
        def whipsaw_twice(m):
            if m < 16:
                return 22900.0  # 09:30 close sets pe_strike=23000 & X ~ 261
            if m < 30:
                return 22950.0  # enters #1 inside initial grace band without hitting 0.7X
            if m < 45:
                return 22830.0  # spikes UP past X -> losing SL #1 (new X ~ 300)
            if m < 55:
                return 22815.0  # rebound > 0.9X=270 to arm above_entry_threshold=True
            if m < 70:
                return 22890.0  # dip <= 0.9X=270 enters #2 without hitting 0.7X
            if m < 85:
                return 22740.0  # losing SL #2 -> sets sl_frozen=True
            return 23300.0      # third dip must stay frozen

        pm2 = PlaybackManager()
        pm2.strategy_type = 'PE_SELL'
        pm2.iv = 0.20
        pm2.runaway_block_pct = 0.0
        df2 = _build_day_df(whipsaw_twice)
        pm2._init_strategy_state(df2)
        for _, bar in df2.iterrows():
            pm2._process_playback_bar(bar, cutoff)
        self.assertTrue(pm2.strategy_state['PE']['sl_frozen'])
        self.assertEqual(pm2.strategy_state['PE']['entry_count'], 2)


if __name__ == '__main__':
    unittest.main()
