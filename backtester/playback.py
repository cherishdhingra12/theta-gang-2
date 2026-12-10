import time
import threading
import queue
import datetime
import pandas as pd
import numpy as np
import pytz
from engine import (
    download_nifty_spot_data,
    black_scholes,
    get_time_to_expiry_years,
    round_to_nearest_strike,
    get_trailed_sl
)

try:
    from storage import round_to_tick, calculate_zerodha_option_charges
except ImportError:
    from live_bot.storage import round_to_tick, calculate_zerodha_option_charges

class PlaybackManager:
    def __init__(self):
        self.status = "STOPPED"  # RUNNING, PAUSED, STOPPED
        self.speed = 1.0        # multiplier: 1x, 5x, 10x, 60x (bars per second)
        self.date_str = ""      # Selected playback date YYYY-MM-DD
        self.symbol = "^NSEI"
        
        self.df = None          # 1m data for the day
        self.current_idx = 0
        
        self.thread = None
        self.lock = threading.Lock()
        self.clients = []       # List of queues to stream to connected clients
        
        # State variables
        self.capital = 200000.0
        self.realized_pnl = 0.0
        self.realized_charges = 0.0
        self.active_trades = []
        self.strategy_state = {}

        # Strategy parameters (Phase B live parity)
        self.strategy_type = 'BOTH'
        self.strike_offset_pe = 100
        self.strike_offset_ce = -100
        self.entry_discount = 0.10
        self.lot_1_target_pct = 0.40
        self.max_reentries = 5
        self.lot_size = 65
        self.iv = 0.15
        self.r = 0.07
        self.enable_2sl_trend_freeze = True
        self.lock_leg_after_target_win = True
        self.runaway_block_pct = 0.50
        self.runaway_unlock_on_reversion = True
        self.post_sl_cooldown_seconds = 20
        self.entry_cutoff_time = '14:15'
        self.min_day_high = 90.0
        self.realistic_paper_charges = True
        self.session_id = 0

    def register_client(self):
        q = queue.Queue(maxsize=100)
        self.clients.append(q)
        return q

    def unregister_client(self, q):
        if q in self.clients:
            self.clients.remove(q)

    def broadcast(self, data):
        for q in list(self.clients):
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    def start(self, symbol, date_str, speed, capital, strategy_type, strike_offset_pe, strike_offset_ce,
              entry_discount, lot_1_target, max_reentries, lot_size=65, iv=15.0, r=7.0,
              enable_2sl_trend_freeze=True, lock_leg_after_target_win=True,
              runaway_block_pct=50.0, runaway_unlock_on_reversion=True,
              post_sl_cooldown_seconds=20, entry_cutoff_time='14:15',
              realistic_paper_charges=True, min_day_high=90.0):
        with self.lock:
            if self.status != "STOPPED":
                # Stop existing first
                self._stop_internal()
                
            self.symbol = symbol
            self.date_str = date_str
            self.speed = float(speed)
            self.capital = float(capital)
            self.realized_pnl = 0.0
            self.realized_charges = 0.0
            self.active_trades = []
            self.strategy_state = {}
            
            self.strategy_type = strategy_type
            self.strike_offset_pe = int(strike_offset_pe)
            self.strike_offset_ce = int(strike_offset_ce)
            self.entry_discount = float(entry_discount) / 100.0
            self.lot_1_target_pct = float(lot_1_target) / 100.0
            self.max_reentries = int(max_reentries)
            self.lot_size = int(lot_size)
            self.iv = float(iv) / 100.0
            self.r = float(r) / 100.0
            self.enable_2sl_trend_freeze = bool(enable_2sl_trend_freeze)
            self.lock_leg_after_target_win = bool(lock_leg_after_target_win)
            self.runaway_block_pct = float(runaway_block_pct) / 100.0
            self.runaway_unlock_on_reversion = bool(runaway_unlock_on_reversion)
            self.post_sl_cooldown_seconds = int(post_sl_cooldown_seconds)
            self.entry_cutoff_time = str(entry_cutoff_time or '').strip()
            self.min_day_high = float(min_day_high or 0.0)
            self.realistic_paper_charges = bool(realistic_paper_charges)
            
            # Fetch data for the specified date
            # To get enough historical context, download 7d and filter for the day
            full_df = download_nifty_spot_data(self.symbol, period="7d")
            
            # Filter for date_str
            target_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
            full_df['DateOnly'] = full_df['Datetime'].dt.date
            self.df = full_df[full_df['DateOnly'] == target_date].sort_values('Datetime').reset_index(drop=True)
            
            if self.df.empty:
                # If yfinance has no data (e.g. weekend or outside 7d), generate synthetic data for that date
                from engine import generate_synthetic_spot_data
                print(f"No real data found for {date_str}. Generating synthetic day...")
                synthetic_df = generate_synthetic_spot_data(days=1)
                # Force datetimes to target_date
                synthetic_df['DateOnly'] = target_date
                # Re-adjust Datetime timestamps to be target_date
                adjusted_rows = []
                for _, row in synthetic_df.iterrows():
                    dt = row['Datetime'].astimezone(pytz.timezone('Asia/Kolkata'))
                    new_dt = dt.replace(year=target_date.year, month=target_date.month, day=target_date.day)
                    row['Datetime'] = new_dt
                    adjusted_rows.append(row)
                self.df = pd.DataFrame(adjusted_rows).sort_values('Datetime').reset_index(drop=True)
                
            self.current_idx = 0
            self.session_id += 1
            current_session = self.session_id
            self.status = "RUNNING"
            
            # Start loop thread
            self.thread = threading.Thread(target=self._run_loop, args=(current_session, self.df), daemon=True)
            self.thread.start()
            print(f"Playback started for {date_str} at speed {speed}x")

    def pause(self):
        with self.lock:
            if self.status == "RUNNING":
                self.status = "PAUSED"
                self.broadcast({"event": "status", "status": "PAUSED", "log": "Simulation Paused."})

    def resume(self):
        with self.lock:
            if self.status == "PAUSED":
                self.status = "RUNNING"
                self.broadcast({"event": "status", "status": "RUNNING", "log": "Simulation Resumed."})

    def stop(self):
        with self.lock:
            self._stop_internal()

    def _stop_internal(self):
        self.status = "STOPPED"
        self.broadcast({"event": "status", "status": "STOPPED", "log": "Simulation Stopped."})
        # Wait for thread to finish if running
        self.df = None
        self.current_idx = 0

    def set_speed(self, speed):
        with self.lock:
            self.speed = float(speed)
            self.broadcast({"event": "speed", "speed": self.speed, "log": f"Speed changed to {self.speed}x."})

    @staticmethod
    def _parse_cutoff_time(cutoff_str):
        if not cutoff_str:
            return None
        try:
            parts = [int(p) for p in str(cutoff_str).strip().split(':')]
            return datetime.time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
        except Exception:
            return datetime.time(14, 15)

    def _record_exit_pnl(self, state, entry_price, exit_price, lots):
        gross_pnl = (float(entry_price) - float(exit_price)) * lots * self.lot_size
        include_entry = state.get('entry_brokerage_pending', True)
        state['entry_brokerage_pending'] = False
        charges = (
            calculate_zerodha_option_charges(
                float(entry_price), float(exit_price), lots * self.lot_size, include_entry_brokerage=include_entry
            )
            if self.realistic_paper_charges else 0.0
        )
        self.realized_pnl += gross_pnl
        self.realized_charges += charges
        return gross_pnl, charges

    def _init_strategy_state(self, df):
        bars_before_930 = df[df['Datetime'].dt.time <= datetime.time(9, 30)]
        spot_930 = 23000.0 if bars_before_930.empty else bars_before_930.iloc[-1]['Close']
        pe_strike = round_to_nearest_strike(spot_930 + self.strike_offset_pe)
        ce_strike = round_to_nearest_strike(spot_930 + self.strike_offset_ce)

        def _leg_template(strike):
            return {
                'day_high': 0.0, 'open_premium': 0.0, 'entry_count': 0, 'position': None,
                'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0,
                'min_price': float('inf'), 'unrealized': 0.0, 'strike': strike,
                'price': 0.0, 'runaway_blocked': False, 'consecutive_sl': 0,
                'sl_frozen': False, 'won_today': False, 'cooldown_until': None,
                'above_entry_threshold': None, 'entry_brokerage_pending': True,
            }

        self.strategy_state = {'PE': _leg_template(pe_strike), 'CE': _leg_template(ce_strike)}
        return pe_strike, ce_strike

    def _process_playback_bar(self, bar, cutoff_t):
        dt = bar['Datetime']
        t_time = dt.time()
        spot_close = bar['Close']
        t_years = get_time_to_expiry_years(dt)

        modes = []
        if self.strategy_type in ['PE_SELL', 'BOTH']:
            modes.append('PE')
        if self.strategy_type in ['CE_SELL', 'BOTH']:
            modes.append('CE')

        log_messages = []
        for opt_type in modes:
            state = self.strategy_state[opt_type]
            strike = state['strike']

            if opt_type == 'CE':
                o_open = black_scholes(bar['Open'], strike, t_years, self.r, self.iv, 'CE')
                o_high = black_scholes(bar['High'], strike, t_years, self.r, self.iv, 'CE')
                o_low = black_scholes(bar['Low'], strike, t_years, self.r, self.iv, 'CE')
                o_close = black_scholes(spot_close, strike, t_years, self.r, self.iv, 'CE')
            else:
                o_open = black_scholes(bar['Open'], strike, t_years, self.r, self.iv, 'PE')
                o_high = black_scholes(bar['Low'], strike, t_years, self.r, self.iv, 'PE')
                o_low = black_scholes(bar['High'], strike, t_years, self.r, self.iv, 'PE')
                o_close = black_scholes(spot_close, strike, t_years, self.r, self.iv, 'PE')

            if state['open_premium'] <= 0.0 and o_open > 0.0:
                state['open_premium'] = o_open

            if t_time <= datetime.time(9, 30):
                if o_high > state['day_high']:
                    state['day_high'] = o_high
                    log_messages.append(f"[{dt.strftime('%H:%M')}] {opt_type} Day High X updated to {state['day_high']:.2f}")
                state['price'] = o_close
                continue

            if self.runaway_block_pct > 0 and state['open_premium'] > 0:
                if not state['runaway_blocked'] and o_high >= state['open_premium'] * (1.0 + self.runaway_block_pct):
                    state['runaway_blocked'] = True
                    state['above_entry_threshold'] = False
                    log_messages.append(f"[{dt.strftime('%H:%M')}] {opt_type} Runaway Block (+{int(self.runaway_block_pct*100)}%) activated")
                elif state['runaway_blocked'] and self.runaway_unlock_on_reversion and o_low <= state['open_premium']:
                    state['runaway_blocked'] = False
                    state['above_entry_threshold'] = False
                    log_messages.append(f"[{dt.strftime('%H:%M')}] {opt_type} Runaway Block unlocked on reversion")

            if t_time >= datetime.time(15, 15):
                if state['position'] is not None:
                    exit_price = round_to_tick(o_close)
                    lots = 2 if state['position'] == 'SHORT_2_LOTS' else 1
                    pnl, _ = self._record_exit_pnl(state, state['entry_price'], exit_price, lots)
                    log_messages.append(f"[{dt.strftime('%H:%M')}] [SQUARE-OFF] {opt_type} Sell {lots} Lot(s) Closed at {exit_price:.2f} (PnL: +₹{pnl:.2f})")
                    state['position'] = None
                    state['unrealized'] = 0.0
                    state['above_entry_threshold'] = None
                state['price'] = o_close
                continue

            if state['position'] is None:
                if o_high > state['day_high']:
                    state['day_high'] = o_high
                    log_messages.append(f"[{dt.strftime('%H:%M')}] {opt_type} Day High X updated to {state['day_high']:.2f}")

                target_entry = round_to_tick(state['day_high'] * (1.0 - self.entry_discount))
                if state.get('above_entry_threshold') is None:
                    grace_lo = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
                    if state['entry_count'] == 0 and grace_lo <= o_open <= target_entry:
                        state['above_entry_threshold'] = True
                    else:
                        state['above_entry_threshold'] = (o_open > target_entry)
                if o_high > target_entry:
                    state['above_entry_threshold'] = True

                in_cooldown = state['cooldown_until'] is not None and dt < state['cooldown_until']
                past_cutoff = cutoff_t is not None and t_time >= cutoff_t
                below_floor = bool(self.min_day_high > 0 and state['day_high'] < self.min_day_high)
                leg_locked = (self.lock_leg_after_target_win and state['won_today']) or state['sl_frozen'] or state['runaway_blocked'] or below_floor

                if not leg_locked and not in_cooldown and not past_cutoff and state['entry_count'] < self.max_reentries:
                    if state.get('above_entry_threshold', False) and o_low <= target_entry and target_entry > 0:
                        state['position'] = 'SHORT_2_LOTS'
                        state['entry_price'] = target_entry
                        state['entry_count'] += 1
                        state['current_sl'] = round_to_tick(state['day_high'])
                        state['target'] = round_to_tick(state['day_high'] * (1.0 - self.lot_1_target_pct))
                        state['min_price'] = o_low
                        state['above_entry_threshold'] = None
                        state['entry_brokerage_pending'] = True
                        log_messages.append(f"[{dt.strftime('%H:%M')}] [ENTRY #{state['entry_count']}] Shorted 2 Lots of {opt_type} {strike} at {target_entry:.2f} (SL: {state['current_sl']:.2f} | Tgt: {state['target']:.2f})")

            elif state['position'] == 'SHORT_2_LOTS':
                state['min_price'] = min(state['min_price'], o_low)
                if state['min_price'] <= state['day_high'] * 0.7:
                    state['current_sl'] = round_to_tick(min(state['current_sl'], state['day_high'] * 0.9))
                state['unrealized'] = (state['entry_price'] - o_close) * 2 * self.lot_size

                if o_high >= state['current_sl']:
                    pnl, sl_chg = self._record_exit_pnl(state, state['entry_price'], state['current_sl'], 2)
                    state['position'] = None
                    state['unrealized'] = 0.0
                    state['above_entry_threshold'] = None
                    state['cooldown_until'] = dt + datetime.timedelta(seconds=self.post_sl_cooldown_seconds)
                    if pnl < 0:
                        state['consecutive_sl'] += 1
                        if self.enable_2sl_trend_freeze and state['consecutive_sl'] >= 2:
                            state['sl_frozen'] = True
                            log_messages.append(f"[{dt.strftime('%H:%M')}] [2-SL FREEZE] {opt_type} frozen after 2 consecutive SLs")
                    log_messages.append(f"[{dt.strftime('%H:%M')}] [STOP LOSS] {opt_type} SL hit at {state['current_sl']:.2f} (PnL: ₹{pnl:.2f})")
                    state['day_high'] = max(state['day_high'], o_high)

                elif o_low <= state['target']:
                    pnl, _ = self._record_exit_pnl(state, state['entry_price'], state['target'], 1)
                    state['position'] = 'SHORT_1_LOT'
                    state['consecutive_sl'] = 0
                    state['won_today'] = True
                    state['unrealized'] = (state['entry_price'] - o_close) * self.lot_size
                    log_messages.append(f"[{dt.strftime('%H:%M')}] [TARGET LOT 1] {opt_type} Target reached at {state['target']:.2f} (Realized: +₹{pnl:.2f})")
                    state['current_sl'] = round_to_tick(get_trailed_sl(state['min_price'], state['day_high']))

            elif state['position'] == 'SHORT_1_LOT':
                state['min_price'] = min(state['min_price'], o_low)
                state['current_sl'] = round_to_tick(get_trailed_sl(state['min_price'], state['day_high']))
                state['unrealized'] = (state['entry_price'] - o_close) * self.lot_size

                if o_high >= state['current_sl']:
                    pnl, _ = self._record_exit_pnl(state, state['entry_price'], state['current_sl'], 1)
                    state['position'] = None
                    state['unrealized'] = 0.0
                    state['above_entry_threshold'] = None
                    state['cooldown_until'] = dt + datetime.timedelta(seconds=self.post_sl_cooldown_seconds)
                    log_messages.append(f"[{dt.strftime('%H:%M')}] [TRAILING SL] {opt_type} Trailing SL hit at {state['current_sl']:.2f} (PnL: ₹{pnl:.2f})")
                    state['day_high'] = max(state['day_high'], o_high)

            state['price'] = o_close

        return dt, spot_close, log_messages

    def _run_loop(self, session_id, df):
        df_len = len(df)
        pe_strike, ce_strike = self._init_strategy_state(df)
        cutoff_t = self._parse_cutoff_time(self.entry_cutoff_time)

        self.broadcast({
            "event": "log",
            "log": f"Setting up Strategy. PE Strike: {pe_strike} | CE Strike: {ce_strike}"
        })

        while self.current_idx < df_len and session_id == self.session_id:
            if self.status == "STOPPED":
                break
            if self.status == "PAUSED":
                time.sleep(0.5)
                continue

            bar = df.iloc[self.current_idx]
            dt, spot_close, log_messages = self._process_playback_bar(bar, cutoff_t)

            total_unrealized = sum(s.get('unrealized', 0.0) for s in self.strategy_state.values())
            net_realized = self.realized_pnl - self.realized_charges
            balance = self.capital + net_realized + total_unrealized
            pe_packet = self.strategy_state['PE'] if self.strategy_type in ['PE_SELL', 'BOTH'] else None
            ce_packet = self.strategy_state['CE'] if self.strategy_type in ['CE_SELL', 'BOTH'] else None

            tick_packet = {
                "event": "tick",
                "datetime": dt.strftime('%Y-%m-%d %H:%M'),
                "spot": round(spot_close, 2),
                "account": {
                    "balance": round(balance, 2),
                    "realized_pnl": round(self.realized_pnl, 2),
                    "charges": round(self.realized_charges, 2),
                    "net_realized_pnl": round(net_realized, 2),
                    "unrealized_pnl": round(total_unrealized, 2),
                    "capital": self.capital
                },
                "pe": {
                    "strike": pe_packet['strike'],
                    "price": round(pe_packet['price'], 2),
                    "day_high": round(pe_packet['day_high'], 2),
                    "position": str(pe_packet['position']),
                    "entry_price": round(pe_packet['entry_price'], 2),
                    "sl": round(pe_packet['current_sl'], 2),
                    "target": round(pe_packet['target'], 2),
                    "reentries": pe_packet['entry_count']
                } if pe_packet else {},
                "ce": {
                    "strike": ce_packet['strike'],
                    "price": round(ce_packet['price'], 2),
                    "day_high": round(ce_packet['day_high'], 2),
                    "position": str(ce_packet['position']),
                    "entry_price": round(ce_packet['entry_price'], 2),
                    "sl": round(ce_packet['current_sl'], 2),
                    "target": round(ce_packet['target'], 2),
                    "reentries": ce_packet['entry_count']
                } if ce_packet else {},
                "logs": log_messages
            }

            self.broadcast(tick_packet)
            self.current_idx += 1
            time.sleep(1.0 / self.speed)

        if session_id == self.session_id:
            self.status = "STOPPED"
            self.broadcast({"event": "status", "status": "STOPPED", "log": "Simulation completed."})

# Global manager instance
playback_manager = PlaybackManager()
