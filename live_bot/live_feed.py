import copy
import datetime
import json
import os
import queue
import random
import threading
import time

import pandas as pd
import pytz
import yfinance as yf

from engine import round_to_nearest_strike, get_time_to_expiry_years, black_scholes, get_trailed_sl

try:
    from nse_holidays import is_trading_holiday, get_holiday_name, get_market_day_status, is_market_hours_now
    from storage import (
        CREDENTIAL_ENV_MAPPING,
        SECRET_CONFIG_FIELDS,
        round_to_tick,
        calculate_zerodha_option_charges,
        read_json_safe,
        write_json_atomic,
        load_env_file_vars,
        update_env_file_vars,
        create_ledger_backup_zip,
        send_telegram_document_async,
    )
    from broker_kite import KiteBrokerMixin
    from scheduler import AutoPilotScheduler
except ImportError:
    from live_bot.nse_holidays import is_trading_holiday, get_holiday_name, get_market_day_status, is_market_hours_now
    from live_bot.storage import (
        CREDENTIAL_ENV_MAPPING,
        SECRET_CONFIG_FIELDS,
        round_to_tick,
        calculate_zerodha_option_charges,
        read_json_safe,
        write_json_atomic,
        load_env_file_vars,
        update_env_file_vars,
        create_ledger_backup_zip,
        send_telegram_document_async,
    )
    from live_bot.broker_kite import KiteBrokerMixin
    from live_bot.scheduler import AutoPilotScheduler

CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'config.json')
TRADES_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_trades.json')
LIVE_STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_state.json')
SYMBOL_KNOWLEDGE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'symbol_knowledge.json')


def load_env_file():
    load_env_file_vars(os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env'))


load_env_file()


def load_symbol_knowledge():
    return read_json_safe(SYMBOL_KNOWLEDGE_PATH, lambda: {"expiries": {}, "anomalies": []})


def save_symbol_knowledge(knowledge_data):
    return write_json_atomic(SYMBOL_KNOWLEDGE_PATH, knowledge_data)


def record_runtime_anomaly(category, details=None):
    """Persist runtime state/feed anomalies into symbol_knowledge.json for autonomous learning."""
    try:
        data = load_symbol_knowledge()
        if "anomalies" not in data:
            data["anomalies"] = []
        now_iso = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).isoformat()
        if category in ("LOG_FLOOD_THROTTLED", "LOCK_HOLD_DURATION_HIGH", "MARGIN_ENTRY_SUPPRESSED", "PREFLIGHT_MARGIN_SHORTFALL") and isinstance(details, dict):
            key_val = details.get("tag") or details.get("caller") or details.get("leg") or details.get("strategy_type")
            hour_prefix = now_iso[:13]
            if any(
                a.get("category") == category
                and (a.get("tag") or a.get("caller") or a.get("leg") or a.get("strategy_type")) == key_val
                and str(a.get("timestamp", "")).startswith(hour_prefix)
                for a in data["anomalies"]
            ):
                return
        entry = {"timestamp": now_iso, "category": category}
        if isinstance(details, dict):
            entry.update(details)
        data["anomalies"].append(entry)
        data["anomalies"] = data["anomalies"][-50:]
        save_symbol_knowledge(data)
    except Exception as e:
        print(f"Error recording runtime anomaly: {e}")


def load_live_state():
    return read_json_safe(LIVE_STATE_PATH, None)


def save_live_state(state_data):
    return write_json_atomic(LIVE_STATE_PATH, state_data, sanitize=True)


def load_strategy_config():
    config = {
        "auto_pilot": False,
        "mode": "LIVE",
        "capital": 500000.0,
        "strategy_type": "BOTH",
        "strike_offset_pe": 100,
        "strike_offset_ce": -100,
        "entry_discount": 10.0,
        "lot_1_target": 40.0,
        "max_reentries": 5,
        "lot_size": 65,
        "iv": 15.0,
        "r": 7.0,
        "runaway_block_pct": 50.0,
        "runaway_unlock_on_reversion": True,
        "enable_2sl_trend_freeze": True,
        "lock_leg_after_target_win": True,
        "post_sl_cooldown_seconds": 20,
        "realistic_paper_sl_fill": True,
        "realistic_paper_charges": True,
        "daily_loss_limit_pct": 6.0,
        "resting_limit_entries": True,
        "entry_cutoff_time": "14:15",
        "min_day_high": 90.0,
    }
    raw_disk = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r') as f:
                raw_disk = json.load(f)
                config.update(raw_disk)
        except Exception as e:
            print(f"Error loading config.json: {e}")

    # Self-healing single-source secrets: migrate any plaintext secret from config.json to sibling .env
    secret_env_updates = {}
    had_plain_secrets = False
    for ckey in SECRET_CONFIG_FIELDS:
        if ckey in raw_disk and raw_disk[ckey]:
            had_plain_secrets = True
            env_var = CREDENTIAL_ENV_MAPPING[ckey]
            if not os.environ.get(env_var):
                os.environ[env_var] = str(raw_disk[ckey])
                secret_env_updates[env_var] = str(raw_disk[ckey])
    if had_plain_secrets and os.path.exists(CONFIG_PATH):
        env_path = os.path.join(os.path.dirname(CONFIG_PATH), '.env')
        if secret_env_updates:
            update_env_file_vars(env_path, secret_env_updates)
        cleaned = {k: v for k, v in raw_disk.items() if k not in SECRET_CONFIG_FIELDS}
        write_json_atomic(CONFIG_PATH, cleaned)

    for ckey, env_var in CREDENTIAL_ENV_MAPPING.items():
        config[ckey] = os.environ.get(env_var, config.get(ckey, ''))
    return config


def save_strategy_config(config_data):
    try:
        clean_config = config_data.copy()
        env_updates = {}
        for ckey, env_var in CREDENTIAL_ENV_MAPPING.items():
            if ckey in clean_config:
                val = clean_config.pop(ckey)
                if val and str(val) != "********":
                    os.environ[env_var] = str(val)
                    env_updates[env_var] = str(val)

        write_json_atomic(CONFIG_PATH, clean_config)
        if env_updates:
            env_path = os.path.join(os.path.dirname(CONFIG_PATH), '.env')
            update_env_file_vars(env_path, env_updates)
        return True
    except Exception as e:
        print(f"Error saving config.json: {e}")
        return False


def load_live_trades():
    return read_json_safe(TRADES_PATH, list)


def save_live_trade(trade):
    trades = load_live_trades()
    trades.append(trade)
    return write_json_atomic(TRADES_PATH, trades)


def get_today_trade_summary(date_str=None):
    """Compute realized gross, charges, net PnL, and slice count for date_str (defaults to today IST)."""
    if date_str is None:
        date_str = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%Y-%m-%d')
    trades = load_live_trades()
    today_tr = [t for t in trades if t.get('date') == date_str]
    realized = sum(float(t.get('pnl', 0.0) or 0.0) for t in today_tr)
    charges = sum(float(t.get('charges', 0.0) or 0.0) for t in today_tr)
    return {
        "date": date_str,
        "count": len(today_tr),
        "realized_pnl": round(realized, 2),
        "charges": round(charges, 2),
        "net_realized_pnl": round(realized - charges, 2),
    }


def get_inception_summary(unrealized_pnl=0.0):
    trades = load_live_trades()
    if not trades:
        return {
            "total_pnl": round(unrealized_pnl, 2),
            "realized_pnl": 0.0,
            "total_charges": 0.0,
            "net_realized_pnl": 0.0,
            "net_total_pnl": round(unrealized_pnl, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "win_rate": 0.0,
            "profit_factor": "N/A",
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "start_date": "N/A",
        }

    def slice_net(t):
        return float(t['net_pnl']) if t.get('net_pnl') is not None else (float(t.get('pnl', 0.0) or 0.0) - float(t.get('charges', 0.0) or 0.0))

    realized_pnl = sum(float(t.get('pnl', 0.0) or 0.0) for t in trades)
    total_charges = sum(float(t.get('charges', 0.0) or 0.0) for t in trades)
    net_realized_pnl = sum(slice_net(t) for t in trades)
    total_pnl = realized_pnl + float(unrealized_pnl)
    net_total_pnl = net_realized_pnl + float(unrealized_pnl)
    total_trades = len(trades)
    winning_trades = [t for t in trades if slice_net(t) > 0]
    losing_trades = [t for t in trades if slice_net(t) < 0]

    win_count = len(winning_trades)
    lose_count = len(losing_trades)
    win_rate = (win_count / total_trades * 100.0) if total_trades > 0 else 0.0

    gross_profit = sum(slice_net(t) for t in winning_trades)
    gross_loss = abs(sum(slice_net(t) for t in losing_trades))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else "N/A"

    dates = [t.get('date') for t in trades if t.get('date')]
    start_date = min(dates) if dates else "N/A"

    return {
        "total_pnl": round(total_pnl, 2),
        "realized_pnl": round(realized_pnl, 2),
        "total_charges": round(total_charges, 2),
        "net_realized_pnl": round(net_realized_pnl, 2),
        "net_total_pnl": round(net_total_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "total_trades": total_trades,
        "winning_trades": win_count,
        "losing_trades": lose_count,
        "win_rate": round(win_rate, 1),
        "profit_factor": profit_factor,
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "start_date": start_date,
    }


_TG_QUEUE = queue.Queue(maxsize=100)
_TG_WORKER_LOCK = threading.Lock()
_TG_WORKER_STARTED = False


def _telegram_worker():
    import requests
    while True:
        token, chat_id, message = _TG_QUEUE.get()
        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            requests.post(url, json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"}, timeout=5)
        except Exception as e:
            print(f"Error sending Telegram alert: {e}")
        finally:
            _TG_QUEUE.task_done()


def send_telegram_alert(message):
    """Non-blocking background Telegram dispatcher so network stalls never block trading ticks."""
    global _TG_WORKER_STARTED
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    chat_id = os.environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat_id:
        return
    try:
        if not _TG_WORKER_STARTED:
            with _TG_WORKER_LOCK:
                if not _TG_WORKER_STARTED:
                    t = threading.Thread(target=_telegram_worker, daemon=True)
                    t.start()
                    _TG_WORKER_STARTED = True
        _TG_QUEUE.put_nowait((token, chat_id, message))
    except queue.Full:
        pass
    except Exception as e:
        print(f"Error queueing Telegram alert: {e}")


class LiveManager(KiteBrokerMixin):
    """
    Manager for the Live Trading Console.
    Coordinates real-time market feeds, per-leg isolated execution locks,
    strategy evaluation, self-healing reconciliation, and SSE streaming.
    """

    def __init__(self):
        self.status = "STOPPED"
        self.mode = "MOCK"
        self.symbol = "^NSEI"

        self.thread = None
        self.lock = threading.RLock()
        self._leg_locks = {'PE': threading.Lock(), 'CE': threading.Lock()}
        self.clients = []

        self.capital = 500000.0
        self.realized_pnl = 0.0
        self.realized_charges = 0.0
        self.active_trades = []

        self.strategy_type = "BOTH"
        self.strike_offset_pe = 100
        self.strike_offset_ce = -100
        self.entry_discount = 0.10
        self.lot_1_target_pct = 0.40
        self.max_reentries = 5
        self.lot_size = 65
        self.iv = 0.15
        self.r = 0.07

        self.runaway_block_pct = 0.50
        self.runaway_unlock_on_reversion = True
        self.enable_2sl_trend_freeze = True
        self.lock_leg_after_target_win = True
        self.post_sl_cooldown_seconds = 20
        self.realistic_paper_sl_fill = True
        self.realistic_paper_charges = True
        self.daily_loss_limit_pct = 0.06
        self.resting_limit_entries = True
        self.entry_cutoff_time = "14:15"
        self.min_day_high = 90.0
        self.last_peak_reconcile_time = 0.0
        self.last_sl_sync_time = 0.0
        self._instruments_lock = threading.Lock()
        self._sync_in_progress = False
        self._session_telemetry = {
            "entry_slip_pts": [], "sl_slip_pts": [], "target_slip_pts": [],
            "ws_disconnects": 0, "watchdog_heals": 0, "sl_heals": 0,
        }

        self.spot_price = 0.0
        self.simulated_dt = None
        self.strategy_state = {}
        self.session_id = 0
        self.nse_session = None
        self.logs = []

        self.kite = None
        self.feed_source = "MOCK"
        self.disruption_counter = 0
        self.feed_disrupted = False
        self.cached_expiry = None
        self.cached_nfo_instruments = None
        self.cached_nfo_instruments_time = 0.0

        self._loop_error_count = 0
        self.last_tick_time = None

        self.kws = None
        self.websocket_active = False
        self.websocket_tokens = {}
        self.spot_token = None
        self.last_websocket_tick_time = None
        self._ws_generation = 0
        self._ws_connecting_since = 0.0
        self._spawned_sockets = []
        self._strikes_selected_utc = None
        self.eod_audit_date = None
        self.circuit_breaker_tripped = False
        self._cached_broker_margins = None
        self._cached_broker_margins_time = 0.0
        self._cached_calculated_margins = None
        self._cached_calculated_margins_time = 0.0
        self._cached_calculated_margins_key = None

        self.preflight_completed_date = None
        self.last_watchdog_heal_time = 0.0
        self.consecutive_heal_attempts = {}
        self._log_rate_state = {}
        self._last_token_wait_log_mono = None
        self._token_wait_started_mono = None
        self._token_delayed_alert_date = None
        self._last_preflight_attempt_mono = 0.0
        self._margin_fail_log_mono = {}
        self._last_lock_warn_mono = 0.0
        self._unexpected_long_alert_mono = {}

    def _get_leg_lock(self, opt_type):
        locks = getattr(self, '_leg_locks', None)
        if not isinstance(locks, dict):
            locks = {'PE': threading.Lock(), 'CE': threading.Lock()}
            self._leg_locks = locks
        if opt_type not in locks:
            locks[opt_type] = threading.Lock()
        return locks[opt_type]

    def _check_lock_duration(self, caller, start_mono):
        elapsed_ms = (time.monotonic() - start_mono) * 1000.0
        if elapsed_ms >= 500.0:
            now_m = time.monotonic()
            if (now_m - getattr(self, '_last_lock_warn_mono', 0.0)) >= 60.0:
                self._last_lock_warn_mono = now_m
                record_runtime_anomaly("LOCK_HOLD_DURATION_HIGH", {"caller": caller, "ms": round(elapsed_ms, 1)})

    def _close_position_real(self, symbol, qty, state, fallback_price, cancel_first=False):
        """Safely exit a real position without double-buying if exchange SL-L already filled."""
        sl_order_id = state.get('sl_order_id')
        already_filled = 0
        weighted_sum = 0.0

        if sl_order_id:
            if cancel_first:
                self.cancel_zerodha_order(sl_order_id)
            snap = self._get_order_snapshot(sl_order_id)
            if snap:
                if snap["status"] not in ("COMPLETE", "CANCELLED", "REJECTED") and not cancel_first:
                    self.cancel_zerodha_order(sl_order_id)
                    snap = self._get_order_snapshot(sl_order_id) or snap
                f_qty = min(snap["filled_quantity"], qty)
                if f_qty > 0:
                    already_filled = f_qty
                    fill_px = snap["average_price"] if snap["average_price"] > 0 else float(fallback_price)
                    weighted_sum += already_filled * fill_px
                    self.add_log(f"🛡️ [SL VERIFIED] Exchange SL order {sl_order_id} already filled {already_filled} qty @ ₹{fill_px:.2f}.")
            state['sl_order_id'] = None

        remaining_qty = max(0, qty - already_filled)
        if remaining_qty > 0:
            buy_filled, buy_px = self._execute_market_buy_with_sweep(symbol, remaining_qty, fallback_price)
            if buy_filled > 0:
                weighted_sum += buy_filled * buy_px
                already_filled += buy_filled

            if already_filled < qty:
                still_open = qty - already_filled
                self.add_log(f"🚨 [EXIT_RESIDUAL_OPEN] {symbol}: {still_open}/{qty} qty STILL OPEN after MARKET sweep!")
                record_runtime_anomaly("EXIT_RESIDUAL_OPEN", {"symbol": symbol, "qty": qty, "filled": already_filled, "residual": still_open})
                send_telegram_alert(f"🚨 <b>EXIT RESIDUAL OPEN</b>\nSymbol: <code>{symbol}</code>\nTarget Close: {qty} | Filled: {already_filled}\nResidual Open: {still_open}")

        return round(weighted_sum / already_filled, 2) if already_filled > 0 else float(fallback_price)

    def _sync_exchange_sl_order(self, opt_type, strike, qty, trigger_price, current_time, state):
        """Update exchange SL-L trigger/qty; cancel & replace if modify fails while still open."""
        sl_id = state.get('sl_order_id')
        if not (self.mode == "LIVE_REAL" and self.kite and sl_id):
            return True

        if self.modify_zerodha_sl_order(sl_id, trigger_price=trigger_price, quantity=qty):
            return True

        snap = self._get_order_snapshot(sl_id)
        if snap and snap["status"] == "COMPLETE":
            fill_px = snap["average_price"] if snap["average_price"] > 0 else float(trigger_price)
            self.add_log(f"⚠️ [SL FILLED DURING MODIFY] {opt_type} {strike} SL order {sl_id} filled @ ₹{fill_px:.2f}. Reconciling leg.")
            self._finalize_sl_exit(opt_type, strike, state, fill_px, current_time)
            return False

        self.cancel_zerodha_order(sl_id)
        post_cancel = self._get_order_snapshot(sl_id)
        if post_cancel and post_cancel["filled_quantity"] > 0:
            fill_px = post_cancel["average_price"] if post_cancel["average_price"] > 0 else float(trigger_price)
            self._finalize_sl_exit(opt_type, strike, state, fill_px, current_time)
            return False

        symbol = self.get_option_symbol(strike, opt_type, current_time)
        new_sl_res = self.place_zerodha_sl_order(symbol, qty, trigger_price=trigger_price)
        if new_sl_res and new_sl_res.get("order_id") and new_sl_res.get("status") not in ("REJECTED", "CANCELLED"):
            state['sl_order_id'] = new_sl_res["order_id"]
            self.add_log(f"🛡️ [HARD SL REPLACED] {opt_type} {strike} fresh SL-L {state['sl_order_id']} ({qty} qty) @ ₹{round_to_tick(trigger_price):.2f}")
            return True

        state['sl_order_id'] = None
        self.add_log(f"🚨 [CRITICAL SL FALLBACK FAILED] Could not re-arm SL-L for {opt_type} {strike} ({qty} qty)!")
        send_telegram_alert(f"🚨 <b>CRITICAL: SL RE-ARM FAILED</b>\n{opt_type} {strike} ({qty} qty) unprotected!")
        return False

    def _record_sl_outcome(self, state, opt_type, pnl, current_time):
        """Track consecutive losing SLs (breakeven/shifted SLs with pnl >= 0 do not penalize)."""
        if pnl >= 0:
            return
        state['consec_sl'] = state.get('consec_sl', 0) + 1
        if getattr(self, 'enable_2sl_trend_freeze', False) and state['consec_sl'] >= 2:
            state['trend_frozen'] = True
            self.add_log(f"🧊 [2-SL TREND FREEZE] {opt_type} hit {state['consec_sl']} consecutive SLs. Freezing {opt_type} entries for today.")
            send_telegram_alert(f"🧊 <b>2-SL TREND FREEZE</b>\n{opt_type} hit 2 consecutive Stop Losses. Freezing {opt_type} for remainder of day.")

        sl_list = state.get('recent_sl_times', [])
        clean_sl_list = []
        for t in sl_list:
            t_dt = self._normalize_dt_tz(t, current_time)
            if t_dt and hasattr(current_time, '__sub__') and (current_time - t_dt).total_seconds() <= 90 * 60:
                clean_sl_list.append(t_dt)
        clean_sl_list.append(current_time)

        if len(clean_sl_list) >= 3:
            cooldown_end = current_time + datetime.timedelta(minutes=45)
            state['cooldown_until'] = cooldown_end
            state['recent_sl_times'] = []
            self.add_log(f"🛡️ [CIRCUIT BREAKER ACTIVE] {opt_type} hit 3 SLs within 90m. Pausing entries until {cooldown_end.strftime('%H:%M:%S')} IST.")
            send_telegram_alert(f"🛡️ <b>3-SL COOLDOWN TRIGGERED</b>\n{opt_type} hit 3 Stop Losses within 90 mins.\nPausing {opt_type} entries until {cooldown_end.strftime('%H:%M:%S')} IST.")
        else:
            state['recent_sl_times'] = clean_sl_list

    def _new_leg_state(self):
        return {
            'day_high': 0.0, 'open_premium': 0.0, 'runaway_blocked': False,
            'consec_sl': 0, 'trend_frozen': False, 'target_win_locked': False,
            'entry_count': 0, 'position': None, 'entry_price': 0.0,
            'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
            'unrealized': 0.0, 'strike': None, 'price': 0.0,
            'best_bid': 0.0, 'best_ask': 0.0, 'entry_time': None,
            'above_entry_threshold': None, 'sl_order_id': None,
            'entry_order_id': None, 'entry_order_price': 0.0, 'last_order_poll_mono': 0.0,
            'entry_brokerage_pending': True, 'recent_sl_times': [],
            'cooldown_until': None, 'last_sl_exit_time': None,
            'runaway_flip_times': [], 'runaway_hold_until': None,
        }

    def _record_trade_slice(self, opt_type, strike, lots, entry_price, exit_price, sl_val, day_high, reason, current_time, state):
        """Record closed trade slice with exact Zerodha F&O charges and update gross/charge ledgers."""
        pnl = (round(float(entry_price), 2) - round(float(exit_price), 2)) * lots * self.lot_size
        include_entry = state.get('entry_brokerage_pending', True)
        state['entry_brokerage_pending'] = False
        if getattr(self, 'realistic_paper_charges', True) and self.mode in ("LIVE", "LIVE_REAL"):
            charges = calculate_zerodha_option_charges(entry_price, exit_price, lots * self.lot_size, include_entry_brokerage=include_entry)
        else:
            charges = 0.0
        net_pnl = round(pnl - charges, 2)
        with self.lock:
            self.realized_pnl += pnl
            self.realized_charges = getattr(self, 'realized_charges', 0.0) + charges
        self._invalidate_margin_caches()

        save_live_trade({
            "date": current_time.strftime('%Y-%m-%d'),
            "type": opt_type,
            "strike": strike,
            "lots": lots,
            "entry_time": state.get('entry_time') or "09:30:00",
            "entry_price": round(float(entry_price), 2),
            "exit_time": current_time.strftime('%H:%M:%S'),
            "exit_price": round(float(exit_price), 2),
            "sl": round(float(sl_val), 2),
            "target": round(float(state.get('target', 0.0) or 0.0), 2),
            "day_high": round(float(day_high), 2),
            "pnl": round(pnl, 2),
            "charges": round(charges, 2),
            "net_pnl": net_pnl,
            "reason": reason,
        })
        return pnl, charges, net_pnl

    def _invalidate_margin_caches(self):
        self._cached_calculated_margins = None
        self._cached_calculated_margins_time = 0.0
        self._cached_calculated_margins_key = None
        self._last_basket_initial_margin = 0.0
        self._last_basket_initial_key = None
        self._cached_broker_margins = None
        self._cached_broker_margins_time = 0.0
        self._cached_flat_strategy_margin = None
        self._cached_flat_strategy_margin_time = 0.0
        self._cached_flat_strategy_margin_key = None

    def _check_entry_margin_ok(self, opt_type, extra_lots, current_time):
        """Enforce 1.15x post-hedge & upfront initial margin parity across LIVE & LIVE_REAL with 15m alert dedup."""
        if self.mode not in ("LIVE", "LIVE_REAL"):
            return True
        combined_req, _ = self.calculate_margins(current_time, extra_leg=opt_type, extra_lots=extra_lots)
        if combined_req <= 0:
            return True

        init_req = float(getattr(self, '_last_basket_initial_margin', 0.0) or 0.0)
        required_total = max(combined_req * 1.15, init_req)
        if self.mode == "LIVE_REAL" and self.kite:
            margins_info = self.get_live_broker_margins()
            free_cash = float(margins_info.get("available", 0.0) or 0.0) if margins_info else float(self.capital)
            used_margin = float(margins_info.get("utilised", 0.0) or 0.0) if margins_info else 0.0
            avail_equity = free_cash + used_margin
            cur_req, _ = self.calculate_margins(current_time)
            inc_req = max(0.0, combined_req - cur_req) if cur_req > 0 else combined_req
            equity_short = avail_equity < required_total
            cash_short = (used_margin > 0 and free_cash < inc_req)
            shortfall = equity_short or cash_short
            avail_display = free_cash if cash_short and not equity_short else avail_equity
            req_display = inc_req if cash_short and not equity_short else required_total
        else:
            net_realized = getattr(self, 'realized_pnl', 0.0) - getattr(self, 'realized_charges', 0.0)
            avail_display = max(0.0, self.capital + net_realized)
            req_display = required_total
            shortfall = avail_display < req_display

        if shortfall:
            now_mono = time.monotonic()
            last_fail = getattr(self, '_margin_fail_log_mono', {}).get(opt_type)
            if last_fail is None or (now_mono - last_fail) >= 900.0:
                if not hasattr(self, '_margin_fail_log_mono'):
                    self._margin_fail_log_mono = {}
                self._margin_fail_log_mono[opt_type] = now_mono
                self.add_log(f"🔴 Pre-trade Margin Check FAILED ({self.mode}): Available ₹{avail_display:.2f} < Required ₹{req_display:.2f} (15% buffer). Entry Suppressed.")
                record_runtime_anomaly("MARGIN_ENTRY_SUPPRESSED", {"leg": opt_type, "mode": self.mode, "avail": round(avail_display, 2), "req": round(req_display, 2)})
                send_telegram_alert(f"🔴 <b>MARGIN CHECK FAILED ({self.mode})</b>\nAvail: ₹{avail_display:.2f} | Req: ₹{req_display:.2f}\nEntry Skipped (muted 15m).")
            return False
        if hasattr(self, '_margin_fail_log_mono'):
            self._margin_fail_log_mono.pop(opt_type, None)
        return True

    def _finalize_sl_exit(self, opt_type, strike, state, exit_fill_price, current_time):
        """Record SL exit trade, update realized PnL, clear position, and persist immediately."""
        pos = state.get('position')
        if not pos:
            return 0.0
        lots = 2 if pos == 'SHORT_2_LOTS' else 1
        reason = "Trailing Stop Loss" if pos == 'SHORT_1_LOT' else ("Stop Loss (Shifted)" if state['current_sl'] < state['day_high'] else "Stop Loss (Initial)")

        pnl, _, _ = self._record_trade_slice(
            opt_type, strike, lots, state['entry_price'], exit_fill_price,
            state['current_sl'], state['day_high'], reason, current_time, state
        )

        state['position'] = None
        state['unrealized'] = 0.0
        state['above_entry_threshold'] = None
        state['sl_order_id'] = None
        state.pop('remaining_qty_override', None)
        state['last_sl_exit_time'] = current_time

        if self.mode in ("LIVE", "LIVE_REAL") and state.get('current_sl', 0.0) > 0:
            self._record_slippage_sample("sl_slip_pts", float(exit_fill_price) - float(state['current_sl']))

        self.add_log(f"[{reason.upper()}] {opt_type} SL hit at {exit_fill_price:.2f} (PnL: ₹{pnl:.2f})")
        send_telegram_alert(f"🛑 <b>{reason.upper()} HIT</b>\n{opt_type} {strike} Closed @ ₹{exit_fill_price:.2f}\nPnL: ₹{pnl:.2f}")
        self._record_sl_outcome(state, opt_type, pnl, current_time)
        self.persist_state()
        return pnl

    def _record_slippage_sample(self, bucket, delta_pts):
        tel = getattr(self, '_session_telemetry', None)
        if not isinstance(tel, dict):
            return
        lst = tel.get(bucket)
        if isinstance(lst, list):
            lst.append(round(float(delta_pts), 2))
            if len(lst) > 100:
                del lst[:-100]

    def _activate_filled_entry(self, opt_type, strike, state, entry_fill_price, entry_lots, current_time):
        """Commit an entry fill into state, arm exchange SL-L protection, and persist immediately."""
        entry_px = round_to_tick(entry_fill_price) if self.mode in ("LIVE", "LIVE_REAL") else round(entry_fill_price, 2)
        sl_px = round_to_tick(state['day_high']) if self.mode in ("LIVE", "LIVE_REAL") else state['day_high']
        target_px = round_to_tick(state['day_high'] * (1.0 - self.lot_1_target_pct)) if self.mode in ("LIVE", "LIVE_REAL") else (state['day_high'] * (1.0 - self.lot_1_target_pct))
        if entry_px <= 0 or (sl_px > 0 and entry_px > sl_px):
            self.add_log(f"🚨 [FILL-SANITY BLOCKED] {opt_type} {strike}: invalid fill ₹{entry_px:.2f} vs Day High ₹{sl_px:.2f}.")
            record_runtime_anomaly("FILL_SANITY_BLOCKED", {"leg": opt_type, "strike": strike, "fill": entry_px, "sl": sl_px})
            state['entry_order_id'] = None
            state['entry_order_price'] = 0.0
            self.persist_state()
            return

        expected_entry = round_to_tick(state['day_high'] * (1.0 - self.entry_discount)) if state.get('day_high', 0.0) > 0 else entry_px
        if self.mode in ("LIVE", "LIVE_REAL") and expected_entry > 0:
            self._record_slippage_sample("entry_slip_pts", entry_px - expected_entry)

        state['position'] = 'SHORT_1_LOT' if entry_lots == 1 else 'SHORT_2_LOTS'
        state['entry_price'] = entry_px
        state['entry_count'] += 1
        state['current_sl'] = sl_px
        state['target'] = target_px
        state['min_price'] = state['entry_price']
        state['entry_time'] = current_time.strftime('%H:%M:%S')
        state['above_entry_threshold'] = None
        state['sl_order_id'] = None
        state.pop('remaining_qty_override', None)
        state['entry_order_id'] = None
        state['entry_order_price'] = 0.0
        state['entry_brokerage_pending'] = True
        self._invalidate_margin_caches()

        if self.mode == "LIVE_REAL" and self.kite:
            self._arm_exchange_sl(opt_type, strike, entry_lots * self.lot_size, state['current_sl'], current_time, state)
        elif self.mode == "LIVE":
            state['sl_order_id'] = f"SIM-SL-{opt_type}-{state['entry_count']}"

        self.add_log(f"[ENTRY #{state['entry_count']}] Shorted {entry_lots} Lots of {opt_type} {strike} at {state['entry_price']:.2f} (SL: {state['current_sl']:.2f} | Target: {state['target']:.2f})")
        send_telegram_alert(f"🚀 <b>ENTRY #{state['entry_count']} TRIGGERED</b>\n{opt_type} {strike} Short {entry_lots} Lots @ ₹{state['entry_price']:.2f}\nSL: ₹{state['current_sl']:.2f} | Target: ₹{state['target']:.2f}")
        self.persist_state()

    def _parse_entry_cutoff_time(self):
        """Parse HH:MM entry cutoff time string; returns None when explicitly blank/disabled."""
        raw = getattr(self, 'entry_cutoff_time', '14:15')
        if raw is None or str(raw).strip() == "":
            return None
        try:
            parts = [int(p) for p in str(raw).strip().split(':')]
            return datetime.time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
        except Exception:
            return datetime.time(14, 15)

    def _handle_filled_entry_qty(self, opt_type, strike, state, filled_qty, fill_px, current_time):
        """Activate 1-lot or 2-lot fill, or flatten any odd partial fill immediately."""
        state['entry_order_id'] = None
        state['entry_order_price'] = 0.0
        state['last_order_poll_mono'] = 0.0
        if filled_qty >= 2 * self.lot_size:
            self._activate_filled_entry(opt_type, strike, state, fill_px, 2, current_time)
            return True
        if filled_qty == self.lot_size:
            self._activate_filled_entry(opt_type, strike, state, fill_px, 1, current_time)
            return True
        if filled_qty > 0:
            self.add_log(f"🚨 [ODD PARTIAL FILL] {opt_type} {strike} filled {filled_qty} qty; flattening to avoid lot mismatch.")
            record_runtime_anomaly("ODD_PARTIAL_FILL", {"leg": opt_type, "strike": strike, "filled_qty": filled_qty})
            symbol = self.get_option_symbol(strike, opt_type, current_time)
            self.place_zerodha_order(symbol, "BUY", filled_qty, order_type="MARKET")
            self.persist_state()
        return False

    def _finalize_real_resting_snap(self, opt_type, strike, state, snap, fallback_limit, current_time):
        """Process a terminal/partial order snapshot for a real resting entry order."""
        if not snap:
            return False
        status = snap.get("status")
        filled_qty = int(snap.get("filled_quantity", 0) or 0)
        avg_px = float(snap.get("average_price", 0.0) or 0.0)
        if filled_qty > 0 and status in ("COMPLETE", "CANCELLED", "REJECTED"):
            fill_px = avg_px if avg_px > 0 else float(fallback_limit or 0.0)
            self._handle_filled_entry_qty(opt_type, strike, state, filled_qty, fill_px, current_time)
            return True
        if status in ("CANCELLED", "REJECTED"):
            state['entry_order_id'] = None
            state['entry_order_price'] = 0.0
            state['last_order_poll_mono'] = 0.0
            self.persist_state()
            return True
        return False

    def _cancel_resting_entry(self, opt_type, strike, state, current_time):
        """Cancel an open resting LIMIT SELL order, or activate if already filled on Zerodha."""
        ord_id = state.get('entry_order_id')
        if not ord_id:
            state['entry_order_id'] = None
            state['entry_order_price'] = 0.0
            state['last_order_poll_mono'] = 0.0
            return False
        if str(ord_id).startswith("SIM-") or self.mode != "LIVE_REAL" or not self.kite:
            state['entry_order_id'] = None
            state['entry_order_price'] = 0.0
            state['last_order_poll_mono'] = 0.0
            return False

        self.cancel_zerodha_order(ord_id)
        snap = self._get_order_snapshot(ord_id)
        fallback = round(state['day_high'] * (1.0 - self.entry_discount), 2)
        if snap and snap["filled_quantity"] > 0:
            fill_px = snap["average_price"] if snap["average_price"] > 0 else fallback
            return self._handle_filled_entry_qty(opt_type, strike, state, snap["filled_quantity"], fill_px, current_time)
        state['entry_order_id'] = None
        state['entry_order_price'] = 0.0
        state['last_order_poll_mono'] = 0.0
        self.persist_state()
        return False

    def _reconcile_or_heal_sl_order(self, opt_type, strike, st, current_time, source_tag):
        """Verify open position SL-L status; finalize filled SL or self-heal missing/inactive SL-L."""
        pos = st.get('position')
        if not pos or not strike:
            return
        expected_qty = int(st.get('remaining_qty_override') or (self.lot_size * (2 if pos == 'SHORT_2_LOTS' else 1)))
        sl_id = st.get('sl_order_id')
        if not sl_id:
            if self._arm_exchange_sl(opt_type, strike, expected_qty, st.get('current_sl', 0.0), current_time, st):
                if isinstance(getattr(self, '_session_telemetry', None), dict):
                    self._session_telemetry['sl_heals'] = self._session_telemetry.get('sl_heals', 0) + 1
                record_runtime_anomaly("SL_SELF_HEALED", {"source": source_tag, "leg": opt_type, "strike": strike, "qty": expected_qty})
                self.persist_state()
            return

        snap = self._get_order_snapshot(sl_id)
        if snap and snap["status"] == "COMPLETE" and snap["filled_quantity"] >= expected_qty:
            fill_px = snap["average_price"] if snap["average_price"] > 0 else st.get('current_sl', 0.0)
            self.add_log(f"🛡️ [{source_tag}] Detected filled exchange SL {sl_id} for {opt_type} {strike} @ ₹{fill_px:.2f}.")
            self._finalize_sl_exit(opt_type, strike, st, fill_px, current_time)
        elif snap and snap["status"] in ("CANCELLED", "REJECTED"):
            f_qty = int(snap.get("filled_quantity", 0) or 0)
            if f_qty >= expected_qty:
                fill_px = snap["average_price"] if snap["average_price"] > 0 else st.get('current_sl', 0.0)
                self._finalize_sl_exit(opt_type, strike, st, fill_px, current_time)
                return
            st['sl_order_id'] = None
            heal_qty = max(0, expected_qty - f_qty)
            if f_qty > 0:
                st['remaining_qty_override'] = heal_qty
            record_runtime_anomaly("SL_UNEXPECTEDLY_INACTIVE", {"source": source_tag, "leg": opt_type, "strike": strike, "status": snap["status"], "filled": f_qty})
            if heal_qty > 0 and self._arm_exchange_sl(opt_type, strike, heal_qty, st.get('current_sl', 0.0), current_time, st):
                record_runtime_anomaly("SL_SELF_HEALED", {"source": source_tag, "leg": opt_type, "strike": strike, "qty": heal_qty})
            self.persist_state()

    def _sync_active_sl_orders(self, current_time):
        """Every 20s in LIVE_REAL, verify active exchange SL-L orders and self-heal any missing/inactive SL-L."""
        if self.mode != "LIVE_REAL" or not self.kite:
            return
        now_mono = time.time()
        if now_mono - getattr(self, 'last_sl_sync_time', 0.0) < 20.0:
            return
        self.last_sl_sync_time = now_mono

        for opt_type in ['PE', 'CE']:
            with self._get_leg_lock(opt_type):
                st = self.strategy_state.get(opt_type, {})
                self._reconcile_or_heal_sl_order(opt_type, st.get('strike'), st, current_time, "BG SL SYNC")

    def _reconcile_broker_state_on_sync(self, current_time):
        """Reconcile restored state against live Zerodha orders after a mid-day process restart."""
        if self.mode != "LIVE_REAL" or not self.kite:
            return
        for opt_type in ['PE', 'CE']:
            st = self.strategy_state.get(opt_type, {})
            strike = st.get('strike')
            if not strike:
                continue
            if st.get('position'):
                self._reconcile_or_heal_sl_order(opt_type, strike, st, current_time, "RESTART RECONCILE")
            elif st.get('entry_order_id'):
                snap = self._get_order_snapshot(st['entry_order_id'])
                if snap:
                    self._finalize_real_resting_snap(opt_type, strike, st, snap, st.get('entry_order_price', 0.0), current_time)

    def reconcile_live_broker_drift(self, current_time):
        """Periodic 60s LIVE_REAL invariant check: heal any divergence between local leg state and Zerodha positions."""
        if self.mode != "LIVE_REAL" or not self.kite or getattr(self, '_sync_in_progress', False):
            return
        try:
            pos_data = self.kite.positions() or {}
            orders = []
            try:
                orders = self.kite.orders() or []
            except Exception:
                pass
        except Exception as e:
            print(f"Broker drift check notice: {e}")
            return

        net_map = {
            str(p.get("tradingsymbol", "")): p
            for p in pos_data.get("net", [])
            if str(p.get("exchange", "")).upper() == "NFO" and p.get("tradingsymbol")
        }
        open_orders = [o for o in orders if o.get("status") in ("OPEN", "TRIGGER PENDING")]

        for opt_type in ('PE', 'CE'):
            with self._get_leg_lock(opt_type):
                st = self.strategy_state.get(opt_type, {})
                strike = st.get('strike')
                if not strike:
                    continue
                symbol = self.get_option_symbol(strike, opt_type, current_time)
                tsym = symbol.split(":")[1] if ":" in symbol else symbol
                broker_p = net_map.get(tsym)
                net_qty = int(broker_p.get("quantity", 0) or 0) if broker_p else 0

                if st.get('position') is not None and net_qty == 0:
                    self.add_log(f"⚡ [DRIFT_HEAL] {opt_type} {strike} is flat on Zerodha while local was {st['position']}. Clearing stale position.")
                    st['position'] = None
                    st['sl_order_id'] = None
                    st['unrealized'] = 0.0
                    st.pop('remaining_qty_override', None)
                    record_runtime_anomaly("STATE_BROKER_DIVERGENCE_HEALED", {"leg": opt_type, "strike": strike, "action": "CLEARED_STALE_LOCAL"})
                    self.persist_state()
                elif net_qty > 0:
                    now_m = time.monotonic()
                    last_long_m = getattr(self, '_unexpected_long_alert_mono', {}).get(opt_type)
                    if last_long_m is None or (now_m - last_long_m) >= 3600.0:
                        if not hasattr(self, '_unexpected_long_alert_mono'):
                            self._unexpected_long_alert_mono = {}
                        self._unexpected_long_alert_mono[opt_type] = now_m
                        self.add_log(f"🚨 [UNEXPECTED_BROKER_LONG] {opt_type} {strike} has net +{net_qty} LONG on Zerodha!")
                        record_runtime_anomaly("UNEXPECTED_BROKER_LONG", {"leg": opt_type, "strike": strike, "net_qty": net_qty})
                        send_telegram_alert(f"🚨 <b>UNEXPECTED NET LONG POSITION</b>\n{tsym} has net +{net_qty} qty on Zerodha! Immediate review required.")
                    if st.get('position') is not None:
                        if st.get('sl_order_id'):
                            self.cancel_zerodha_order(st['sl_order_id'])
                        st['position'] = None
                        st['sl_order_id'] = None
                        st['unrealized'] = 0.0
                        st.pop('remaining_qty_override', None)
                        self.persist_state()
                elif st.get('position') is not None and net_qty < 0 and not st.get('entry_order_id'):
                    entry_in_flight = any(
                        o.get("tradingsymbol") == tsym and o.get("transaction_type") == "SELL"
                        for o in open_orders
                    )
                    if not entry_in_flight:
                        abs_q = abs(net_qty)
                        expected_abs = int(st.get('remaining_qty_override') or (self.lot_size * (2 if st['position'] == 'SHORT_2_LOTS' else 1)))
                        if abs_q != expected_abs:
                            new_pos = 'SHORT_1_LOT' if abs_q <= self.lot_size else 'SHORT_2_LOTS'
                            st['position'] = new_pos
                            if abs_q not in (self.lot_size, 2 * self.lot_size):
                                st['remaining_qty_override'] = abs_q
                            else:
                                st.pop('remaining_qty_override', None)
                            avg_p = float(broker_p.get("average_price") or broker_p.get("sell_price") or st.get('entry_price') or 0.0)
                            if avg_p > 0:
                                st['entry_price'] = round_to_tick(avg_p)
                            self.add_log(f"🚨 [QTY_DRIFT_HEALED] {opt_type} {strike} local {expected_abs} qty -> Zerodha {abs_q} qty ({new_pos}). Resyncing SL-L.")
                            record_runtime_anomaly("QTY_BROKER_DIVERGENCE_HEALED", {"leg": opt_type, "strike": strike, "expected": expected_abs, "broker_qty": abs_q})
                            send_telegram_alert(f"🚨 <b>LOT QTY DRIFT HEALED</b>\n{tsym}: Local {expected_abs} qty corrected to broker {abs_q} qty ({new_pos}).")
                            sl_match = next((o for o in open_orders if o.get("tradingsymbol") == tsym and o.get("transaction_type") == "BUY" and o.get("order_type") == "SL"), None)
                            if sl_match and int(sl_match.get("quantity", 0) or 0) == abs_q:
                                st['sl_order_id'] = sl_match.get("order_id")
                            elif st.get('current_sl', 0.0) > 0:
                                self._sync_exchange_sl_order(opt_type, strike, abs_q, st['current_sl'], current_time, st) or self._arm_exchange_sl(opt_type, strike, abs_q, st['current_sl'], current_time, st)
                            self.persist_state()
                elif st.get('position') is None and net_qty < 0 and not st.get('entry_order_id'):
                    abs_q = abs(net_qty)
                    avg_p = float(broker_p.get("average_price") or broker_p.get("sell_price") or st.get('price') or 0.0)
                    st['position'] = 'SHORT_1_LOT' if abs_q <= self.lot_size else 'SHORT_2_LOTS'
                    if abs_q not in (self.lot_size, 2 * self.lot_size):
                        st['remaining_qty_override'] = abs_q
                    st['entry_price'] = round_to_tick(avg_p) if avg_p > 0 else st.get('entry_price', 0.0)
                    st['current_sl'] = round_to_tick(st['day_high']) if st.get('day_high', 0.0) > 0 else st.get('current_sl', 0.0)
                    st['target'] = round_to_tick(st['day_high'] * (1.0 - self.lot_1_target_pct)) if st.get('day_high', 0.0) > 0 else 0.0
                    sl_match = next((o for o in open_orders if o.get("tradingsymbol") == tsym and o.get("transaction_type") == "BUY" and o.get("order_type") == "SL"), None)
                    if sl_match:
                        st['sl_order_id'] = sl_match.get("order_id")
                    elif st.get('current_sl', 0.0) > 0:
                        self._arm_exchange_sl(opt_type, strike, abs_q, st['current_sl'], current_time, st)
                    self.add_log(f"🚨 [ORPHAN_BROKER_SHORT_ADOPTED] Adopted {abs_q} short {tsym} @ ₹{st['entry_price']:.2f} & armed SL protection.")
                    record_runtime_anomaly("ORPHAN_BROKER_SHORT_ADOPTED_AND_PROTECTED", {"leg": opt_type, "strike": strike, "qty": abs_q})
                    send_telegram_alert(f"🚨 <b>ORPHAN SHORT ADOPTED &amp; PROTECTED</b>\n{tsym} ({abs_q} qty) @ ₹{st['entry_price']:.2f}")
                    self.persist_state()

    def panic_square_off(self, reason="User Emergency Panic Button"):
        """One-click emergency square-off: cancels open orders, market buys back short legs, and halts."""
        self.add_log(f"⚡ Executing Emergency Panic Square-Off: {reason}...")
        current_time = self.get_current_time()
        for opt_type in ['PE', 'CE']:
            with self._get_leg_lock(opt_type):
                state = self.strategy_state.get(opt_type, {})
                if state.get('entry_order_id') and state.get('strike'):
                    self._cancel_resting_entry(opt_type, state['strike'], state, current_time)
                pos = state.get('position')
                if pos and pos != 'None':
                    strike = state.get('strike')
                    lots_cnt = 2 if pos == 'SHORT_2_LOTS' else 1
                    qty = int(state.get('remaining_qty_override') or (self.lot_size * lots_cnt))
                    raw_ask = state.get('best_ask', 0.0) if self.mode == "LIVE" else 0.0
                    cmp_price = round_to_tick(raw_ask if raw_ask > 0 else state.get('price', 0.0)) if self.mode in ("LIVE", "LIVE_REAL") else state.get('price', 0.0)

                    if self.mode == "LIVE_REAL" and self.kite and strike:
                        symbol = self.get_option_symbol(strike, opt_type, current_time)
                        cmp_price = self._close_position_real(symbol, qty, state, cmp_price, cancel_first=True)
                    elif state.get('sl_order_id'):
                        if self.mode == "LIVE_REAL":
                            self.cancel_zerodha_order(state['sl_order_id'])
                        state['sl_order_id'] = None

                    pnl, _, _ = self._record_trade_slice(
                        opt_type, strike, lots_cnt, state.get('entry_price', 0.0), cmp_price,
                        state.get('current_sl', 0.0), state.get('day_high', 0.0),
                        f"Panic Exit ({reason})", current_time, state
                    )

                    state['position'] = None
                    state['unrealized'] = 0.0
                    state['above_entry_threshold'] = None
                    state.pop('remaining_qty_override', None)
                    self.add_log(f"✅ Emergency Closed {opt_type} {strike} position @ ₹{cmp_price:.2f}. PnL: ₹{pnl:.2f}")
                    send_telegram_alert(f"✅ <b>EMERGENCY CLOSED</b>\n{opt_type} {strike} @ ₹{cmp_price:.2f}\nPnL: ₹{pnl:.2f}\nReason: {reason}")

        self.stop()
        self.persist_state()

    def persist_state(self):
        """Atomically persist full live strategy state outside global lock."""
        try:
            current_time = self.get_current_time()
            target_date_str = current_time.strftime('%Y-%m-%d') if hasattr(current_time, 'strftime') else str(current_time)[:10]
            with self.lock:
                data = {
                    "date": target_date_str,
                    "updated_at": current_time.strftime('%Y-%m-%d %H:%M:%S') if hasattr(current_time, 'strftime') else str(current_time),
                    "mode": self.mode,
                    "status": self.status,
                    "spot_price": self.spot_price,
                    "realized_pnl": self.realized_pnl,
                    "realized_charges": getattr(self, 'realized_charges', 0.0),
                    "circuit_breaker_tripped": bool(getattr(self, 'circuit_breaker_tripped', False)),
                    "strategy_state": copy.deepcopy(self.strategy_state),
                    "logs": list(self.logs[-50:]),
                }
            save_live_state(data)
        except Exception as e:
            print(f"Error in persist_state: {e}")

    def autonomous_heal_strike(self, opt_type, strike, current_time):
        """Recover Day High X / LTP / WebSocket token when post-09:30 invariant fails."""
        self.add_log(f"⚡ [Self-Healing] Initiating autonomous recovery for {opt_type} {strike}...")
        if isinstance(getattr(self, '_session_telemetry', None), dict):
            self._session_telemetry['watchdog_heals'] = self._session_telemetry.get('watchdog_heals', 0) + 1
        state = self.strategy_state.get(opt_type, {})
        attempts = self.consecutive_heal_attempts.get(opt_type, 0) + 1
        self.consecutive_heal_attempts[opt_type] = attempts

        if not self.kite:
            try:
                self.kite = self.get_kite_client()
            except Exception:
                pass

        self._ensure_nfo_instruments()
        resolved_symbol = self.get_option_symbol(strike, opt_type, current_time)

        z_high = 0.0
        z_price = 0.0
        if self.kite and resolved_symbol:
            try:
                quotes = self.kite.quote([resolved_symbol])
                q_data = quotes.get(resolved_symbol, {})
                z_price = float(q_data.get("last_price", 0.0))
                z_high = float(q_data.get("ohlc", {}).get("high", z_price))
            except Exception as q_err:
                self.add_log(f"⚠️ [Self-Healing] Quote fetch error for {resolved_symbol}: {q_err}")

        if z_high <= 0.0:
            if z_price > 0.0:
                z_high = z_price
            else:
                spot = self.get_live_spot_price() or self.spot_price or 24000.0
                expiry_date = self.get_nearest_nifty_expiry(current_time)
                t_years = get_time_to_expiry_years(current_time, expiry_date)
                val = black_scholes(spot, strike, t_years, self.r, self.iv, opt_type)
                z_high = round(val * 1.15, 2)
                z_price = round(val, 2)
                self.add_log(f"⚡ [Self-Healing] Used theoretical model fallback for {opt_type} {strike}: X = ₹{z_high:.2f}")

        state['day_high'] = z_high
        state['price'] = z_price
        state['target'] = round_to_tick(state['day_high'] * (1.0 - self.lot_1_target_pct)) if self.mode in ("LIVE", "LIVE_REAL") else state['day_high'] * (1.0 - self.lot_1_target_pct)
        state['current_sl'] = round_to_tick(state['day_high']) if self.mode in ("LIVE", "LIVE_REAL") else state['day_high']
        target_entry = state['day_high'] * (1.0 - self.entry_discount)
        if state['price'] > 0:
            grace_lower_bound = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
            if state.get('entry_count', 0) == 0 and grace_lower_bound <= state['price'] <= target_entry:
                state['above_entry_threshold'] = True
            else:
                state['above_entry_threshold'] = (state['price'] > target_entry)

        self._resolve_and_subscribe_tokens(current_time)
        self.add_log(f"✅ [Self-Healing Complete] Recovered {opt_type} {strike}: Symbol {resolved_symbol} | High (X): ₹{state['day_high']:.2f} | Price: ₹{state['price']:.2f}")
        send_telegram_alert(
            f"⚡ <b>SELF-HEALING RECOVERY COMPLETE</b>\n"
            f"Leg: {opt_type} {strike}\n"
            f"Symbol: <code>{resolved_symbol}</code>\n"
            f"Day High (X): ₹{state['day_high']:.2f}\n"
            f"Current LTP: ₹{state['price']:.2f}\n"
            f"Status: Armed & Active"
        )

    def preflight_health_check(self, current_time):
        """Automated 09:15-09:28 IST pre-flight diagnostic & NFO instrument warmup."""
        today_str = current_time.strftime('%Y-%m-%d')
        if self.preflight_completed_date == today_str:
            return True

        self.add_log("🔍 [Pre-Flight] Executing automated pre-flight health diagnostic...")
        if self.mode == "MOCK":
            self.preflight_completed_date = today_str
            return True

        if not self.kite:
            try:
                self.kite = self.get_kite_client()
            except Exception as ex:
                self.add_log(f"⚠️ [Pre-Flight Warning] Zerodha client not connected: {ex}")
                return False
        if not self.kite:
            self.add_log("⚠️ [Pre-Flight Pending] Zerodha client unavailable (awaiting valid token).")
            return False

        try:
            self.kite.profile()
            self._ensure_nfo_instruments()
            exp = self.get_nearest_nifty_expiry(current_time)
            if not exp:
                self.add_log("🔴 [Pre-Flight Fail] Could not resolve nearest Nifty expiry!")
                return False

            test_ce = self.get_option_symbol(25000, 'CE', current_time)
            test_pe = self.get_option_symbol(25000, 'PE', current_time)
            quotes = self.kite.quote(["NSE:NIFTY 50", test_ce, test_pe])
            ce_tok = quotes.get(test_ce, {}).get("instrument_token")
            pe_tok = quotes.get(test_pe, {}).get("instrument_token")
            spot_est = float((quotes.get("NSE:NIFTY 50") or {}).get("last_price", 0.0) or self.spot_price or 0.0)

            if ce_tok and pe_tok:
                self.preflight_completed_date = today_str
                self.add_log(f"✅ [Pre-Flight Passed] Expiry {exp} validated. CE: {test_ce} ({ce_tok}) | PE: {test_pe} ({pe_tok}). System ready for 09:30.")
                if spot_est > 0 and self.mode in ("LIVE", "LIVE_REAL"):
                    try:
                        st_type = getattr(self, 'strategy_type', 'BOTH')
                        pe_k = round_to_nearest_strike(spot_est + getattr(self, 'strike_offset_pe', 100))
                        ce_k = round_to_nearest_strike(spot_est + getattr(self, 'strike_offset_ce', -100))
                        pf_orders = []
                        if st_type in ('PE_SELL', 'BOTH'):
                            sym_p = self.get_option_symbol(pe_k, 'PE', current_time)
                            if sym_p:
                                pf_orders.append({"exchange": "NFO", "tradingsymbol": sym_p.split(":")[-1], "transaction_type": "SELL", "variety": "regular", "product": "NRML", "order_type": "MARKET", "quantity": 2 * self.lot_size})
                        if st_type in ('CE_SELL', 'BOTH'):
                            sym_c = self.get_option_symbol(ce_k, 'CE', current_time)
                            if sym_c:
                                pf_orders.append({"exchange": "NFO", "tradingsymbol": sym_c.split(":")[-1], "transaction_type": "SELL", "variety": "regular", "product": "NRML", "order_type": "MARKET", "quantity": 2 * self.lot_size})
                        if pf_orders:
                            bm = self.kite.basket_order_margins(pf_orders)
                            if isinstance(bm, dict):
                                fin_m = float((bm.get("final") or {}).get("total", 0.0) or 0.0)
                                ini_m = float((bm.get("initial") or {}).get("total", 0.0) or 0.0)
                                req_safe = round(max(fin_m * 1.15, ini_m), 2) if (fin_m > 0 or ini_m > 0) else 0.0
                                if self.mode == "LIVE_REAL":
                                    live_m = self.get_live_broker_margins() or {}
                                    avail_cap = float(live_m.get("total", 0.0) or self.capital)
                                else:
                                    avail_cap = float(self.capital)
                                if req_safe > 0 and avail_cap < req_safe:
                                    self.add_log(f"⚠️ [PRE-FLIGHT MARGIN HEADROOM] {st_type} 2-lot margin requires ₹{req_safe:,.2f} (Final ₹{fin_m:,.2f}, Initial ₹{ini_m:,.2f}) > Capital ₹{avail_cap:,.2f}. Entries may be suppressed on Expiry/ELM spikes.")
                                    record_runtime_anomaly("PREFLIGHT_MARGIN_SHORTFALL", {"strategy_type": st_type, "avail": round(avail_cap, 2), "req_safe": req_safe, "final": round(fin_m, 2), "initial": round(ini_m, 2)})
                                    send_telegram_alert(f"⚠️ <b>PRE-FLIGHT MARGIN WARNING</b>\n{st_type} 2-Lot Safe Req: <b>₹{req_safe:,.2f}</b>\nAvailable Capital: <b>₹{avail_cap:,.2f}</b>\nCheck ELM / top up margin before 09:30.")
                    except Exception as m_ex:
                        print(f"Notice in pre-flight margin headroom check: {m_ex}")
                return True
            self.add_log(f"⚠️ [Pre-Flight Alert] Token lookup failed on test strikes: CE={ce_tok}, PE={pe_tok}. Triggering proactive self-healing probe...")
            self.probe_symbol_permutations(25000, 'CE', exp)
            self.probe_symbol_permutations(25000, 'PE', exp)
            return False
        except Exception as e:
            self.add_log(f"⚠️ [Pre-Flight Error] Diagnostic check encountered exception: {e}")
            return False

    def get_health_status(self):
        """Return real-time autonomous system health status, verified symbols, and feed diagnostics."""
        kb = load_symbol_knowledge()
        current_time = self.get_current_time()
        expiry_date = self.get_nearest_nifty_expiry(current_time)

        pe_state = self.strategy_state.get('PE', {})
        ce_state = self.strategy_state.get('CE', {})

        is_healthy = True
        warnings = []
        if self.mode in ["LIVE", "LIVE_REAL"]:
            if not self.kite:
                is_healthy = False
                warnings.append("Zerodha client not connected")
            if hasattr(current_time, 'time') and current_time.time() >= datetime.time(9, 30, 20):
                if pe_state.get('strike') and pe_state.get('day_high', 0.0) <= 0.0:
                    is_healthy = False
                    warnings.append(f"PE {pe_state.get('strike')} Day High is 0.00")
                if ce_state.get('strike') and ce_state.get('day_high', 0.0) <= 0.0:
                    is_healthy = False
                    warnings.append(f"CE {ce_state.get('strike')} Day High is 0.00")
                req_toks = 2 if self.strategy_type == 'BOTH' else 1
                if (pe_state.get('strike') or ce_state.get('strike')) and len(self.websocket_tokens) < req_toks:
                    is_healthy = False
                    warnings.append(f"Incomplete option tokens in WebSocket ({len(self.websocket_tokens)}/{req_toks})")

        return {
            "status": "HEALTHY" if is_healthy else "DEGRADED",
            "mode": self.mode,
            "engine_status": self.status,
            "feed_source": getattr(self, 'feed_source', 'MOCK'),
            "spot_price": self.spot_price,
            "nearest_expiry": str(expiry_date) if expiry_date else None,
            "websocket_active": getattr(self, 'websocket_active', False),
            "websocket_tokens_count": len(self.websocket_tokens),
            "active_sockets_tracked": len(getattr(self, '_spawned_sockets', [])),
            "realized_charges": round(getattr(self, 'realized_charges', 0.0), 2),
            "realized_net_pnl": round(self.realized_pnl - getattr(self, 'realized_charges', 0.0), 2),
            "knowledge_base_entries": len(kb.get("expiries", {})),
            "anomalies_recorded": len(kb.get("anomalies", [])),
            "pe_leg": {"strike": pe_state.get('strike'), "day_high": pe_state.get('day_high', 0.0), "price": pe_state.get('price', 0.0), "position": pe_state.get('position')},
            "ce_leg": {"strike": ce_state.get('strike'), "day_high": ce_state.get('day_high', 0.0), "price": ce_state.get('price', 0.0), "position": ce_state.get('position')},
            "warnings": warnings,
            "checked_at": datetime.datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%Y-%m-%d %H:%M:%S'),
        }

    def fetch_nse_option_chain(self):
        import requests
        if not getattr(self, 'nse_session', None):
            self.nse_session = requests.Session()
            self.nse_session.headers.update({
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'en-US,en;q=0.9,en-IN;q=0.8',
                'Accept-Encoding': 'gzip, deflate, br',
                'Referer': 'https://www.nseindia.com/option-chain',
                'X-Requested-With': 'XMLHttpRequest',
                'Connection': 'keep-alive',
            })
            try:
                self.nse_session.get("https://www.nseindia.com", timeout=10)
                self.nse_session.get("https://www.nseindia.com", timeout=2.0)
                self.nse_session.get("https://www.nseindia.com/option-chain", timeout=2.0)
            except Exception as e:
                print(f"Error seeding NSE cookies: {e}")

        url = "https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol=NIFTY"
        try:
            r = self.nse_session.get(url, timeout=2.0)
            if r.status_code == 200:
                data = r.json()
                if 'records' in data and data['records']:
                    return data
            elif r.status_code == 401:
                self.add_log("NSE Session unauthorized (401). Fast re-seeding cookies...")
                self.nse_session.get("https://www.nseindia.com", timeout=2.0)
                self.nse_session.get("https://www.nseindia.com/option-chain", timeout=2.0)
                r = self.nse_session.get(url, timeout=2.0)
                if r.status_code == 200:
                    return r.json()
        except Exception as e:
            print(f"Error fetching NSE option chain: {e}")
        return None

    def parse_nse_option_chain_data(self, data, strike, opt_type, expiry_date_str):
        data_list = data.get('records', {}).get('data', [])
        target_expiry = expiry_date_str.upper()
        for item in data_list:
            if item.get('strikePrice') == strike and str(item.get('expiryDate', '')).upper() == target_expiry:
                opt_data = item.get(opt_type, {})
                if opt_data:
                    return {"last_price": opt_data.get('lastPrice', 0.0), "high": opt_data.get('high', 0.0), "low": opt_data.get('low', 0.0)}
        return None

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

    def _emit_log_line(self, timestamp, message):
        log_str = f"[{timestamp}] {message}"
        self.logs.append(log_str)
        if len(self.logs) > 200:
            self.logs.pop(0)
        self.broadcast({"event": "log", "log": log_str})
        print(f"LIVE LOG: {log_str}")

    def add_log(self, message):
        timestamp = self.get_current_time().strftime("%H:%M:%S")
        if "[AUTO-HEAL LOG GUARD]" not in message:
            tag = message[message.index('['):message.index(']') + 1] if ('[' in message and ']' in message and message.index(']') > message.index('[')) else message[:40]
            now_mono = time.monotonic()
            bucket = self._log_rate_state.get(tag)
            if bucket is None or (now_mono - bucket["window_start"]) >= 10.0:
                if bucket and bucket["suppressed"] > 0:
                    self._emit_log_line(timestamp, f"⚠️ [AUTO-HEAL LOG GUARD] Suppressed {bucket['suppressed']} repetitive '{tag}' logs in previous window.")
                self._log_rate_state[tag] = {"window_start": now_mono, "count": 1, "suppressed": 0}
            else:
                bucket["count"] += 1
                if bucket["count"] > 6:
                    bucket["suppressed"] += 1
                    if bucket["count"] == 7:
                        self._emit_log_line(timestamp, f"⚠️ [AUTO-HEAL LOG GUARD] Throttling high-frequency '{tag}' logs (>6/10s) to protect state & disk.")
                        record_runtime_anomaly("LOG_FLOOD_THROTTLED", {"tag": tag})
                    return
        self._emit_log_line(timestamp, message)

    def get_current_time(self):
        ist = pytz.timezone('Asia/Kolkata')
        if self.mode == "MOCK" and self.simulated_dt:
            return self.simulated_dt
        return datetime.datetime.now(ist)

    def get_live_spot_price(self):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{self.symbol}?interval=1m&range=1d"
        headers = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'}
        try:
            import requests
            r = requests.get(url, headers=headers, timeout=5)
            if r.status_code == 200:
                return float(r.json()['chart']['result'][0]['meta']['regularMarketPrice'])
        except Exception as e:
            print(f"Error fetching live spot price: {e}")
        return None

    def start(self, mode, capital, strategy_type, strike_offset_pe, strike_offset_ce,
              entry_discount, lot_1_target, max_reentries, lot_size, iv, r):
        with self.lock:
            if self.status == "RUNNING" or self.status == "FEED_DISRUPTED":
                self._stop_internal()

            self.mode = mode
            self.capital = float(capital)
            self.realized_pnl = 0.0
            self.realized_charges = 0.0
            self.strategy_type = strategy_type
            self.strike_offset_pe = int(strike_offset_pe)
            self.strike_offset_ce = int(strike_offset_ce)
            self.entry_discount = float(entry_discount) / 100.0
            self.lot_1_target_pct = float(lot_1_target) / 100.0
            self.max_reentries = int(max_reentries)
            self.lot_size = int(lot_size)
            self.iv = float(iv) / 100.0
            self.r = float(r) / 100.0

            config = load_strategy_config()
            self.runaway_block_pct = float(config.get('runaway_block_pct', 50.0)) / 100.0
            self.runaway_unlock_on_reversion = bool(config.get('runaway_unlock_on_reversion', True))
            self.enable_2sl_trend_freeze = bool(config.get('enable_2sl_trend_freeze', True))
            self.lock_leg_after_target_win = bool(config.get('lock_leg_after_target_win', True))
            self.post_sl_cooldown_seconds = int(config.get('post_sl_cooldown_seconds', 20))
            self.realistic_paper_sl_fill = bool(config.get('realistic_paper_sl_fill', True))
            self.realistic_paper_charges = bool(config.get('realistic_paper_charges', True))
            self.daily_loss_limit_pct = float(config.get('daily_loss_limit_pct', 6.0)) / 100.0
            self.resting_limit_entries = bool(config.get('resting_limit_entries', True))
            self.entry_cutoff_time = str(config.get('entry_cutoff_time', '14:15') or '').strip()
            self.min_day_high = float(config.get('min_day_high', 90.0) or 0.0)
            self._session_telemetry = {
                "entry_slip_pts": [], "sl_slip_pts": [], "target_slip_pts": [],
                "ws_disconnects": 0, "watchdog_heals": 0, "sl_heals": 0,
            }
            self.last_peak_reconcile_time = 0.0
            self.last_sl_sync_time = 0.0
            self._strikes_selected_utc = None
            self._sync_in_progress = False
            self.circuit_breaker_tripped = False

            api_key = config.get('kite_api_key', '')
            api_secret = config.get('kite_api_secret', '')
            user_id = config.get('kite_user_id', '')
            password = config.get('kite_password', '')
            self.kite_configured = bool(api_key and api_secret and user_id and password)
            self.kite = None
            self.cached_expiry = None
            self.feed_source = 'MOCK' if self.mode == 'MOCK' else 'PENDING'
            self.disruption_counter = 0
            self.feed_disrupted = False
            self.last_tick_time = None
            self.logs = []

            self.strategy_state = {'PE': self._new_leg_state(), 'CE': self._new_leg_state()}

            if self.mode == "MOCK":
                ist = pytz.timezone('Asia/Kolkata')
                now_ist = datetime.datetime.now(ist)
                self.simulated_dt = now_ist.replace(hour=9, minute=25, second=0, microsecond=0)
                self.spot_price = 23200.0
                self.add_log(f"Starting Mock Simulator at {self.simulated_dt.strftime('%Y-%m-%d %H:%M:%S')} IST (Nifty Spot: {self.spot_price:.2f})")
            else:
                is_trading_day, day_reason = get_market_day_status(self.get_current_time())
                if not is_trading_day:
                    self.status = "STOPPED"
                    msg = f"Cannot start live session: Market is closed today ({day_reason})."
                    self.add_log(msg)
                    self.broadcast({"event": "status", "status": "STOPPED", "log": msg})
                    self.broadcast({"event": "market_status", "status": f"CLOSED ({day_reason})", "reason": day_reason})
                    self.persist_state()
                    return
                self.simulated_dt = None
                self.add_log("Initializing Live Tracking Session...")

            self.session_id += 1
            current_session = self.session_id
            self.status = "RUNNING"
            self.thread = threading.Thread(target=self._run_loop, args=(current_session,), daemon=True)
            self.thread.start()

    def stop(self):
        with self.lock:
            self._stop_internal()
        if self.thread and self.thread.is_alive() and threading.current_thread() != self.thread:
            self.thread.join(timeout=2.0)

    def _teardown_websocket(self):
        """Synchronously stop auto-reconnect and close all active/orphaned KiteTicker instances."""
        self._ws_generation = getattr(self, '_ws_generation', 0) + 1
        sockets = []
        if getattr(self, 'kws', None) is not None:
            sockets.append(self.kws)
        for s in getattr(self, '_spawned_sockets', []):
            if s is not None and s not in sockets:
                sockets.append(s)
        for ws in sockets:
            for fn in ('stop_retry', 'close'):
                try:
                    if hasattr(ws, fn):
                        getattr(ws, fn)()
                except Exception:
                    pass
        self.kws = None
        self._spawned_sockets = []
        self.websocket_active = False
        self._ws_connecting_since = 0.0

    def _stop_internal(self):
        if self.status in ["RUNNING", "FEED_DISRUPTED"]:
            self.status = "STOPPED"
            self.add_log("Session Stopped.")
            self.broadcast({"event": "status", "status": "STOPPED", "log": "Session Stopped."})

            stop_dt = self.get_current_time()
            for opt_type in ['PE', 'CE']:
                state = self.strategy_state.get(opt_type, {})
                if state.get('entry_order_id') and state.get('strike'):
                    self._cancel_resting_entry(opt_type, state['strike'], state, stop_dt)
                if state.get('position') is not None:
                    self.add_log(f"Square-off: Closed {opt_type} position on stop.")

            if getattr(self, 'kws', None) or getattr(self, '_spawned_sockets', []):
                self.add_log("Disconnecting WebSocket...")
            self._teardown_websocket()
            self.websocket_tokens = {}
            self.spot_token = None
            self.simulated_dt = None
            self.persist_state()

    def _sync_session(self, current_time):
        """Download today's data / broker quotes & orders and reconstruct mid-day state safely."""
        self.add_log("Synchronizing session state with today's intraday spot data...")
        if current_time.time() < datetime.time(9, 30):
            self.add_log("Current time is before 09:30 AM. Ticks will be processed in real-time. Strike selection will occur at 09:30 AM.")
            return
        self._sync_in_progress = True
        try:
            target_date_str = current_time.strftime('%Y-%m-%d') if hasattr(current_time, 'strftime') else str(current_time)[:10]
            saved_state = load_live_state()
            saved_pe_k = (saved_state or {}).get('strategy_state', {}).get('PE', {}).get('strike') if saved_state and saved_state.get('date') == target_date_str else None
            saved_ce_k = (saved_state or {}).get('strategy_state', {}).get('CE', {}).get('strike') if saved_state and saved_state.get('date') == target_date_str else None
            pe_strike = int(saved_pe_k) if saved_pe_k else None
            ce_strike = int(saved_ce_k) if saved_ce_k else None

            if self.mode in ["LIVE", "LIVE_REAL"] and pe_strike and ce_strike:
                self.strategy_state.setdefault('PE', self._new_leg_state())['strike'] = pe_strike
                self.strategy_state.setdefault('CE', self._new_leg_state())['strike'] = ce_strike
                self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                self.add_log(f"[Sync] Restored 09:30 Strikes from live_state.json: PE {pe_strike} | CE {ce_strike}")
            else:
                df = pd.DataFrame()
                try:
                    raw_df = yf.download(tickers=self.symbol, period='1d', interval='1m')
                    if raw_df is not None and not raw_df.empty:
                        if isinstance(raw_df.columns, pd.MultiIndex):
                            raw_df.columns = [col[0] for col in raw_df.columns]
                        raw_df = raw_df.reset_index()
                        raw_df['Datetime'] = pd.to_datetime(raw_df['Datetime'])
                        try:
                            raw_df['Datetime'] = raw_df['Datetime'].dt.tz_convert('Asia/Kolkata')
                        except TypeError:
                            if raw_df['Datetime'].dt.tz is None:
                                raw_df['Datetime'] = raw_df['Datetime'].dt.localize('UTC').dt.tz_convert('Asia/Kolkata')
                        same_day = raw_df[raw_df['Datetime'].dt.strftime('%Y-%m-%d') == target_date_str]
                        raw_df = (same_day if not same_day.empty else raw_df[raw_df['Datetime'] <= current_time]).sort_values('Datetime').reset_index(drop=True)
                        raw_df = raw_df[raw_df['Datetime'] <= current_time].sort_values('Datetime').reset_index(drop=True)
                        df = raw_df
                except Exception as yf_err:
                    self.add_log(f"⚠️ [Sync] Historical spot download fallback needed: {yf_err}")

                bars_before_930 = df[df['Datetime'].dt.time <= datetime.time(9, 30)] if not df.empty else pd.DataFrame()
                if not bars_before_930.empty:
                    spot_930 = float(bars_before_930.iloc[-1]['Close'])
                    pe_strike = round_to_nearest_strike(spot_930 + self.strike_offset_pe)
                    ce_strike = round_to_nearest_strike(spot_930 + self.strike_offset_ce)
                    self.strategy_state['PE']['strike'] = pe_strike
                    self.strategy_state['CE']['strike'] = ce_strike
                    self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                    self.add_log(f"Strikes Selected at 09:30 AM close ({spot_930:.2f}): PE {pe_strike} | CE {ce_strike}")
                elif self.mode == "MOCK":
                    self.add_log("No historical spot data available for today yet. Waiting for market ticks.")
                    return
                else:
                    # Autonomous self-healing strike recovery when yfinance 1m bars are absent/stale
                    today_tr_hint = [t for t in load_live_trades() if t.get('date') == target_date_str]
                    for tr_h in today_tr_hint:
                        if tr_h.get('type') == 'PE' and tr_h.get('strike'):
                            pe_strike = int(tr_h['strike'])
                        elif tr_h.get('type') == 'CE' and tr_h.get('strike'):
                            ce_strike = int(tr_h['strike'])
                    if (not pe_strike or not ce_strike) and self.kite:
                        try:
                            spot_q = self.kite.quote(["NSE:NIFTY 50"])
                            spot_est = float(spot_q.get("NSE:NIFTY 50", {}).get("last_price", 0.0) or 0.0)
                            if spot_est > 0:
                                pe_strike = pe_strike or round_to_nearest_strike(spot_est + self.strike_offset_pe)
                                ce_strike = ce_strike or round_to_nearest_strike(spot_est + self.strike_offset_ce)
                        except Exception:
                            pass
                    if (not pe_strike or not ce_strike) and float(getattr(self, 'spot_price', 0.0) or 0.0) > 0:
                        spot_est = float(self.spot_price)
                        pe_strike = pe_strike or round_to_nearest_strike(spot_est + self.strike_offset_pe)
                        ce_strike = ce_strike or round_to_nearest_strike(spot_est + self.strike_offset_ce)
                    if pe_strike:
                        self.strategy_state['PE']['strike'] = pe_strike
                    if ce_strike:
                        self.strategy_state['CE']['strike'] = ce_strike
                    if pe_strike or ce_strike:
                        self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                        self.add_log(f"⚡ [Sync Self-Heal] Recovered strikes without yfinance bars: PE {pe_strike} | CE {ce_strike}")
                    else:
                        self.add_log("⚠️ [Sync] No 09:30 spot bars yet; proceeding directly to ledger & broker state recovery.")
                    record_runtime_anomaly("SYNC_SPOT_FALLBACK_USED", {"date": target_date_str, "pe_strike": pe_strike, "ce_strike": ce_strike})

            modes = [m for m in ('PE', 'CE') if self.strategy_type in (f'{m}_SELL', 'BOTH')]
            expiry_date = self.get_nearest_nifty_expiry(current_time)

            if self.mode == "MOCK":
                if 'df' not in locals():
                    df = yf.download(tickers=self.symbol, period='1d', interval='1m')
                    if isinstance(df.columns, pd.MultiIndex):
                        df.columns = [col[0] for col in df.columns]
                    df = df.reset_index()
                    df['Datetime'] = pd.to_datetime(df['Datetime']).dt.tz_convert('Asia/Kolkata')
                    df = df[df['Datetime'] <= current_time].sort_values('Datetime').reset_index(drop=True)
                self.spot_price = df.iloc[-1]['Close']
                for opt_type in modes:
                    state = self.strategy_state[opt_type]
                    strike = state['strike']
                    for _, bar in df.iterrows():
                        bar_dt = bar['Datetime']
                        bar_time = bar_dt.time()
                        t_years = get_time_to_expiry_years(bar_dt, expiry_date)
                        s_op, s_hi, s_lo, s_cl = bar['Open'], bar['High'], bar['Low'], bar['Close']
                        if opt_type == 'CE':
                            o_open, o_high, o_low, o_close = (
                                black_scholes(s_op, strike, t_years, self.r, self.iv, 'CE'),
                                black_scholes(s_hi, strike, t_years, self.r, self.iv, 'CE'),
                                black_scholes(s_lo, strike, t_years, self.r, self.iv, 'CE'),
                                black_scholes(s_cl, strike, t_years, self.r, self.iv, 'CE'),
                            )
                        else:
                            o_open, o_high, o_low, o_close = (
                                black_scholes(s_op, strike, t_years, self.r, self.iv, 'PE'),
                                black_scholes(s_lo, strike, t_years, self.r, self.iv, 'PE'),
                                black_scholes(s_hi, strike, t_years, self.r, self.iv, 'PE'),
                                black_scholes(s_cl, strike, t_years, self.r, self.iv, 'PE'),
                            )
                        if bar_time <= datetime.time(9, 30):
                            state['day_high'] = max(state['day_high'], o_high)
                            state['price'] = o_close
                            continue
                        if bar_time >= datetime.time(15, 15):
                            if state['position'] is not None:
                                mult = 2 if state['position'] == 'SHORT_2_LOTS' else 1
                                self.realized_pnl += (round(state['entry_price'], 2) - round(o_close, 2)) * mult * self.lot_size
                                state['position'] = None
                                state['unrealized'] = 0.0
                            continue
                        if state['position'] is None:
                            state['day_high'] = max(state['day_high'], o_high)
                            target_entry = state['day_high'] * (1.0 - self.entry_discount)
                            if state.get('above_entry_threshold') is None:
                                state['above_entry_threshold'] = (o_open > target_entry)
                            if o_high > target_entry:
                                state['above_entry_threshold'] = True
                            if state['entry_count'] < self.max_reentries and state.get('above_entry_threshold', False) and o_low <= target_entry:
                                state['position'] = 'SHORT_2_LOTS'
                                state['entry_price'] = target_entry
                                state['entry_count'] += 1
                                state['current_sl'] = state['day_high']
                                state['target'] = state['day_high'] * (1.0 - self.lot_1_target_pct)
                                state['min_price'] = o_low
                                state['entry_time'] = bar_dt.strftime('%H:%M:%S')
                                state['above_entry_threshold'] = None
                        elif state['position'] == 'SHORT_2_LOTS':
                            state['min_price'] = min(state['min_price'], o_low)
                            state['unrealized'] = (state['entry_price'] - o_close) * 2 * self.lot_size
                            state['current_sl'] = state['day_high'] * 0.9 if state['min_price'] <= state['day_high'] * 0.7 else state['day_high']
                            if o_high >= state['current_sl']:
                                self.realized_pnl += (round(state['entry_price'], 2) - round(state['current_sl'], 2)) * 2 * self.lot_size
                                state['position'] = None
                                state['unrealized'] = 0.0
                                state['day_high'] = max(state['day_high'], o_high)
                                state['above_entry_threshold'] = None
                            elif o_low <= state['target']:
                                self.realized_pnl += (round(state['entry_price'], 2) - round(state['target'], 2)) * self.lot_size
                                state['position'] = 'SHORT_1_LOT'
                                state['unrealized'] = (state['entry_price'] - o_close) * self.lot_size
                                state['current_sl'] = get_trailed_sl(state['min_price'], state['day_high'])
                        elif state['position'] == 'SHORT_1_LOT':
                            state['min_price'] = min(state['min_price'], o_low)
                            state['current_sl'] = get_trailed_sl(state['min_price'], state['day_high'])
                            state['unrealized'] = (state['entry_price'] - o_close) * self.lot_size
                            if o_high >= state['current_sl']:
                                self.realized_pnl += (round(state['entry_price'], 2) - round(state['current_sl'], 2)) * self.lot_size
                                state['position'] = None
                                state['unrealized'] = 0.0
                                state['day_high'] = max(state['day_high'], o_high)
                                state['above_entry_threshold'] = None
                        state['price'] = o_close
            else:
                if self.kite:
                    self.add_log("[Sync] Fetching official exchange Day High and Quotes from Zerodha...")
                    symbols_to_fetch = []
                    opt_types = []
                    for opt_type in modes:
                        state = self.strategy_state[opt_type]
                        strike = state['strike']
                        if strike:
                            symbols_to_fetch.append(self.get_option_symbol(strike, opt_type, current_time))
                            opt_types.append(opt_type)
                    if symbols_to_fetch:
                        try:
                            quotes = self.kite.quote(symbols_to_fetch)
                            for opt_type in opt_types:
                                state = self.strategy_state[opt_type]
                                strike = state['strike']
                                opt_symbol = self.get_option_symbol(strike, opt_type, current_time)
                                if opt_symbol in quotes:
                                    qd = quotes[opt_symbol]
                                    state['day_high'] = float(qd.get("ohlc", {}).get("high", 0.0))
                                    state['price'] = float(qd.get("last_price", 0.0))
                                    state['min_price'] = float(qd.get("ohlc", {}).get("low", state['price']))
                                    target_entry = state['day_high'] * (1.0 - self.entry_discount)
                                    if state['price'] > 0:
                                        grace_lo = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
                                        state['above_entry_threshold'] = True if (state.get('entry_count', 0) == 0 and grace_lo <= state['price'] <= target_entry) else (state['price'] > target_entry)
                                    self.add_log(f"[Sync] {opt_type} {strike} Official Zerodha High (X): {state['day_high']:.2f} | LTP: {state['price']:.2f}")
                                if state.get('day_high', 0.0) <= 0.0 or state.get('price', 0.0) <= 0.0:
                                    self.add_log(f"⚡ [Sync Invariant Breach] {opt_type} {strike} has invalid Day High or price. Triggering autonomous recovery...")
                                    self.autonomous_heal_strike(opt_type, strike, current_time)
                        except Exception as ex:
                            self.add_log(f"⚠️ [Sync] Error fetching Zerodha quotes: {ex}")
                            for opt_type in opt_types:
                                st = self.strategy_state[opt_type]
                                if st.get('strike') and (st.get('day_high', 0.0) <= 0.0 or st.get('price', 0.0) <= 0.0):
                                    self.autonomous_heal_strike(opt_type, st['strike'], current_time)
                else:
                    self.add_log("⚠️ [Sync] Zerodha not connected. Cannot fetch exchange quotes. Awaiting token...")
                    for opt_type in modes:
                        st = self.strategy_state[opt_type]
                        if st.get('strike') and (st.get('day_high', 0.0) <= 0.0 or st.get('price', 0.0) <= 0.0):
                            self.autonomous_heal_strike(opt_type, st['strike'], current_time)

            # 3.5 Restore persisted intraday state
            restored_legs = set()
            if saved_state and saved_state.get('date') == target_date_str:
                self.realized_pnl = float(saved_state.get('realized_pnl', self.realized_pnl) or 0.0)
                self.realized_charges = float(saved_state.get('realized_charges', self.realized_charges) or 0.0)
                if 'circuit_breaker_tripped' in saved_state:
                    self.circuit_breaker_tripped = bool(saved_state['circuit_breaker_tripped'])
                for opt_type in ['PE', 'CE']:
                    s_leg = saved_state.get('strategy_state', {}).get(opt_type, {})
                    leg = self.strategy_state[opt_type]
                    for fk in ('recent_sl_times', 'cooldown_until', 'last_sl_exit_time', 'sl_order_id'):
                        if s_leg.get(fk):
                            leg[fk] = s_leg[fk]
                    if s_leg.get('open_premium', 0.0) > 0:
                        leg['open_premium'] = s_leg['open_premium']
                    for bk in ('runaway_blocked', 'trend_frozen', 'target_win_locked', 'entry_brokerage_pending'):
                        if bk in s_leg:
                            leg[bk] = bool(s_leg[bk])
                    if 'consec_sl' in s_leg:
                        leg['consec_sl'] = int(s_leg['consec_sl'] or 0)
                    if s_leg.get('remaining_qty_override'):
                        leg['remaining_qty_override'] = int(s_leg['remaining_qty_override'])
                    if s_leg.get('entry_order_id'):
                        leg['entry_order_id'] = s_leg['entry_order_id']
                        leg['entry_order_price'] = float(s_leg.get('entry_order_price', 0.0) or 0.0)
                    if s_leg.get('day_high', 0.0) > leg.get('day_high', 0.0):
                        leg['day_high'] = s_leg['day_high']
                    if not s_leg.get('position') and s_leg.get('above_entry_threshold') is not None:
                        leg['above_entry_threshold'] = bool(s_leg['above_entry_threshold'])
                    if s_leg.get('position'):
                        leg['position'] = s_leg['position']
                        leg['entry_price'] = s_leg.get('entry_price', 0.0)
                        leg['entry_time'] = s_leg.get('entry_time')
                        leg['current_sl'] = s_leg.get('current_sl', 0.0)
                        leg['target'] = s_leg.get('target', 0.0)
                        leg['min_price'] = s_leg.get('min_price', float('inf'))
                        leg['entry_count'] = s_leg.get('entry_count', 1)
                        restored_legs.add(opt_type)
                        self.add_log(f"[Sync] Restored in-flight {opt_type} position: {leg['position']} @ ₹{leg['entry_price']:.2f} (Entry: {leg['entry_time']}, SL ID: {leg.get('sl_order_id')})")
                if saved_state.get('logs') and len(self.logs) <= 5:
                    self.logs = saved_state.get('logs', []) + self.logs

            # 4. Reconstruct realized totals + positions from live_trades.json & Zerodha broker-truth BEFORE post-sync order reconcile
            try:
                trades = load_live_trades()
                today_trades = [t for t in trades if t.get('date') == target_date_str]
                if today_trades:
                    self.realized_pnl = sum(t.get('pnl', 0.0) for t in today_trades)
                    self.realized_charges = sum(t.get('charges', 0.0) for t in today_trades)
                    self.add_log(f"[Sync] Initialized realized PnL to actual trade log sum: ₹{self.realized_pnl:.2f} (Charges: ₹{self.realized_charges:.2f})")

                    for opt_type in ['PE', 'CE']:
                        opt_trades = [t for t in today_trades if t.get('type') == opt_type]
                        if opt_trades:
                            state = self.strategy_state[opt_type]
                            if any('Target' in t.get('reason', '') for t in opt_trades):
                                state['target_win_locked'] = True
                            last_trade = opt_trades[-1]
                            reason = last_trade.get('reason', '')
                            if 'Target (Lot 1)' in reason:
                                state['position'] = 'SHORT_1_LOT'
                                state['entry_price'] = last_trade.get('entry_price', 0.0)
                                state['entry_time'] = last_trade.get('entry_time')
                                state['entry_brokerage_pending'] = False
                                if state.get('day_high', 0.0) == 0.0:
                                    state['day_high'] = last_trade.get('day_high', 0.0)
                                state['current_sl'] = last_trade.get('sl', 0.0)
                                t_saved = last_trade.get('target', 0.0)
                                if t_saved and t_saved > 0:
                                    state['target'] = t_saved
                                elif state.get('day_high', 0.0) > 0:
                                    raw_t = state['day_high'] * (1.0 - self.lot_1_target_pct)
                                    state['target'] = round_to_tick(raw_t) if self.mode in ("LIVE", "LIVE_REAL") else raw_t
                                state['min_price'] = min(state.get('min_price', float('inf')), last_trade.get('exit_price', 0.0))
                                self.add_log(f"[Sync] Reconstructed open {opt_type} position: SHORT_1_LOT (Entry: {state['entry_price']})")
                            elif opt_type not in restored_legs:
                                state['position'] = None
                                state['entry_price'] = 0.0
                                state['entry_time'] = None
                                state['current_sl'] = 0.0
                                state['target'] = 0.0
                                state['min_price'] = float('inf')
                                state['above_entry_threshold'] = None
                                self.add_log(f"[Sync] Reconstructed open {opt_type} position: None (Closed via {reason})")
                            unique_entries = len({t.get('entry_time') for t in opt_trades if t.get('entry_time')})
                            state['entry_count'] = max(state.get('entry_count', 0), unique_entries)
                            replayed_consec_sl = 0
                            for tr in opt_trades:
                                tr_reason = tr.get('reason', '')
                                tr_net = float(tr.get('net_pnl', float(tr.get('pnl', 0.0)) - float(tr.get('charges', 0.0))))
                                if 'Target' in tr_reason:
                                    replayed_consec_sl = 0
                                elif 'Stop Loss' in tr_reason and tr_net < 0:
                                    replayed_consec_sl += 1
                            if state.get('consec_sl', 0) < replayed_consec_sl:
                                state['consec_sl'] = replayed_consec_sl
                            if getattr(self, 'enable_2sl_trend_freeze', True) and state.get('consec_sl', 0) >= 2:
                                state['trend_frozen'] = True

                if self.mode == "LIVE_REAL" and self.kite:
                    try:
                        self.add_log("[Sync] Reconciling live positions and open SL orders with Zerodha broker...")
                        net_positions = (self.kite.positions() or {}).get("net", [])
                        open_orders = []
                        try:
                            open_orders = [o for o in (self.kite.orders() or []) if o.get("status") in ["OPEN", "TRIGGER PENDING"]]
                        except Exception as ex_ord:
                            print(f"Notice fetching open orders: {ex_ord}")

                        for opt_type in ['PE', 'CE']:
                            state = self.strategy_state[opt_type]
                            strike = state.get('strike')
                            if not strike:
                                continue
                            symbol = self.get_option_symbol(strike, opt_type, current_time)
                            tsym = symbol.split(":")[1] if ":" in symbol else symbol
                            broker_match = next((p for p in net_positions if p.get("tradingsymbol") == tsym), None)
                            if broker_match:
                                net_qty = int(broker_match.get("quantity", 0) or 0)
                                if net_qty < 0:
                                    abs_q = abs(net_qty)
                                    short_lots = abs_q // self.lot_size
                                    state['position'] = 'SHORT_2_LOTS' if short_lots >= 2 or abs_q > self.lot_size else 'SHORT_1_LOT'
                                    if abs_q not in (self.lot_size, 2 * self.lot_size):
                                        state['remaining_qty_override'] = abs_q
                                    avg_p = float(broker_match.get("average_price") or broker_match.get("buy_price") or state.get('entry_price', 0.0))
                                    if avg_p > 0:
                                        state['entry_price'] = round_to_tick(avg_p)
                                    self.add_log(f"🎯 [Broker Reconciled] {opt_type} {strike}: Confirmed {state['position']} on Zerodha @ ₹{state['entry_price']:.2f}")

                                    sl_match = next((o for o in open_orders if o.get("tradingsymbol") == tsym and o.get("transaction_type") == "BUY" and o.get("order_type") == "SL"), None)
                                    if sl_match:
                                        state['sl_order_id'] = sl_match.get("order_id")
                                        state['current_sl'] = round_to_tick(float(sl_match.get("trigger_price", state.get('current_sl', 0.0))))
                                        self.add_log(f"🛡️ [Broker Reconciled] Found active SL-L order {state['sl_order_id']} for {opt_type} {strike} (Trigger: ₹{state['current_sl']:.2f})")
                                elif net_qty == 0 and state['position'] is not None:
                                    self.add_log(f"ℹ️ [Broker Reconciled] {opt_type} {strike} is flat on Zerodha. Clearing local state.")
                                    state['position'] = None
                                    state['sl_order_id'] = None
                                    state.pop('remaining_qty_override', None)
                    except Exception as e:
                        self.add_log(f"⚠️ [Broker Position Sync Warning] {e}")

                # 5. Now reconcile pending SL fills/missing SL & resting entries AFTER trade/broker truth is applied
                if saved_state and saved_state.get('date') == target_date_str:
                    self._reconcile_broker_state_on_sync(current_time)

                # 6. Tick-rounded SL and target recalculation for active positions
                for opt_type in ['PE', 'CE']:
                    state = self.strategy_state[opt_type]
                    if state['position'] == 'SHORT_1_LOT':
                        raw_sl = get_trailed_sl(state['min_price'], state['day_high'])
                        state['current_sl'] = round_to_tick(raw_sl) if self.mode in ("LIVE", "LIVE_REAL") else raw_sl
                    elif state['position'] == 'SHORT_2_LOTS':
                        raw_tgt = state['day_high'] * (1.0 - self.lot_1_target_pct)
                        if state.get('target', 0.0) <= 0.0 and state['day_high'] > 0:
                            state['target'] = round_to_tick(raw_tgt) if self.mode in ("LIVE", "LIVE_REAL") else raw_tgt
                        raw_sl = state['day_high'] * 0.9 if state['min_price'] <= state['day_high'] * 0.7 else state['day_high']
                        state['current_sl'] = round_to_tick(raw_sl) if self.mode in ("LIVE", "LIVE_REAL") else raw_sl
            except Exception as e:
                self.add_log(f"Error re-syncing positions from trade log: {e}")

            if self.mode in ["LIVE", "LIVE_REAL"]:
                self._resolve_and_subscribe_tokens(current_time)

            self.add_log(f"Synchronization complete. PE Strike: {pe_strike} (Day High: {self.strategy_state['PE']['day_high']:.2f}, Pos: {self.strategy_state['PE']['position']}) | CE Strike: {ce_strike} (Day High: {self.strategy_state['CE']['day_high']:.2f}, Pos: {self.strategy_state['CE']['position']})")
        except Exception as e:
            self.add_log(f"Error during synchronization: {str(e)}")
        finally:
            self._sync_in_progress = False

    def _normalize_dt_tz(self, dt_val, ref_dt):
        if isinstance(dt_val, str):
            try:
                dt_val = datetime.datetime.fromisoformat(dt_val)
            except Exception:
                return None
        if not dt_val:
            return None
        if hasattr(ref_dt, 'tzinfo') and ref_dt.tzinfo is not None and dt_val.tzinfo is None:
            return ref_dt.tzinfo.localize(dt_val)
        if hasattr(ref_dt, 'tzinfo') and ref_dt.tzinfo is None and dt_val.tzinfo is not None:
            return dt_val.replace(tzinfo=None)
        return dt_val

    def _evaluate_runaway_shield(self, opt_type, strike, state, o_price, current_time):
        """Evaluate Runaway +50% Shield strictly against live LTP with 15m oscillation hold."""
        hold_until = state.get('runaway_hold_until')
        if hold_until:
            hold_dt = self._normalize_dt_tz(hold_until, current_time)
            if hold_dt and current_time < hold_dt:
                return True
            state['runaway_hold_until'] = None
            state['runaway_blocked'] = False
            state['runaway_flip_times'] = []
            state['above_entry_threshold'] = False
            self.add_log(f"🟢 [RUNAWAY HOLD EXPIRED] {opt_type} {strike} oscillation hold ended. Resuming entry watch.")

        runaway_pct = getattr(self, 'runaway_block_pct', 0.0)
        open_px = state.get('open_premium', 0.0)
        if open_px <= 0 and state.get('day_high', 0.0) > 0 and o_price > 0:
            open_px = o_price
            state['open_premium'] = open_px

        if not (runaway_pct > 0 and open_px > 0 and o_price > 0):
            return bool(state.get('runaway_blocked', False))

        runaway_thresh = open_px * (1.0 + runaway_pct)
        toggled = False
        if not state.get('runaway_blocked', False) and o_price >= runaway_thresh:
            state['runaway_blocked'] = True
            state['above_entry_threshold'] = False
            toggled = True
            self.add_log(f"🛡️ [RUNAWAY SHIELD] {opt_type} {strike} surged +{runaway_pct*100:.0f}%+ vs open (₹{open_px:.2f} -> ₹{o_price:.2f}). Entries paused until reversion.")
        elif state.get('runaway_blocked', False) and getattr(self, 'runaway_unlock_on_reversion', True) and o_price <= open_px:
            state['runaway_blocked'] = False
            state['above_entry_threshold'] = False
            toggled = True
            self.add_log(f"🟢 [RUNAWAY UNLOCKED] {opt_type} {strike} reverted <= open (₹{o_price:.2f} <= ₹{open_px:.2f}). Requiring fresh rebound above entry level.")

        if toggled:
            flips = []
            for t in state.get('runaway_flip_times', []):
                t_dt = self._normalize_dt_tz(t, current_time)
                if t_dt and hasattr(current_time, '__sub__') and (current_time - t_dt).total_seconds() <= 60.0:
                    flips.append(t_dt)
            flips.append(current_time)
            if len(flips) >= 4:
                state['runaway_blocked'] = True
                state['runaway_hold_until'] = current_time + datetime.timedelta(minutes=15)
                state['runaway_flip_times'] = []
                state['above_entry_threshold'] = False
                hold_str = state['runaway_hold_until'].strftime('%H:%M:%S')
                self.add_log(f"🛡️ [AUTO-HEAL OSCILLATION] {opt_type} {strike} toggled Runaway Shield 4+ times in 60s. Holding entries silently until {hold_str}.")
                record_runtime_anomaly("RUNAWAY_OSCILLATION_HEALED", {"leg": opt_type, "strike": strike, "open_premium": round(open_px, 2), "price": round(o_price, 2)})
            else:
                state['runaway_flip_times'] = flips

        return bool(state.get('runaway_blocked', False))

    def _calc_paper_sl_fill(self, state, o_price, current_sl):
        """Calculate realistic virtual SL exit price using live best_ask or LTP + 0.05 tick rounding."""
        ticked_sl = round_to_tick(current_sl) if self.mode in ("LIVE", "LIVE_REAL") else current_sl
        if self.mode != "LIVE":
            return ticked_sl
        raw_ask = float(state.get('best_ask', 0.0) or 0.0)
        eff_px = raw_ask if raw_ask > 0 else o_price
        if getattr(self, 'realistic_paper_sl_fill', True) and eff_px > current_sl:
            return round_to_tick(eff_px)
        return ticked_sl

    def _evaluate_strategy_for_leg(self, opt_type, o_price, o_high, o_low, current_time):
        state = self.strategy_state[opt_type]
        strike = state['strike']
        if strike is None:
            return

        t_time = current_time.time()

        # 15:15 Square-off
        if t_time >= datetime.time(15, 15):
            if state.get('entry_order_id'):
                self._cancel_resting_entry(opt_type, strike, state, current_time)
            if state['position'] is not None:
                lots_closed = 2 if state['position'] == 'SHORT_2_LOTS' else 1
                qty_to_close = int(state.get('remaining_qty_override') or (lots_closed * self.lot_size))
                raw_ask = float(state.get('best_ask', 0.0) or 0.0) if self.mode == "LIVE" else 0.0
                exit_price = round_to_tick(raw_ask if raw_ask > 0 else o_price) if self.mode in ("LIVE", "LIVE_REAL") else o_price

                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    exit_price = self._close_position_real(symbol, qty_to_close, state, exit_price, cancel_first=True)
                elif state.get('sl_order_id'):
                    if self.mode == "LIVE_REAL":
                        self.cancel_zerodha_order(state['sl_order_id'])
                    state['sl_order_id'] = None

                pnl, _, _ = self._record_trade_slice(
                    opt_type, strike, lots_closed, state['entry_price'], exit_price,
                    state['current_sl'], state['day_high'], "Square-off (15:15)", current_time, state
                )
                self.add_log(f"[SQUARE-OFF] Closed {opt_type} {strike} Short {lots_closed} Lot(s) at {exit_price:.2f} (PnL: ₹{pnl:+.2f})")
                send_telegram_alert(f"⏰ <b>15:15 SQUARE-OFF</b>\n{opt_type} {strike} ({lots_closed} Lots)\nExit Price: ₹{exit_price:.2f}\nPnL: ₹{pnl:.2f}")

                state['position'] = None
                state['unrealized'] = 0.0
                state['above_entry_threshold'] = None
                state['sl_order_id'] = None
                state.pop('remaining_qty_override', None)
                self.persist_state()
            return

        if state['position'] is None:
            win_locked = bool(getattr(self, 'lock_leg_after_target_win', True) and state.get('target_win_locked', False))
            if getattr(self, 'feed_disrupted', False) or getattr(self, 'circuit_breaker_tripped', False) or state.get('trend_frozen', False) or win_locked:
                if state.get('entry_order_id'):
                    self._cancel_resting_entry(opt_type, strike, state, current_time)
                return

            cutoff_t = self._parse_entry_cutoff_time()
            if cutoff_t is not None and t_time >= cutoff_t:
                if state.get('entry_order_id'):
                    self._cancel_resting_entry(opt_type, strike, state, current_time)
                return

            min_day_h = float(getattr(self, 'min_day_high', 0.0) or 0.0)
            if min_day_h > 0 and state.get('day_high', 0.0) > 0 and state['day_high'] < min_day_h:
                if state.get('entry_order_id'):
                    self._cancel_resting_entry(opt_type, strike, state, current_time)
                if not state.get('_min_high_warned'):
                    state['_min_high_warned'] = True
                    self.add_log(f"🛡️ [MIN PREMIUM FLOOR] {opt_type} {strike} Day High ₹{state['day_high']:.2f} < ₹{min_day_h:.0f}. Entries skipped.")
                return

            if self._evaluate_runaway_shield(opt_type, strike, state, o_price, current_time):
                if state.get('entry_order_id'):
                    self._cancel_resting_entry(opt_type, strike, state, current_time)
                return

            cooldown_until = state.get('cooldown_until')
            if cooldown_until:
                cooldown_until_dt = self._normalize_dt_tz(cooldown_until, current_time)
                if cooldown_until_dt:
                    if current_time < cooldown_until_dt:
                        if state.get('entry_order_id'):
                            self._cancel_resting_entry(opt_type, strike, state, current_time)
                        return
                    state['cooldown_until'] = None
                    self.add_log(f"🟢 [COOLDOWN EXPIRED] {opt_type} 45-minute cooling period ended. Resuming trade evaluation.")
                    send_telegram_alert(f"🟢 <b>COOLDOWN EXPIRED</b>\n{opt_type} cooling period ended. Resuming trade evaluation.")

            sl_cd_sec = int(getattr(self, 'post_sl_cooldown_seconds', 20) or 0)
            last_sl_dt = self._normalize_dt_tz(state.get('last_sl_exit_time'), current_time)
            if sl_cd_sec > 0 and last_sl_dt and hasattr(current_time, '__sub__'):
                if (current_time - last_sl_dt).total_seconds() < sl_cd_sec:
                    if state.get('entry_order_id'):
                        self._cancel_resting_entry(opt_type, strike, state, current_time)
                    return

            raw_target_entry = state['day_high'] * (1.0 - self.entry_discount)
            target_entry = round_to_tick(raw_target_entry) if self.mode in ("LIVE", "LIVE_REAL") else raw_target_entry

            grace_triggered_now = False
            if state.get('above_entry_threshold') is None:
                if o_price > 0:
                    grace_lower_bound = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
                    if state.get('entry_count', 0) == 0 and grace_lower_bound <= o_price <= target_entry:
                        state['above_entry_threshold'] = True
                        grace_triggered_now = True
                        self.add_log(f"🎯 [GRACE BAND ACTIVE] {opt_type} {strike} opened at ₹{o_price:.2f} within 5% grace band [{grace_lower_bound:.2f} - {target_entry:.2f}]. Enabling immediate entry.")
                    else:
                        state['above_entry_threshold'] = (o_price > target_entry)
            elif o_price > target_entry:
                state['above_entry_threshold'] = True

            if state['entry_count'] < self.max_reentries:
                desired_limit = round_to_tick(raw_target_entry)
                is_resting_real = (self.mode == "LIVE_REAL" and self.kite is not None and getattr(self, 'resting_limit_entries', True))
                is_resting_sim = (self.mode == "LIVE" and getattr(self, 'resting_limit_entries', True))

                if is_resting_real and state.get('above_entry_threshold', False) and desired_limit > 0 and o_price > 0:
                    existing_id = state.get('entry_order_id')
                    if existing_id:
                        if abs(desired_limit - state.get('entry_order_price', 0.0)) >= 0.05:
                            if self._modify_limit_order_price(existing_id, desired_limit):
                                state['entry_order_price'] = desired_limit
                                return
                            state['last_order_poll_mono'] = time.monotonic()
                            post_snap = self._get_order_snapshot(existing_id)
                            self._finalize_real_resting_snap(opt_type, strike, state, post_snap, desired_limit, current_time)
                            return
                        now_m = time.monotonic()
                        poll_interval = 0.5 if o_price <= (state.get('entry_order_price', 0.0) + 0.50) else 2.0
                        if (now_m - float(state.get('last_order_poll_mono', 0.0) or 0.0)) >= poll_interval:
                            state['last_order_poll_mono'] = now_m
                            snap = self._get_order_snapshot(existing_id)
                            self._finalize_real_resting_snap(opt_type, strike, state, snap, desired_limit, current_time)
                        return
                    elif o_price > target_entry:
                        if self._check_entry_margin_ok(opt_type, 2, current_time):
                            symbol = self.get_option_symbol(strike, opt_type, current_time)
                            res = self.place_zerodha_order(symbol, "SELL", 2 * self.lot_size, order_type="LIMIT", price=desired_limit, wait_polls=0)
                            if res and res.get("order_id"):
                                state['entry_order_id'] = res["order_id"]
                                state['entry_order_price'] = desired_limit
                                state['last_order_poll_mono'] = 0.0
                                self.add_log(f"📌 [RESTING LIMIT ARMED] {opt_type} {strike} LIMIT SELL 2 Lots @ ₹{desired_limit:.2f} (Order {res['order_id']})")
                                self.persist_state()
                        return

                if is_resting_sim and state.get('above_entry_threshold', False) and desired_limit > 0 and o_price > 0:
                    existing_id = state.get('entry_order_id')
                    if existing_id and str(existing_id).startswith("SIM-"):
                        armed_px = state.get('entry_order_price', desired_limit)
                        if o_price <= armed_px:
                            self._activate_filled_entry(opt_type, strike, state, armed_px, 2, current_time)
                            return
                        if abs(desired_limit - armed_px) >= 0.05 and o_price > desired_limit:
                            state['entry_order_price'] = desired_limit
                            self.add_log(f"🔄 [SIM RESTING LIMIT UPDATED] {opt_type} {strike} -> ₹{desired_limit:.2f}")
                        return
                    elif o_price > target_entry:
                        if self._check_entry_margin_ok(opt_type, 2, current_time):
                            state['entry_order_id'] = f"SIM-{opt_type}-{state['entry_count'] + 1}"
                            state['entry_order_price'] = desired_limit
                            self.add_log(f"📌 [SIM RESTING LIMIT ARMED] {opt_type} {strike} LIMIT SELL 2 Lots @ ₹{desired_limit:.2f} (Order {state['entry_order_id']})")
                            self.persist_state()
                        return

                if o_price <= target_entry and o_price > 0 and state.get('above_entry_threshold', False):
                    raw_bid = float(state.get('best_bid', 0.0) or 0.0) if self.mode in ("LIVE", "LIVE_REAL") else 0.0
                    mkt_bid = round_to_tick(raw_bid if raw_bid > 0 else o_price) if self.mode in ("LIVE", "LIVE_REAL") else round(o_price, 2)
                    entry_fill_price = (min(desired_limit, mkt_bid) if desired_limit > 0 else mkt_bid) if grace_triggered_now else (desired_limit if self.mode in ("LIVE", "LIVE_REAL") else round(target_entry, 2))
                    entry_lots = 2

                    if not self._check_entry_margin_ok(opt_type, 2, current_time):
                        return

                    if self.mode == "LIVE_REAL" and self.kite:
                        symbol = self.get_option_symbol(strike, opt_type, current_time)
                        res = self.place_zerodha_order(symbol, "SELL", 2 * self.lot_size, order_type="LIMIT", price=entry_fill_price)
                        outcome, filled_qty, filled_px = self._resolve_entry_order_real(res, 2 * self.lot_size)
                        if outcome == "ABORT":
                            self.add_log(f"🔴 Real Entry Order not filled ({res.get('status') if res else 'ERROR'}). Position skipped.")
                            return
                        if filled_px > 0:
                            entry_fill_price = round_to_tick(filled_px)
                        if outcome == "PARTIAL":
                            self._handle_filled_entry_qty(opt_type, strike, state, filled_qty, entry_fill_price, current_time)
                            return

                    self._activate_filled_entry(opt_type, strike, state, entry_fill_price, entry_lots, current_time)

        elif state['position'] == 'SHORT_2_LOTS':
            state['min_price'] = min(state['min_price'], o_price)
            state['unrealized'] = (state['entry_price'] - o_price) * 2 * self.lot_size

            old_sl = state['current_sl']
            raw_new_sl = state['day_high'] * 0.9 if state['min_price'] <= state['day_high'] * 0.7 else state['day_high']
            new_sl = round_to_tick(raw_new_sl) if self.mode in ("LIVE", "LIVE_REAL") else raw_new_sl

            sl_qty_2 = int(state.get('remaining_qty_override') or (2 * self.lot_size))
            target_triggered_now = bool(state.get('target', 0.0) > 0 and o_price <= state['target'] and o_price < new_sl)
            if new_sl != old_sl and not target_triggered_now:
                state['current_sl'] = new_sl
                if not self._sync_exchange_sl_order(opt_type, strike, sl_qty_2, new_sl, current_time, state):
                    return

            if o_price >= state['current_sl']:
                exit_fill_price = self._calc_paper_sl_fill(state, o_price, state['current_sl'])
                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    exit_fill_price = self._close_position_real(symbol, sl_qty_2, state, exit_fill_price, cancel_first=False)
                self._finalize_sl_exit(opt_type, strike, state, exit_fill_price, current_time)

            elif state.get('target', 0.0) > 0 and o_price <= state['target']:
                raw_ask = float(state.get('best_ask', 0.0) or 0.0) if self.mode == "LIVE" else 0.0
                exit_fill_price = round_to_tick(raw_ask) if (self.mode == "LIVE" and raw_ask > 0) else (round_to_tick(state['target']) if self.mode in ("LIVE", "LIVE_REAL") else state['target'])
                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    reduced_sl_qty = max(0, sl_qty_2 - self.lot_size)
                    if reduced_sl_qty > 0 and not self._sync_exchange_sl_order(opt_type, strike, reduced_sl_qty, state['current_sl'], current_time, state):
                        return
                    filled_l1, avg_l1 = self._execute_market_buy_with_sweep(symbol, 1 * self.lot_size, exit_fill_price)
                    if filled_l1 == 0:
                        self.add_log(f"🔴 [TARGET EXIT FAILED] {opt_type} {strike} Lot 1 BUY filled 0 qty. Re-syncing SL-L to {sl_qty_2} qty.")
                        record_runtime_anomaly("TARGET_EXIT_FAILED", {"leg": opt_type, "strike": strike})
                        self._sync_exchange_sl_order(opt_type, strike, sl_qty_2, state['current_sl'], current_time, state)
                        self.persist_state()
                        return
                    if avg_l1 > 0:
                        exit_fill_price = avg_l1
                    if filled_l1 < self.lot_size:
                        rem_qty = max(1, sl_qty_2 - filled_l1)
                        state['remaining_qty_override'] = rem_qty
                        state['target'] = 0.0
                        record_runtime_anomaly("TARGET_PARTIAL_FILL", {"leg": opt_type, "strike": strike, "filled": filled_l1, "remaining": rem_qty})
                        self.add_log(f"🚨 [TARGET_PARTIAL_FILL] {opt_type} {strike} exited only {filled_l1}/{self.lot_size} qty; syncing SL-L to exact {rem_qty} qty.")
                        send_telegram_alert(f"🚨 <b>TARGET LOT 1 PARTIAL FILL</b>\n{opt_type} {strike}: Exited {filled_l1}/{self.lot_size} qty @ ₹{exit_fill_price:.2f}\nSL-L synced to remaining {rem_qty} qty.")
                        self._sync_exchange_sl_order(opt_type, strike, rem_qty, state['current_sl'], current_time, state)
                        self.persist_state()
                        return

                if self.mode in ("LIVE", "LIVE_REAL") and state.get('target', 0.0) > 0:
                    self._record_slippage_sample("target_slip_pts", float(exit_fill_price) - float(state['target']))

                pnl, _, _ = self._record_trade_slice(
                    opt_type, strike, 1, state['entry_price'], exit_fill_price,
                    state['day_high'], state['day_high'], "Target (Lot 1)", current_time, state
                )

                state['consec_sl'] = 0
                state['recent_sl_times'] = []
                if getattr(self, 'lock_leg_after_target_win', True):
                    state['target_win_locked'] = True

                state['position'] = 'SHORT_1_LOT'
                state['unrealized'] = (state['entry_price'] - o_price) * self.lot_size
                trailed = get_trailed_sl(state['min_price'], state['day_high'])
                state['current_sl'] = round_to_tick(trailed) if self.mode in ("LIVE", "LIVE_REAL") else trailed

                self._sync_exchange_sl_order(opt_type, strike, 1 * self.lot_size, state['current_sl'], current_time, state)
                self.add_log(f"[TARGET LOT 1] {opt_type} Target reached at {exit_fill_price:.2f} (Realized: +₹{pnl:.2f})")
                send_telegram_alert(f"🎯 <b>TARGET LOT 1 REACHED</b>\n{opt_type} {strike} Exited 1 Lot @ ₹{exit_fill_price:.2f}\nRealized PnL: +₹{pnl:.2f}")
                self.persist_state()

        elif state['position'] == 'SHORT_1_LOT':
            state['min_price'] = min(state['min_price'], o_price)
            trailed = get_trailed_sl(state['min_price'], state['day_high'])
            new_sl = round_to_tick(trailed) if self.mode in ("LIVE", "LIVE_REAL") else trailed
            if new_sl < state['current_sl']:
                state['current_sl'] = new_sl
                if not self._sync_exchange_sl_order(opt_type, strike, 1 * self.lot_size, new_sl, current_time, state):
                    return

            state['unrealized'] = (state['entry_price'] - o_price) * self.lot_size
            if o_price >= state['current_sl']:
                exit_fill_price = self._calc_paper_sl_fill(state, o_price, state['current_sl'])
                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    exit_fill_price = self._close_position_real(symbol, 1 * self.lot_size, state, exit_fill_price, cancel_first=False)
                self._finalize_sl_exit(opt_type, strike, state, exit_fill_price, current_time)

    def _reconcile_peak_x_from_exchange(self, current_time):
        """Every 60s while flat, reconcile Day High X against Zerodha intraday OHLC.high."""
        if self.mode not in ["LIVE", "LIVE_REAL"] or not self.kite:
            return
        now_mono = time.time()
        if now_mono - getattr(self, 'last_peak_reconcile_time', 0.0) < 60.0:
            return
        self.last_peak_reconcile_time = now_mono

        sym_map = {}
        for opt_type in ['PE', 'CE']:
            st = self.strategy_state.get(opt_type, {})
            win_locked = bool(getattr(self, 'lock_leg_after_target_win', True) and st.get('target_win_locked', False))
            if st.get('trend_frozen') or win_locked:
                continue
            if st.get('strike') is not None and st.get('position') is None and st.get('day_high', 0.0) > 0:
                sym = self.get_option_symbol(st['strike'], opt_type, current_time)
                if sym:
                    sym_map[opt_type] = sym
        if not sym_map:
            return
        try:
            quotes = self.kite.quote(list(sym_map.values()))
        except Exception:
            return

        for opt_type, sym in sym_map.items():
            q = quotes.get(sym, {})
            ex_high = float(q.get("ohlc", {}).get("high", 0.0) or 0.0)
            if ex_high <= 0:
                continue
            with self._get_leg_lock(opt_type):
                st = self.strategy_state.get(opt_type, {})
                if st.get('position') is not None:
                    continue
                old_x = st.get('day_high', 0.0)
                if abs(ex_high - old_x) > 0.05:
                    st['day_high'] = ex_high
                    self.add_log(f"🔧 [PEAK HEALED] {opt_type} {st['strike']} Day High X synchronized to exchange OHLC: ₹{old_x:.2f} -> ₹{ex_high:.2f}")

    @staticmethod
    def _extract_depth_top(payload):
        depth = payload.get("depth") if isinstance(payload, dict) else None
        if not isinstance(depth, dict):
            return 0.0, 0.0
        buys, sells = depth.get("buy") or [], depth.get("sell") or []
        bid = float(buys[0].get("price", 0.0) or 0.0) if buys and isinstance(buys[0], dict) else 0.0
        ask = float(sells[0].get("price", 0.0) or 0.0) if sells and isinstance(sells[0], dict) else 0.0
        return bid, ask

    def _start_websocket(self):
        with self.lock:
            return self._start_websocket_locked()

    def _start_websocket_locked(self):
        if not self.kite or self.status not in ("RUNNING", "FEED_DISRUPTED"):
            return
        now_mono = time.time()
        if self.kws is not None:
            if getattr(self, 'websocket_active', False) or (now_mono - getattr(self, '_ws_connecting_since', 0.0)) < 10.0:
                return
        self._teardown_websocket()

        try:
            self.add_log("Starting Zerodha WebSocket connection...")
            from kiteconnect import KiteTicker
            ws = KiteTicker(self.kite.api_key, self.kite.access_token)
            my_gen = self._ws_generation
            self.kws = ws
            self._ws_connecting_since = now_mono
            self._spawned_sockets.append(ws)

            def _is_stale(sock):
                return (my_gen != self._ws_generation) or (self.kws is not sock) or (self.status == "STOPPED")

            def on_ticks(sock, ticks):
                if _is_stale(sock):
                    for fn in ('stop_retry', 'close'):
                        try:
                            if hasattr(sock, fn):
                                getattr(sock, fn)()
                        except Exception:
                            pass
                    return
                t_start = time.monotonic()
                with self.lock:
                    if _is_stale(sock):
                        return
                    self.last_websocket_tick_time = datetime.datetime.now(datetime.timezone.utc)
                    current_time = self.get_current_time()
                    spot_token = self.spot_token
                    tok_map = dict(self.websocket_tokens)
                self._check_lock_duration("on_ticks_meta", t_start)

                for tick in ticks:
                    token = tick.get("instrument_token")
                    ltp = tick.get("last_price")
                    if not token or ltp is None:
                        continue
                    if token == spot_token:
                        self.spot_price = ltp
                        continue
                    mapping = tok_map.get(token)
                    if mapping:
                        opt_type = mapping["opt_type"]
                        with self._get_leg_lock(opt_type):
                            if _is_stale(sock):
                                return
                            state = self.strategy_state[opt_type]
                            state['price'] = ltp
                            bid_p, ask_p = self._extract_depth_top(tick)
                            if bid_p > 0:
                                state['best_bid'] = bid_p
                            if ask_p > 0:
                                state['best_ask'] = ask_p
                            high_val = tick.get("ohlc", {}).get("high", ltp)
                            low_val = tick.get("ohlc", {}).get("low", ltp)
                            if state['position'] is None:
                                state['day_high'] = max(state['day_high'], high_val)
                            self._evaluate_strategy_for_leg(opt_type, ltp, high_val, low_val, current_time)

            def on_connect(sock, response):
                with self.lock:
                    if _is_stale(sock):
                        for fn in ('stop_retry', 'close'):
                            try:
                                if hasattr(sock, fn):
                                    getattr(sock, fn)()
                            except Exception:
                                pass
                        return
                    self.add_log("Zerodha WebSocket connected.")
                    self.websocket_active = True
                    self._ws_connecting_since = 0.0
                    tokens_to_sub = ([self.spot_token] if self.spot_token else []) + list(self.websocket_tokens.keys())
                    if tokens_to_sub:
                        self.add_log(f"Subscribing to WebSocket tokens: {tokens_to_sub}")
                        sock.subscribe(tokens_to_sub)
                        sock.set_mode(sock.MODE_FULL, tokens_to_sub)

            def on_close(sock, code, reason):
                with self.lock:
                    if _is_stale(sock):
                        return
                    self.add_log(f"Zerodha WebSocket disconnected: {code} - {reason}")
                    self.websocket_active = False
                    if isinstance(getattr(self, '_session_telemetry', None), dict):
                        self._session_telemetry['ws_disconnects'] = self._session_telemetry.get('ws_disconnects', 0) + 1

            def on_reconnect(sock, attempts_count):
                if _is_stale(sock):
                    for fn in ('stop_retry', 'close'):
                        try:
                            if hasattr(sock, fn):
                                getattr(sock, fn)()
                        except Exception:
                            pass
                    return
                self.add_log(f"Zerodha WebSocket reconnecting (attempt {attempts_count})...")

            def on_error(sock, code, reason):
                if _is_stale(sock):
                    try:
                        if hasattr(sock, 'stop_retry'):
                            sock.stop_retry()
                    except Exception:
                        pass
                    return
                print(f"Zerodha WebSocket notice: {code} - {reason}")

            def on_order_update(sock, data):
                if _is_stale(sock) or not isinstance(data, dict):
                    return
                order_id = str(data.get("order_id", "") or "")
                if not order_id:
                    return
                status = data.get("status")
                filled_qty = int(data.get("filled_quantity", 0) or 0)
                avg_px = float(data.get("average_price", 0.0) or 0.0)
                current_time = self.get_current_time()
                for opt_type in ('PE', 'CE'):
                    with self._get_leg_lock(opt_type):
                        if _is_stale(sock):
                            return
                        state = self.strategy_state.get(opt_type, {})
                        strike = state.get('strike')
                        if not strike:
                            continue
                        if state.get('entry_order_id') and str(state.get('entry_order_id')) == order_id and state.get('position') is None:
                            snap = {"status": status, "filled_quantity": filled_qty, "average_price": avg_px}
                            self._finalize_real_resting_snap(opt_type, strike, state, snap, state.get('entry_order_price', 0.0), current_time)
                            break
                        if state.get('sl_order_id') and str(state.get('sl_order_id')) == order_id and state.get('position') is not None:
                            req_qty = int(state.get('remaining_qty_override') or (self.lot_size * (2 if state.get('position') == 'SHORT_2_LOTS' else 1)))
                            if status == "COMPLETE" and filled_qty >= req_qty:
                                fill_px = avg_px if avg_px > 0 else state.get('current_sl', 0.0)
                                self.add_log(f"⚡ [WS ORDER UPDATE] Instant exchange SL fill for {opt_type} {strike} @ ₹{fill_px:.2f}.")
                                self._finalize_sl_exit(opt_type, strike, state, fill_px, current_time)
                            break

            ws.on_ticks = on_ticks
            ws.on_connect = on_connect
            ws.on_close = on_close
            ws.on_reconnect = on_reconnect
            ws.on_error = on_error
            ws.on_order_update = on_order_update
            ws.connect(threaded=True)
        except Exception as e:
            self.add_log(f"Failed to start WebSocket: {e}")
            self.websocket_active = False
            self._ws_connecting_since = 0.0

    def _resolve_and_subscribe_tokens(self, current_time):
        if not self.kite or self.status not in ("RUNNING", "FEED_DISRUPTED"):
            return
        pe_strike = self.strategy_state['PE']['strike']
        ce_strike = self.strategy_state['CE']['strike']
        symbols = ["NSE:NIFTY 50"]
        pe_symbol = self.get_option_symbol(pe_strike, 'PE', current_time) if pe_strike else None
        ce_symbol = self.get_option_symbol(ce_strike, 'CE', current_time) if ce_strike else None
        if pe_symbol:
            symbols.append(pe_symbol)
        if ce_symbol:
            symbols.append(ce_symbol)

        try:
            quotes = self.kite.quote(symbols)
            with self.lock:
                self.spot_token = quotes.get("NSE:NIFTY 50", {}).get("instrument_token")
                self.websocket_tokens = {}
                pe_tok = quotes.get(pe_symbol, {}).get("instrument_token") if pe_symbol else None
                ce_tok = quotes.get(ce_symbol, {}).get("instrument_token") if ce_symbol else None
                if pe_tok:
                    self.websocket_tokens[pe_tok] = {"opt_type": "PE", "symbol": pe_symbol}
                if ce_tok:
                    self.websocket_tokens[ce_tok] = {"opt_type": "CE", "symbol": ce_symbol}
                self.add_log(f"Resolved tokens for WebSocket: Spot={self.spot_token} | PE={pe_strike} ({pe_symbol} -> {pe_tok}) | CE={ce_strike} ({ce_symbol} -> {ce_tok})")
                if not self.websocket_tokens:
                    self.add_log(f"⚠️ Warning: No option tokens resolved for WebSocket. PE={pe_symbol}, CE={ce_symbol}")
                if self.kws and self.kws.is_connected():
                    tokens_to_sub = ([self.spot_token] if self.spot_token else []) + list(self.websocket_tokens.keys())
                    if tokens_to_sub:
                        self.kws.subscribe(tokens_to_sub)
                        self.kws.set_mode(self.kws.MODE_FULL, tokens_to_sub)
                else:
                    self._start_websocket_locked()
        except Exception as e:
            self.add_log(f"Error resolving tokens for WebSocket: {e}")

    def _run_loop(self, session_id):
        if self.mode in ["LIVE", "LIVE_REAL"]:
            if getattr(self, 'kite_configured', False) and self.kite is None:
                try:
                    self.add_log("Initializing Zerodha Kite client for synchronization...")
                    self.kite = self.get_kite_client()
                except Exception as e:
                    self.add_log(f"Zerodha initialization failed on startup: {e}. Will fallback to other sources.")
                    self.kite = None

            current_time = self.get_current_time()
            if current_time.weekday() < 5 and current_time.time() >= datetime.time(9, 15):
                self._sync_session(current_time)

        tick_interval = 5.0 if self.mode == "MOCK" else 15.0

        while self.status in ["RUNNING", "FEED_DISRUPTED", "AWAITING_TOKEN"] and session_id == self.session_id:
            try:
                current_time = self.get_current_time()
                t_time = current_time.time()
                spot = 0.0
                expiry_date_str = ""
                expiry_date = None
                is_market_open = True

                if self.mode in ["LIVE", "LIVE_REAL"]:
                    is_trading_day, day_reason = get_market_day_status(current_time)
                    if not is_trading_day:
                        self.add_log(f"Market is closed today ({day_reason}). Stopping session.")
                        self.broadcast({"event": "market_status", "status": f"CLOSED ({day_reason})", "reason": day_reason})
                        self._stop_internal()
                        break
                    if t_time >= datetime.time(15, 30):
                        self.add_log("Market has closed for the day (15:30 IST). Session completed.")
                        self.broadcast({"event": "market_status", "status": "CLOSED"})
                        self._stop_internal()
                        break
                    if t_time < datetime.time(9, 8):
                        is_market_open = False

                if not is_market_open:
                    self.add_log("Market is currently CLOSED. Waiting for market open...")
                    self.broadcast({"event": "market_status", "status": "CLOSED"})
                    time.sleep(30.0)
                    continue

                pe_price = ce_price = pe_high = ce_high = pe_low = ce_low = 0.0
                tick_feed = "NONE"

                if self.mode == "MOCK":
                    change_pct = random.normalvariate(0.0, 0.0004)
                    self.spot_price = self.spot_price * (1.0 + change_pct)
                    spot = self.spot_price
                    expiry_date_str = "Current Weekly Expiry"
                    tick_feed = "MOCK"
                else:
                    expiry_date = self.get_nearest_nifty_expiry(current_time)
                    expiry_date_str = expiry_date.strftime("%d-%b-%Y")
                    pe_strike = self.strategy_state['PE']['strike']
                    ce_strike = self.strategy_state['CE']['strike']

                    if self.kite is None:
                        try:
                            self.kite = self.get_kite_client()
                        except Exception:
                            self.kite = None

                    if self.kite is None:
                        tick_feed = "AWAITING_TOKEN"
                        self.status = "AWAITING_TOKEN"
                        if self.feed_source != "AWAITING_TOKEN":
                            self.feed_source = "AWAITING_TOKEN"
                            self.broadcast({"event": "status", "status": "AWAITING_TOKEN", "feed_source": "AWAITING_TOKEN", "log": "Waiting for Oracle VPS to push daily Zerodha token..."})
                        time.sleep(3)
                        continue

                    symbols_to_fetch = ["NSE:NIFTY 50"]
                    pe_symbol = self.get_option_symbol(pe_strike, 'PE', current_time) if pe_strike else None
                    ce_symbol = self.get_option_symbol(ce_strike, 'CE', current_time) if ce_strike else None
                    if pe_symbol:
                        symbols_to_fetch.append(pe_symbol)
                    if ce_symbol:
                        symbols_to_fetch.append(ce_symbol)

                    try:
                        quotes = self.kite.quote(symbols_to_fetch)
                        self.disruption_counter = 0
                        self.zerodha_consecutive_errors = 0
                        was_awaiting_tok = (self.status == "AWAITING_TOKEN")
                        if self.feed_disrupted or was_awaiting_tok:
                            self.feed_disrupted = False
                            self.status = "RUNNING"
                            self.add_log("Zerodha live feed connected.")
                            if (was_awaiting_tok and self.mode in ["LIVE", "LIVE_REAL"]
                                    and t_time >= datetime.time(9, 31)
                                    and self.strategy_state['PE']['strike'] is None
                                    and self.strategy_state['CE']['strike'] is None):
                                self._sync_session(current_time)

                        spot_val = quotes.get("NSE:NIFTY 50", {}).get("last_price")
                        if spot_val:
                            spot = float(spot_val)
                            self.spot_price = spot
                        else:
                            spot = self.spot_price if self.spot_price > 0 else 24000.0

                        if pe_symbol and pe_symbol in quotes:
                            pe_quote = quotes[pe_symbol]
                            pe_price = pe_quote.get("last_price", 0.0)
                            pe_high = pe_quote.get("ohlc", {}).get("high", pe_price)
                            pe_low = pe_quote.get("ohlc", {}).get("low", pe_price)
                            bid_p, ask_p = self._extract_depth_top(pe_quote)
                            if bid_p > 0:
                                self.strategy_state['PE']['best_bid'] = bid_p
                            if ask_p > 0:
                                self.strategy_state['PE']['best_ask'] = ask_p
                        if ce_symbol and ce_symbol in quotes:
                            ce_quote = quotes[ce_symbol]
                            ce_price = ce_quote.get("last_price", 0.0)
                            bid_c, ask_c = self._extract_depth_top(ce_quote)
                            if bid_c > 0:
                                self.strategy_state['CE']['best_bid'] = bid_c
                            if ask_c > 0:
                                self.strategy_state['CE']['best_ask'] = ask_c
                            ce_high = ce_quote.get("ohlc", {}).get("high", ce_price)
                            ce_low = ce_quote.get("ohlc", {}).get("low", ce_price)
                        tick_feed = "ZERODHA"
                    except Exception as e:
                        err_msg = str(e)
                        self.zerodha_consecutive_errors = getattr(self, 'zerodha_consecutive_errors', 0) + 1
                        if "403" in err_msg or "token" in err_msg.lower() or "Forbidden" in err_msg:
                            self.kite = None
                            self.add_log(f"Zerodha session expired ({err_msg}). Waiting for Oracle VPS token refresh...")
                            time.sleep(2)
                            continue
                        if self.zerodha_consecutive_errors >= 2:
                            self.add_log(f"Zerodha network lag ({err_msg}). Retrying next tick...")
                        self.disruption_counter = getattr(self, 'disruption_counter', 0) + 1
                        if self.disruption_counter >= 5 and not self.feed_disrupted:
                            self.feed_disrupted = True
                            self.status = "FEED_DISRUPTED"
                            self.add_log("🟡 Zerodha live feed disrupted (ERROR). Awaiting reconnect...")
                            self.broadcast({"event": "status", "status": "FEED_DISRUPTED", "feed_source": self.feed_source, "log": "Feed disrupted (ERROR)."})
                        time.sleep(1)
                        continue

                    if self.feed_source != tick_feed:
                        self.feed_source = tick_feed
                        self.add_log(f"Feed switched to: {tick_feed}")
                        self.broadcast({"event": "status", "status": self.status, "feed_source": self.feed_source, "log": f"Active Feed Source: {self.feed_source}"})

                t_years = get_time_to_expiry_years(current_time, expiry_date)
                modes = [m for m in ('PE', 'CE') if self.strategy_type in (f'{m}_SELL', 'BOTH')]

                if t_time >= datetime.time(9, 30) and self.strategy_state['PE']['strike'] is None:
                    pe_strike = round_to_nearest_strike(spot + self.strike_offset_pe)
                    ce_strike = round_to_nearest_strike(spot + self.strike_offset_ce)
                    init_quotes = {}
                    if self.mode in ["LIVE", "LIVE_REAL"] and self.kite is not None:
                        try:
                            init_pe_sym = self.get_option_symbol(pe_strike, 'PE', current_time)
                            init_ce_sym = self.get_option_symbol(ce_strike, 'CE', current_time)
                            init_syms = [s for s in (init_pe_sym, init_ce_sym) if s]
                            if init_syms:
                                init_quotes = self.kite.quote(init_syms) or {}
                        except Exception as iq_err:
                            self.add_log(f"⚠️ Notice fetching 09:30 option quotes: {iq_err}")
                            init_pe_sym = init_ce_sym = None
                    else:
                        init_pe_sym = init_ce_sym = None
                    for opt_type in ['PE', 'CE']:
                        st = self.strategy_state[opt_type]
                        st['strike'] = pe_strike if opt_type == 'PE' else ce_strike
                        q_sym = init_pe_sym if opt_type == 'PE' else init_ce_sym
                        qd = init_quotes.get(q_sym, {}) if q_sym else {}
                        if qd:
                            o_p = float(qd.get("last_price", 0.0) or 0.0)
                            o_h = float(qd.get("ohlc", {}).get("high", o_p) or o_p)
                            b_i, a_i = self._extract_depth_top(qd)
                            if b_i > 0:
                                st['best_bid'] = b_i
                            if a_i > 0:
                                st['best_ask'] = a_i
                            if opt_type == 'PE':
                                pe_price, pe_high = o_p, o_h
                            else:
                                ce_price, ce_high = o_p, o_h
                        else:
                            o_p = (pe_price if opt_type == 'PE' else ce_price) if self.mode in ["LIVE", "LIVE_REAL"] else black_scholes(spot, st['strike'], t_years, self.r, self.iv, opt_type)
                            o_h = (pe_high if opt_type == 'PE' else ce_high) if self.mode in ["LIVE", "LIVE_REAL"] else o_p
                        if o_p > 0:
                            st['price'] = o_p
                            st['day_high'] = max(st['day_high'], o_h)
                            if st.get('open_premium', 0.0) <= 0:
                                st['open_premium'] = o_p
                            target_e = round_to_tick(st['day_high'] * (1.0 - self.entry_discount)) if self.mode in ("LIVE", "LIVE_REAL") else st['day_high'] * (1.0 - self.entry_discount)
                            grace_lo = st['day_high'] * (1.0 - (self.entry_discount + 0.05))
                            st['above_entry_threshold'] = True if grace_lo <= o_p <= target_e else (o_p > target_e)
                    self.add_log(f"Strikes Selected at 09:30 AM (Spot {spot:.2f}): PE {pe_strike} (X: {self.strategy_state['PE']['day_high']:.2f}) | CE {ce_strike} (X: {self.strategy_state['CE']['day_high']:.2f})")
                    self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                    if self.mode in ["LIVE", "LIVE_REAL"]:
                        self._resolve_and_subscribe_tokens(current_time)

                if self.strategy_state['PE']['strike'] is not None or self.strategy_state['CE']['strike'] is not None:
                    if datetime.time(9, 30) <= t_time < datetime.time(15, 15):
                        self._reconcile_peak_x_from_exchange(current_time)
                        self._sync_active_sl_orders(current_time)
                    elif self.mode in ["LIVE", "LIVE_REAL"] and t_time >= datetime.time(15, 25):
                        self._run_eod_self_audit(current_time)

                    if self.mode in ["LIVE", "LIVE_REAL"] and self.websocket_active and self.last_websocket_tick_time:
                        elapsed = (datetime.datetime.now(datetime.timezone.utc) - self.last_websocket_tick_time).total_seconds()
                        if elapsed > 45.0:
                            self.add_log(f"⚠️ WebSocket heartbeat timeout! No ticks received for {elapsed:.1f}s. Reconnecting...")
                            self._teardown_websocket()
                            self._start_websocket()

                    if not self.websocket_active:
                        if self.mode in ["LIVE", "LIVE_REAL"]:
                            if tick_feed == "ZERODHA":
                                for opt_type in modes:
                                    with self._get_leg_lock(opt_type):
                                        state = self.strategy_state[opt_type]
                                        o_price = pe_price if opt_type == 'PE' else ce_price
                                        o_high = pe_high if opt_type == 'PE' else ce_high
                                        o_low = pe_low if opt_type == 'PE' else ce_low
                                        if state['position'] is None:
                                            state['day_high'] = max(state['day_high'], o_high)
                                        state['price'] = o_price
                                        self._evaluate_strategy_for_leg(opt_type, o_price, o_high, o_low, current_time)
                            else:
                                self.add_log("⚠️ Feed disconnected from Zerodha. Skipping tick evaluation to prevent false trades...")
                        else:
                            for opt_type in modes:
                                with self._get_leg_lock(opt_type):
                                    state = self.strategy_state[opt_type]
                                    o_price = black_scholes(spot, state['strike'], t_years, self.r, self.iv, opt_type)
                                    if state['position'] is None and o_price > state['day_high']:
                                        state['day_high'] = o_price
                                    state['price'] = o_price
                                    self._evaluate_strategy_for_leg(opt_type, o_price, o_price, o_price, current_time)

                total_unrealized = sum(self.strategy_state[k]['unrealized'] for k in modes)
                limit_pct = getattr(self, 'daily_loss_limit_pct', 0.06)
                max_daily_loss = self.capital * limit_pct
                net_realized = self.realized_pnl - getattr(self, 'realized_charges', 0.0)
                display_realized = net_realized if self.mode in ("LIVE", "LIVE_REAL") else self.realized_pnl
                current_daily_pnl = display_realized + total_unrealized
                if current_daily_pnl <= -max_daily_loss and not getattr(self, 'circuit_breaker_tripped', False):
                    self.circuit_breaker_tripped = True
                    self.add_log(f"🚨 {limit_pct*100:.1f}% DAILY DRAWDOWN CIRCUIT BREAKER TRIPPED! Current PnL: ₹{current_daily_pnl:.2f} (Limit: -₹{max_daily_loss:.2f})")
                    send_telegram_alert(f"🚨 <b>{limit_pct*100:.1f}% CIRCUIT BREAKER TRIPPED</b>\nCurrent PnL: ₹{current_daily_pnl:.2f}\nExecuting Emergency Market Square-Off...")
                    self.panic_square_off(f"{limit_pct*100:.1f}% Daily Drawdown Limit")

                pe_packet, ce_packet = self.strategy_state['PE'], self.strategy_state['CE']
                broker_margins = self.get_live_broker_margins()
                live_cap = self.capital
                broker_utilised = 0.0
                has_live_broker_eq = False
                if self.mode == "LIVE_REAL" and broker_margins:
                    free_cash = broker_margins.get("available", 0.0)
                    broker_utilised = broker_margins.get("utilised", 0.0)
                    if free_cash > 0.0 or broker_utilised > 0.0:
                        live_cap = free_cash + broker_utilised
                        has_live_broker_eq = True

                account_balance = round(live_cap, 2) if has_live_broker_eq else round(self.capital + display_realized + total_unrealized, 2)
                margin_required, margin_safe = self.calculate_margins(current_time)
                tick_packet = {
                    "event": "tick",
                    "datetime": current_time.strftime('%Y-%m-%d %H:%M:%S'),
                    "spot": round(spot, 2),
                    "expiry": expiry_date_str,
                    "market_status": "OPEN" if is_market_open else "CLOSED",
                    "mode": self.mode,
                    "account": {
                        "balance": account_balance,
                        "realized_pnl": round(self.realized_pnl, 2),
                        "charges": round(getattr(self, 'realized_charges', 0.0), 2),
                        "net_realized_pnl": round(net_realized, 2),
                        "unrealized_pnl": round(total_unrealized, 2),
                        "capital": live_cap,
                    },
                    "margin": {"required": margin_required, "safe": margin_safe, "utilised": broker_utilised},
                    "margin_info": self.get_margin_metrics(),
                    "pe": {
                        "strike": pe_packet['strike'], "price": round(pe_packet['price'], 2),
                        "day_high": round(pe_packet['day_high'], 2), "position": str(pe_packet['position']),
                        "entry_price": round(pe_packet['entry_price'], 2), "sl": round(pe_packet['current_sl'], 2),
                        "target": round(pe_packet['target'], 2), "reentries": pe_packet['entry_count'],
                        "entry_time": pe_packet.get('entry_time'), "unrealized": round(pe_packet.get('unrealized', 0.0), 2),
                    } if pe_packet['strike'] else {},
                    "ce": {
                        "strike": ce_packet['strike'], "price": round(ce_packet['price'], 2),
                        "day_high": round(ce_packet['day_high'], 2), "position": str(ce_packet['position']),
                        "entry_price": round(ce_packet['entry_price'], 2), "sl": round(ce_packet['current_sl'], 2),
                        "target": round(ce_packet['target'], 2), "reentries": ce_packet['entry_count'],
                        "entry_time": ce_packet.get('entry_time'), "unrealized": round(ce_packet.get('unrealized', 0.0), 2),
                    } if ce_packet['strike'] else {},
                    "inception": get_inception_summary(total_unrealized),
                }
                self.broadcast(tick_packet)
                self.last_tick_time = datetime.datetime.now(datetime.timezone.utc)
                self._loop_error_count = 0
                self.persist_state()

                if self.mode == "MOCK" and self.simulated_dt is not None:
                    self.simulated_dt += datetime.timedelta(seconds=30)

            except Exception as e:
                import traceback
                print(f"Error in Live Feed loop: {e}")
                traceback.print_exc()
                self.add_log(f"System Error: {str(e)}")
                self._loop_error_count += 1
                if self._loop_error_count >= 5:
                    self.add_log(f"🔴 CRITICAL: Loop has failed {self._loop_error_count} times in a row. Triggering service restart...")
                    self.broadcast({"event": "status", "status": "CRITICAL", "log": f"🔴 CRITICAL: {self._loop_error_count} consecutive errors. Service restarting..."})
                    time.sleep(2)
                    raise
            time.sleep(tick_interval)

    def _run_eod_self_audit(self, current_time):
        """Run once daily (>= 15:25 IST): verify broker positions, record telemetry, and archive/upload ledgers."""
        today_str = current_time.strftime('%Y-%m-%d')
        if getattr(self, 'eod_audit_date', None) == today_str:
            return
        self.eod_audit_date = today_str
        try:
            trades = load_live_trades()
            today_tr = [t for t in trades if t.get('date') == today_str]
            g_day = sum(float(t.get('pnl', 0.0)) for t in today_tr)
            c_day = sum(float(t.get('charges', 0.0)) for t in today_tr)
            n_day = g_day - c_day
            ce_day = sum(float(t.get('net_pnl', float(t.get('pnl', 0.0)) - float(t.get('charges', 0.0)))) for t in today_tr if t.get('type') == 'CE')
            pe_day = sum(float(t.get('net_pnl', float(t.get('pnl', 0.0)) - float(t.get('charges', 0.0)))) for t in today_tr if t.get('type') == 'PE')

            recent_dates = sorted({t.get('date') for t in trades if t.get('date')})[-10:]
            r_tr = [t for t in trades if t.get('date') in recent_dates]
            r_ce = sum(float(t.get('pnl', 0.0)) - float(t.get('charges', 0.0)) for t in r_tr if t.get('type') == 'CE')
            r_pe = sum(float(t.get('pnl', 0.0)) - float(t.get('charges', 0.0)) for t in r_tr if t.get('type') == 'PE')

            broker_verified = False
            open_bot_qty = 0
            if self.mode == "LIVE_REAL" and self.kite:
                try:
                    pos_data = self.kite.positions() or {}
                    bot_syms = {}
                    for leg_k in ('PE', 'CE'):
                        k_strike = (self.strategy_state.get(leg_k) or {}).get('strike')
                        if k_strike:
                            bot_syms[self.get_option_symbol(k_strike, leg_k, current_time).split(':')[-1]] = leg_k
                    other_open = []
                    for p in pos_data.get("net", []):
                        tsym = str(p.get("tradingsymbol", "") or "")
                        nq = int(p.get("quantity", 0) or 0)
                        if str(p.get("exchange", "")).upper() != "NFO" or nq == 0:
                            continue
                        if tsym in bot_syms:
                            open_bot_qty += abs(nq)
                            self.add_log(f"🚨 [EOD_BROKER_MISMATCH] Bot leg {tsym} still has net qty {nq} on Zerodha at EOD!")
                            record_runtime_anomaly("EOD_BROKER_POSITION_OPEN", {"symbol": tsym, "net_qty": nq})
                            if nq < 0:
                                filled_eod, eod_px = self._execute_market_buy_with_sweep(f"NFO:{tsym}", abs(nq), 0.0)
                                self.add_log(f"⚡ [EOD_SELF_HEAL] Auto-bought {filled_eod}/{abs(nq)} {tsym} @ ₹{eod_px:.2f} to flatten EOD orphan short.")
                                record_runtime_anomaly("EOD_ORPHAN_SHORT_SELF_HEALED", {"symbol": tsym, "target_qty": abs(nq), "filled": filled_eod, "avg_px": eod_px})
                                send_telegram_alert(f"🚨 <b>EOD ORPHAN SHORT AUTO-CLOSED</b>\nSymbol: <code>{tsym}</code>\nClosed: {filled_eod}/{abs(nq)} @ ₹{eod_px:.2f}")
                            else:
                                send_telegram_alert(f"🚨 <b>EOD BROKER MISMATCH</b>\nBot symbol <code>{tsym}</code> has net qty {nq} on Zerodha!")
                        elif tsym.startswith("NIFTY"):
                            other_open.append({"symbol": tsym, "qty": nq})
                    if other_open:
                        self.add_log(f"ℹ️ [EOD BROKER CHECK] Non-bot NIFTY positions left untouched: {other_open}")
                    broker_verified = True
                except Exception as be:
                    self.add_log(f"⚠️ [EOD BROKER CHECK FAILED] {be}")
                    record_runtime_anomaly("EOD_BROKER_CHECK_FAILED", {"error": str(be)})

            tel = getattr(self, '_session_telemetry', None) or {}
            e_sl = tel.get("entry_slip_pts") or []
            s_sl = tel.get("sl_slip_pts") or []
            t_sl = tel.get("target_slip_pts") or []
            ws_disc = int(tel.get("ws_disconnects", 0) or 0)
            wd_heals = int(tel.get("watchdog_heals", 0) or 0)
            sl_h = int(tel.get("sl_heals", 0) or 0)
            health_score = max(0, 100 - (5 * ws_disc) - (10 * wd_heals) - (15 * sl_h))
            slippage_stats = {
                "avg_entry_slip_pts": round(sum(e_sl) / len(e_sl), 2) if e_sl else 0.0,
                "avg_sl_slip_pts": round(sum(s_sl) / len(s_sl), 2) if s_sl else 0.0,
                "avg_target_slip_pts": round(sum(t_sl) / len(t_sl), 2) if t_sl else 0.0,
                "samples": len(e_sl) + len(s_sl) + len(t_sl),
            }

            kb = load_symbol_knowledge()
            hist = kb.setdefault("daily_telemetry", [])
            hist = [h for h in hist if h.get("date") != today_str]
            entry_rec = {
                "date": today_str, "mode": self.mode, "trades": len(today_tr),
                "gross_pnl": round(g_day, 2), "charges": round(c_day, 2), "net_pnl": round(n_day, 2),
                "ce_net": round(ce_day, 2), "pe_net": round(pe_day, 2),
                "rolling10_ce_net": round(r_ce, 2), "rolling10_pe_net": round(r_pe, 2),
                "health_score": health_score,
                "slippage_stats": slippage_stats,
            }
            if self.mode == "LIVE_REAL":
                entry_rec["broker_verified"] = broker_verified
                entry_rec["open_bot_qty"] = open_bot_qty
            hist.append(entry_rec)
            kb["daily_telemetry"] = hist[-60:]
            save_symbol_knowledge(kb)

            # Rotate local _backups (30 days) & upload sanitized EOD archive via Telegram sendDocument
            backup_dir = os.path.join(os.path.dirname(TRADES_PATH), '_backups')
            zip_path = create_ledger_backup_zip(
                backup_dir, today_str,
                [TRADES_PATH, SYMBOL_KNOWLEDGE_PATH, LIVE_STATE_PATH],
                sanitized_config=load_strategy_config(),
            )
            if zip_path:
                send_telegram_document_async(zip_path, caption=f"Theta Gang 2 EOD Ledger Backup ({today_str}) | Net: ₹{n_day:+.2f}")

            msg = (f"📊 [EOD SELF-AUDIT {today_str}] {len(today_tr)} slices | Gross ₹{g_day:+.2f} | "
                   f"Charges ₹{c_day:.2f} | Net ₹{n_day:+.2f} (CE ₹{ce_day:+.2f} / PE ₹{pe_day:+.2f}) | "
                   f"10D Rolling CE ₹{r_ce:+.2f} / PE ₹{r_pe:+.2f} | Health {health_score}/100")
            self.add_log(msg)
            send_telegram_alert(
                f"📊 <b>EOD SELF-AUDIT ({today_str})</b>\n"
                f"Mode: {self.mode} | Slices: {len(today_tr)} | Health: {health_score}/100\n"
                f"Gross: ₹{g_day:+.2f} | Charges: ₹{c_day:.2f} | <b>Net: ₹{n_day:+.2f}</b>\n"
                f"10-Day Rolling Net: CE ₹{r_ce:+.2f} | PE ₹{r_pe:+.2f}"
            )
        except Exception as e:
            self.add_log(f"⚠️ EOD Self-Audit error: {e}")


live_manager = LiveManager()
autopilot_scheduler = AutoPilotScheduler(live_manager)
