import time
import threading
import queue
import datetime
import yfinance as yf
import pandas as pd
import pytz
import random
import os
import json
from engine import round_to_nearest_strike, get_time_to_expiry_years, black_scholes, get_trailed_sl
try:
    from nse_holidays import is_trading_holiday, get_holiday_name, get_market_day_status, is_market_hours_now
except ImportError:
    from live_bot.nse_holidays import is_trading_holiday, get_holiday_name, get_market_day_status, is_market_hours_now

CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'config.json')
TRADES_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_trades.json')
LIVE_STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_state.json')
SYMBOL_KNOWLEDGE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'symbol_knowledge.json')

def round_to_tick(price, tick_size=0.05):
    """Round price to the nearest NSE option tick size (₹0.05)."""
    if price is None or price <= 0:
        return 0.0
    return round(round(float(price) / tick_size) * tick_size, 2)

def calculate_zerodha_option_charges(entry_price, exit_price, qty, include_entry_brokerage=True):
    """Compute exact Zerodha NSE Options short-sell statutory charges + brokerage."""
    if qty <= 0 or entry_price <= 0 or exit_price < 0:
        return 0.0
    sell_val = float(entry_price) * float(qty)
    buy_val = float(exit_price) * float(qty)
    turnover = sell_val + buy_val
    brokerage = 20.0 * (2 if include_entry_brokerage else 1)
    stt = 0.001 * sell_val              # 0.10% STT on sell side (options)
    exchange_txn = 0.0003503 * turnover # NSE options transaction charge
    ipft = 0.000005 * turnover          # NSE IPFT
    sebi = 0.000001 * turnover          # SEBI turnover fee
    stamp = 0.00003 * buy_val           # Stamp duty 0.003% on buy side
    gst = 0.18 * (brokerage + exchange_txn + ipft + sebi)
    return round(brokerage + stt + exchange_txn + ipft + sebi + stamp + gst, 2)

def load_symbol_knowledge():
    if not os.path.exists(SYMBOL_KNOWLEDGE_PATH):
        return {"expiries": {}, "anomalies": []}
    try:
        with open(SYMBOL_KNOWLEDGE_PATH, 'r') as f:
            content = f.read().strip()
            if not content:
                return {"expiries": {}, "anomalies": []}
            return json.loads(content)
    except Exception as e:
        print(f"Error loading symbol_knowledge.json: {e}")
        return {"expiries": {}, "anomalies": []}

def save_symbol_knowledge(knowledge_data):
    try:
        os.makedirs(os.path.dirname(SYMBOL_KNOWLEDGE_PATH), exist_ok=True)
        temp_path = f"{SYMBOL_KNOWLEDGE_PATH}.tmp.{os.getpid()}"
        with open(temp_path, 'w') as f:
            json.dump(knowledge_data, f, indent=2)
        os.replace(temp_path, SYMBOL_KNOWLEDGE_PATH)
        return True
    except Exception as e:
        print(f"Error saving symbol_knowledge.json: {e}")
        return False

def record_runtime_anomaly(category, details=None):
    """Persist runtime state/feed anomalies into symbol_knowledge.json for autonomous learning."""
    try:
        data = load_symbol_knowledge()
        if "anomalies" not in data:
            data["anomalies"] = []
        now_iso = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).isoformat()
        if category == "LOG_FLOOD_THROTTLED" and isinstance(details, dict):
            tag = details.get("tag")
            hour_prefix = now_iso[:13]
            if any(a.get("category") == category and a.get("tag") == tag and str(a.get("timestamp", "")).startswith(hour_prefix) for a in data["anomalies"]):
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
    if not os.path.exists(LIVE_STATE_PATH):
        return None
    try:
        with open(LIVE_STATE_PATH, 'r') as f:
            content = f.read().strip()
            if not content:
                return None
            return json.loads(content)
    except Exception as e:
        print(f"Error loading live_state.json: {e}")
        return None

def save_live_state(state_data):
    try:
        os.makedirs(os.path.dirname(LIVE_STATE_PATH), exist_ok=True)
        temp_path = f"{LIVE_STATE_PATH}.tmp.{os.getpid()}.{threading.get_ident()}"
        def sanitize(obj):
            if isinstance(obj, dict):
                return {k: sanitize(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [sanitize(v) for v in obj]
            elif isinstance(obj, (datetime.datetime, datetime.date)):
                return obj.isoformat()
            elif isinstance(obj, float) and (obj == float('inf') or obj == float('-inf')):
                return 999999.0
            return obj

        clean_data = sanitize(state_data)
        with open(temp_path, 'w') as f:
            json.dump(clean_data, f, indent=2)
        os.replace(temp_path, LIVE_STATE_PATH)
        return True
    except Exception as e:
        print(f"Error saving live_state.json: {e}")
        return False


def load_env_file():
    env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env')
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#') and '=' in line:
                        k, v = line.split('=', 1)
                        k, v = k.strip(), v.strip()
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception as e:
            print(f"Error loading .env file: {e}")

load_env_file()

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
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r') as f:
                config.update(json.load(f))
        except Exception as e:
            print(f"Error loading config.json: {e}")
            
    # Inject credentials from environment variables
    config['kite_api_key'] = os.environ.get('KITE_API_KEY', config.get('kite_api_key', ''))
    config['kite_api_secret'] = os.environ.get('KITE_API_SECRET', config.get('kite_api_secret', ''))
    config['kite_user_id'] = os.environ.get('KITE_USER_ID', config.get('kite_user_id', ''))
    config['kite_password'] = os.environ.get('KITE_PASSWORD', config.get('kite_password', ''))
    config['kite_totp_secret'] = os.environ.get('KITE_TOTP_SECRET', config.get('kite_totp_secret', ''))
    return config

def save_strategy_config(config_data):
    try:
        cred_mapping = {
            'kite_api_key': 'KITE_API_KEY',
            'kite_api_secret': 'KITE_API_SECRET',
            'kite_user_id': 'KITE_USER_ID',
            'kite_password': 'KITE_PASSWORD',
            'kite_totp_secret': 'KITE_TOTP_SECRET'
        }
        clean_config = config_data.copy()
        env_updates = {}
        for ckey, env_var in cred_mapping.items():
            if ckey in clean_config:
                val = clean_config.pop(ckey)
                if val and str(val) != "********":
                    os.environ[env_var] = str(val)
                    env_updates[env_var] = str(val)

        with open(CONFIG_PATH, 'w') as f:
            json.dump(clean_config, f, indent=2)

        env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env')
        if os.path.exists(env_path) and env_updates:
            lines = []
            with open(env_path, 'r') as f:
                lines = f.readlines()
            new_lines = []
            updated_keys = set()
            for line in lines:
                stripped = line.strip()
                if stripped and not stripped.startswith('#') and '=' in stripped:
                    k, _ = stripped.split('=', 1)
                    k = k.strip()
                    if k in env_updates:
                        new_lines.append(f"{k}={env_updates[k]}\n")
                        updated_keys.add(k)
                        continue
                new_lines.append(line)
            for k, v in env_updates.items():
                if k not in updated_keys:
                    new_lines.append(f"{k}={v}\n")
            with open(env_path, 'w') as f:
                f.writelines(new_lines)
                
        return True
    except Exception as e:
        print(f"Error saving config.json: {e}")
        return False

def load_live_trades():
    if not os.path.exists(TRADES_PATH):
        return []
    try:
        with open(TRADES_PATH, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"Error loading live_trades.json: {e}")
        return []

def save_live_trade(trade):
    try:
        trades = load_live_trades()
        trades.append(trade)
        os.makedirs(os.path.dirname(TRADES_PATH), exist_ok=True)
        temp_path = f"{TRADES_PATH}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(temp_path, 'w') as f:
            json.dump(trades, f, indent=2)
        os.replace(temp_path, TRADES_PATH)
        return True
    except Exception as e:
        print(f"Error saving trade to live_trades.json: {e}")
        return False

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
            "start_date": "N/A"
        }
    
    realized_pnl = sum(float(t.get('pnl', 0.0)) for t in trades)
    total_charges = sum(float(t.get('charges', 0.0)) for t in trades)
    net_realized_pnl = realized_pnl - total_charges
    total_pnl = realized_pnl + float(unrealized_pnl)
    net_total_pnl = net_realized_pnl + float(unrealized_pnl)
    total_trades = len(trades)
    winning_trades = [t for t in trades if float(t.get('pnl', 0.0)) > 0]
    losing_trades = [t for t in trades if float(t.get('pnl', 0.0)) < 0]
    
    win_count = len(winning_trades)
    lose_count = len(losing_trades)
    win_rate = (win_count / total_trades * 100.0) if total_trades > 0 else 0.0
    
    gross_profit = sum(float(t.get('pnl', 0.0)) for t in winning_trades)
    gross_loss = abs(sum(float(t.get('pnl', 0.0)) for t in losing_trades))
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
        "start_date": start_date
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
            payload = {"chat_id": chat_id, "text": message, "parse_mode": "HTML"}
            requests.post(url, json=payload, timeout=5)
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


class LiveManager:
    """
    Manager for the Live Trading Console.
    Runs a background loop to track market data (via Yahoo Finance spot feed or mock simulator),
    evaluates the options trading strategy rules in real-time, and streams updates to clients.
    """
    def __init__(self):
        self.status = "STOPPED"  # RUNNING, STOPPED, FEED_DISRUPTED
        self.mode = "MOCK"       # LIVE, MOCK
        self.symbol = "^NSEI"    # Nifty 50 ticker
        
        self.thread = None
        self.lock = threading.Lock()
        self.clients = []       # Active SSE client queues
        
        # State variables
        self.capital = 500000.0
        self.realized_pnl = 0.0
        self.realized_charges = 0.0
        self.active_trades = []
        
        # Strategy parameters
        self.strategy_type = "BOTH"  # BOTH, PE_SELL, CE_SELL
        self.strike_offset_pe = 100
        self.strike_offset_ce = -100
        self.entry_discount = 0.10
        self.lot_1_target_pct = 0.40
        self.max_reentries = 5
        self.lot_size = 65
        self.iv = 0.15
        self.r = 0.07
        # Risk shields & realistic execution settings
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
        self.last_peak_reconcile_time = 0.0
        self.last_sl_sync_time = 0.0
        self._instruments_lock = threading.Lock()
        self._sync_in_progress = False
        
        # Current execution state
        self.spot_price = 0.0
        self.simulated_dt = None  # Used for simulated clock in Mock Mode
        self.strategy_state = {}
        self.session_id = 0
        self.nse_session = None
        self.logs = []
        
        # Zerodha specific fields
        self.kite = None
        self.disruption_counter = 0
        self.feed_disrupted = False
        self.cached_expiry = None
        self.cached_nfo_instruments = None
        self.cached_nfo_instruments_time = 0.0

        # Stability / watchdog fields
        self._loop_error_count = 0          # Consecutive loop errors counter
        self.last_tick_time = None           # UTC timestamp of last successful broadcast

        # WebSocket tick engine fields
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

        # Autonomous Self-Healing & Learning fields
        self.preflight_completed_date = None
        self.last_watchdog_heal_time = 0.0
        self.consecutive_heal_attempts = {}
        self._log_rate_state = {}
        self._last_token_wait_log_mono = None
        self._token_wait_started_mono = None
        self._token_delayed_alert_date = None
        self._last_preflight_attempt_mono = 0.0
        self._margin_fail_log_mono = {}

    def place_zerodha_order(self, symbol, transaction_type, quantity, order_type="MARKET", trigger_price=0.0, price=0.0, wait_polls=6):
        """
        Executes real order placement on Zerodha KiteConnect for LIVE_REAL mode.
        Complies with Zerodha 10 OPS rate limits, SL-M restrictions (uses SL-L with limit buffer),
        and market protection parameters.
        Includes multi-try status verification polling (default 6 attempts / ~3 seconds; 0 for non-blocking resting LIMIT orders).
        """
        if not self.kite:
            self.add_log("🔴 Order placement failed: Zerodha client not connected.")
            return None
            
        try:
            tradingsymbol = symbol.split(":")[1] if ":" in symbol else symbol
            
            # Rate limit throttle: 100ms delay to satisfy 10 OPS limit
            time.sleep(0.1)
            
            params = {
                "variety": self.kite.VARIETY_REGULAR,
                "exchange": self.kite.EXCHANGE_NFO,
                "tradingsymbol": tradingsymbol,
                "transaction_type": transaction_type,
                "quantity": int(quantity),
                "product": self.kite.PRODUCT_NRML,
                "order_type": order_type
            }
            
            # Handle SL-L (Stop-Loss Limit) with buffer to comply with Zerodha's disabled SL-M restriction
            if order_type == "SL":
                trig = round_to_tick(trigger_price)
                params["trigger_price"] = trig
                if price <= 0:
                    buf_price = trig * (1.05 if transaction_type == "BUY" else 0.95)
                    params["price"] = round_to_tick(buf_price)
                else:
                    params["price"] = round_to_tick(price)
            elif order_type == "LIMIT":
                params["price"] = round_to_tick(price)
            elif order_type == "MARKET":
                params["market_protection"] = -1
                
            self.add_log(f"⚡ [REAL ORDER] Placing {transaction_type} {quantity} {tradingsymbol} ({order_type})...")
            order_id = self.kite.place_order(**params)
            self.add_log(f"✅ [REAL ORDER SUBMITTED] Order ID: {order_id}")
            
            last_avg_price = float(params.get("price", trigger_price) or 0.0)
            last_filled_qty = 0
            # Active status verification polling
            for attempt in range(int(wait_polls)):
                time.sleep(0.5)
                try:
                    history = self.kite.order_history(order_id)
                    if history:
                        last_state = history[-1]
                        status = last_state.get("status")
                        avg_price = float(last_state.get("average_price", 0.0) or 0.0)
                        filled_qty = int(last_state.get("filled_quantity", 0) or 0)
                        if avg_price > 0:
                            last_avg_price = avg_price
                        if filled_qty > last_filled_qty:
                            last_filled_qty = filled_qty
                        if status == "COMPLETE":
                            self.add_log(f"🎯 [ORDER FILLED] {tradingsymbol} filled @ ₹{avg_price:.2f}")
                            send_telegram_alert(f"🎯 <b>ORDER FILLED</b>\n{transaction_type} {quantity} {tradingsymbol}\nPrice: ₹{avg_price:.2f}\nOrder ID: {order_id}")
                            return {"order_id": order_id, "status": "COMPLETE", "filled_price": avg_price, "filled_quantity": filled_qty or int(quantity)}
                        elif status == "REJECTED":
                            reason = last_state.get("status_message", "Unknown error")
                            self.add_log(f"🔴 [ORDER REJECTED] {tradingsymbol}: {reason}")
                            send_telegram_alert(f"🔴 <b>ORDER REJECTED</b>\n{tradingsymbol}: {reason}")
                            return {"order_id": order_id, "status": "REJECTED", "reason": reason, "filled_quantity": filled_qty}
                        elif status == "CANCELLED":
                            self.add_log(f"⚪ [ORDER CANCELLED] {tradingsymbol} Order ID: {order_id}")
                            return {"order_id": order_id, "status": "CANCELLED", "filled_price": avg_price, "filled_quantity": filled_qty}
                except Exception as ex:
                    print(f"Error checking order status on attempt {attempt+1}: {ex}")
                
            return {"order_id": order_id, "status": "OPEN", "filled_price": last_avg_price, "filled_quantity": last_filled_qty}
        except Exception as e:
            self.add_log(f"🔴 [ORDER ERROR] {e}")
            send_telegram_alert(f"🚨 <b>ORDER FAILURE</b>\nSymbol: {symbol}\nError: {e}")
            return None

    def cancel_zerodha_order(self, order_id):
        """Cancels an active open order on Zerodha KiteConnect."""
        if not self.kite or not order_id:
            return False
        try:
            time.sleep(0.1)
            self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id)
            self.add_log(f"🗑️ [CANCEL ORDER] Cancelled Zerodha order ID: {order_id}")
            return True
        except Exception as e:
            print(f"Notice/Error cancelling order {order_id}: {e}")
            return False

    def modify_zerodha_sl_order(self, order_id, trigger_price, quantity=None, price=0.0):
        """Modifies trigger price and/or quantity for an existing SL-L order on Zerodha."""
        if not self.kite or not order_id:
            return False
        try:
            time.sleep(0.1)
            trig = round_to_tick(trigger_price)
            lim = round_to_tick(price) if price > 0 else round_to_tick(trig * 1.05)
            params = {
                "variety": self.kite.VARIETY_REGULAR,
                "order_id": order_id,
                "order_type": "SL",
                "trigger_price": trig,
                "price": lim
            }
                
            if quantity is not None and int(quantity) > 0:
                params["quantity"] = int(quantity)
                
            self.kite.modify_order(**params)
            self.add_log(f"🔄 [MODIFY SL ORDER] Updated Order {order_id} -> Trigger: ₹{trig:.2f} (Limit: ₹{lim:.2f})")
            return True
        except Exception as e:
            self.add_log(f"⚠️ [MODIFY SL NOTICE] Could not modify Order {order_id}: {e}")
            return False

    def place_zerodha_sl_order(self, symbol, quantity, trigger_price, price=0.0):
        """Places a hard Stop-Loss Limit (SL-L) order on Zerodha exchange to protect an open short position."""
        return self.place_zerodha_order(symbol, "BUY", quantity, order_type="SL", trigger_price=trigger_price, price=price)

    def _get_order_snapshot(self, order_id):
        """Fetch latest status, filled quantity, and average price for a Zerodha order."""
        if not self.kite or not order_id:
            return None
        try:
            time.sleep(0.1)
            history = self.kite.order_history(order_id)
            if history:
                last = history[-1]
                return {
                    "status": last.get("status"),
                    "filled_quantity": int(last.get("filled_quantity", 0) or 0),
                    "average_price": float(last.get("average_price", 0.0) or 0.0),
                }
        except Exception as e:
            print(f"Error fetching order history for {order_id}: {e}")
        return None

    def _resolve_entry_order_real(self, order_res, expected_qty):
        """Verify entry LIMIT order fill; cancel unfilled OPEN orders so state never diverges from Zerodha."""
        if not order_res:
            return "ABORT", 0, 0.0

        status = order_res.get("status")
        filled_qty = int(order_res.get("filled_quantity", 0) or 0)
        filled_price = float(order_res.get("filled_price", 0.0) or 0.0)

        if status == "COMPLETE":
            return "FILLED", (filled_qty or expected_qty), filled_price

        if status == "OPEN" and order_res.get("order_id"):
            self.cancel_zerodha_order(order_res["order_id"])
            snap = self._get_order_snapshot(order_res["order_id"])
            if snap:
                filled_qty = snap["filled_quantity"]
                if snap["average_price"] > 0:
                    filled_price = snap["average_price"]
                if snap["status"] == "COMPLETE" or filled_qty >= expected_qty:
                    return "FILLED", filled_qty or expected_qty, filled_price

        if filled_qty >= expected_qty:
            return "FILLED", filled_qty, filled_price
        if filled_qty > 0:
            return "PARTIAL", filled_qty, filled_price
        return "ABORT", 0, 0.0

    def _execute_market_buy_with_sweep(self, symbol, qty, fallback_price):
        """Place BUY MARKET order and immediately sweep any unfilled residual once. Returns (filled_qty, avg_px)."""
        if qty <= 0 or not self.kite:
            return 0, float(fallback_price)

        already_filled = 0
        weighted_sum = 0.0
        for attempt_label in ("PRIMARY", "SWEEP"):
            to_buy = max(0, int(qty) - already_filled)
            if to_buy <= 0:
                break
            if attempt_label == "SWEEP":
                self.add_log(f"⚠️ [EXIT SWEEP] {symbol} filled {already_filled}/{qty}; sweeping residual {to_buy} qty with MARKET.")
            res = self.place_zerodha_order(symbol, "BUY", to_buy, order_type="MARKET")
            ord_id = res.get("order_id") if res else None
            filled_now = int(res.get("filled_quantity", 0) or 0) if res else 0
            px_now = float(res["filled_price"]) if res and res.get("filled_price", 0) > 0 else float(fallback_price)
            if attempt_label == "PRIMARY" and ord_id and filled_now < to_buy:
                if (res or {}).get("status") == "OPEN":
                    self.cancel_zerodha_order(ord_id)
                snap = self._get_order_snapshot(ord_id)
                if snap:
                    filled_now = min(snap["filled_quantity"], to_buy)
                    if snap["average_price"] > 0:
                        px_now = snap["average_price"]
            elif res and res.get("status") == "COMPLETE" and filled_now == 0:
                filled_now = to_buy
            if filled_now > 0:
                weighted_sum += filled_now * px_now
                already_filled += filled_now

        avg_px = round(weighted_sum / already_filled, 2) if already_filled > 0 else float(fallback_price)
        return already_filled, avg_px

    def _close_position_real(self, symbol, qty, state, fallback_price, cancel_first=False):
        """
        Safely exit a real position without double-buying if the exchange SL-L order already filled.
        Returns weighted average exit fill price.
        """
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

    def _modify_limit_order_price(self, order_id, price):
        """Modify an open resting LIMIT entry order's price (rounded to 0.05 tick)."""
        if not self.kite or not order_id:
            return False
        try:
            time.sleep(0.1)
            lim = round_to_tick(price)
            self.kite.modify_order(
                variety=self.kite.VARIETY_REGULAR,
                order_id=order_id,
                order_type="LIMIT",
                price=lim
            )
            self.add_log(f"🔄 [RESTING LIMIT UPDATED] Order {order_id} -> ₹{lim:.2f}")
            return True
        except Exception as e:
            self.add_log(f"⚠️ [RESTING LIMIT MODIFY NOTICE] Order {order_id}: {e}")
            return False

    def _sync_exchange_sl_order(self, opt_type, strike, qty, trigger_price, current_time, state):
        """
        Update exchange SL-L trigger/qty; if modify fails and order is still active, cancel & re-place
        so qty never stays mismatched (preventing accidental naked-long flips on Target Lot 1).
        """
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

        # Cancel stale SL and replace with exact target qty & trigger
        self.cancel_zerodha_order(sl_id)
        post_cancel = self._get_order_snapshot(sl_id)
        if post_cancel and post_cancel["filled_quantity"] > 0:
            fill_px = post_cancel["average_price"] if post_cancel["average_price"] > 0 else float(trigger_price)
            self._finalize_sl_exit(opt_type, strike, state, fill_px, current_time)
            return False

        symbol = self.get_option_symbol(strike, opt_type, current_time)
        new_sl_res = self.place_zerodha_sl_order(symbol, qty, trigger_price=trigger_price)
        if new_sl_res and new_sl_res.get("order_id"):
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
            if isinstance(t, str):
                try:
                    t_dt = datetime.datetime.fromisoformat(t)
                except Exception:
                    continue
            else:
                t_dt = t
            if hasattr(current_time, 'tzinfo') and current_time.tzinfo is not None and t_dt.tzinfo is None:
                t_dt = current_time.tzinfo.localize(t_dt)
            elif hasattr(current_time, 'tzinfo') and current_time.tzinfo is None and t_dt.tzinfo is not None:
                t_dt = t_dt.replace(tzinfo=None)
            if hasattr(current_time, '__sub__') and (current_time - t_dt).total_seconds() <= 90 * 60:
                clean_sl_list.append(t_dt)
        clean_sl_list.append(current_time)

        if len(clean_sl_list) >= 3:
            state['cooldown_until'] = current_time + datetime.timedelta(minutes=45)
            state['recent_sl_times'] = []
            cooldown_str = state['cooldown_until'].strftime('%H:%M:%S')
            self.add_log(f"⚠️ [CIRCUIT BREAKER] {opt_type} triggered 3 consecutive Stop Losses within 90 minutes. Entering 45-minute cooldown until {cooldown_str}.")
            send_telegram_alert(f"⚠️ <b>CONSECUTIVE LOSS CIRCUIT BREAKER</b>\n{opt_type} triggered 3 consecutive Stop Losses within 90 minutes.\nPausing {opt_type} entries for 45 minutes until {cooldown_str}.")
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
            "day_high": round(float(day_high), 2),
            "pnl": round(pnl, 2),
            "charges": round(charges, 2),
            "net_pnl": net_pnl,
            "reason": reason
        })
        return pnl, charges, net_pnl

    def _invalidate_margin_caches(self):
        self._cached_broker_margins = None
        self._cached_broker_margins_time = 0.0
        self._cached_calculated_margins = None
        self._cached_calculated_margins_time = 0.0
        self._cached_calculated_margins_key = None

    def _check_entry_margin_ok(self, opt_type, extra_lots, current_time):
        """Enforce 1.15x post-hedge margin parity across LIVE & LIVE_REAL without tick/alert storms."""
        if self.mode not in ("LIVE", "LIVE_REAL"):
            return True
        combined_req, _ = self.calculate_margins(current_time, extra_leg=opt_type, extra_lots=extra_lots)
        if combined_req <= 0:
            return True

        required_total = combined_req * 1.15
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
            if last_fail is None or (now_mono - last_fail) >= 60.0:
                if not hasattr(self, '_margin_fail_log_mono'):
                    self._margin_fail_log_mono = {}
                self._margin_fail_log_mono[opt_type] = now_mono
                self.add_log(f"🔴 Pre-trade Margin Check FAILED ({self.mode}): Available ₹{avail_display:.2f} < Required ₹{req_display:.2f} (15% buffer). Entry Suppressed.")
                record_runtime_anomaly("MARGIN_ENTRY_SUPPRESSED", {"leg": opt_type, "mode": self.mode, "avail": round(avail_display, 2), "req": round(req_display, 2)})
                send_telegram_alert(f"🔴 <b>MARGIN CHECK FAILED ({self.mode})</b>\nAvail: ₹{avail_display:.2f} | Req: ₹{req_display:.2f}\nEntry Skipped.")
            return False
        if hasattr(self, '_margin_fail_log_mono'):
            self._margin_fail_log_mono.pop(opt_type, None)
        return True

    def _finalize_sl_exit(self, opt_type, strike, state, exit_fill_price, current_time):
        """Record SL exit trade, update realized PnL, clear position, and update loss cooldown trackers."""
        pos = state.get('position')
        if not pos:
            return 0.0
        lots = 2 if pos == 'SHORT_2_LOTS' else 1

        if pos == 'SHORT_1_LOT':
            reason = "Trailing Stop Loss"
        else:
            reason = "Stop Loss (Shifted)" if state['current_sl'] < state['day_high'] else "Stop Loss (Initial)"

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

        self.add_log(f"[{reason.upper()}] {opt_type} SL hit at {exit_fill_price:.2f} (PnL: ₹{pnl:.2f})")
        send_telegram_alert(f"🛑 <b>{reason.upper()} HIT</b>\n{opt_type} {strike} Closed @ ₹{exit_fill_price:.2f}\nPnL: ₹{pnl:.2f}")
        self._record_sl_outcome(state, opt_type, pnl, current_time)
        return pnl

    def _arm_exchange_sl(self, opt_type, strike, qty, trigger_price, current_time, state):
        """Arm exchange SL-L order with 1 immediate retry; never stores a REJECTED/CANCELLED order ID."""
        if self.mode != "LIVE_REAL" or not self.kite or qty <= 0:
            return False
        symbol = self.get_option_symbol(strike, opt_type, current_time)
        trig = round_to_tick(trigger_price)
        for attempt in range(2):
            sl_res = self.place_zerodha_sl_order(symbol, qty, trigger_price=trig)
            if sl_res and sl_res.get("order_id") and sl_res.get("status") not in ("REJECTED", "CANCELLED"):
                state['sl_order_id'] = sl_res["order_id"]
                self.add_log(f"🛡️ [HARD SL ARMED] {opt_type} {strike} SL-L Order {state['sl_order_id']} active on Zerodha exchange @ ₹{trig:.2f}")
                return True
        state['sl_order_id'] = None
        self.add_log(f"🚨 [SL_ARM_FAILED] Could not arm SL-L for {opt_type} {strike} ({qty} qty) @ ₹{trig:.2f}; BG sync will retry.")
        record_runtime_anomaly("SL_ARM_FAILED", {"leg": opt_type, "strike": strike, "qty": qty, "trigger": trig})
        send_telegram_alert(f"🚨 <b>SL ARMING FAILED</b>\n{opt_type} {strike} ({qty} qty) @ ₹{trig:.2f} has no active exchange SL yet; auto-retry armed.")
        return False

    def _activate_filled_entry(self, opt_type, strike, state, entry_fill_price, entry_lots, current_time):
        """Commit an entry fill into state and arm exchange-side SL-L protection in LIVE_REAL."""
        entry_px = round_to_tick(entry_fill_price) if self.mode in ("LIVE", "LIVE_REAL") else round(entry_fill_price, 2)
        sl_px = round_to_tick(state['day_high']) if self.mode in ("LIVE", "LIVE_REAL") else state['day_high']
        target_px = round_to_tick(state['day_high'] * (1.0 - self.lot_1_target_pct)) if self.mode in ("LIVE", "LIVE_REAL") else (state['day_high'] * (1.0 - self.lot_1_target_pct))
        if entry_px <= 0 or (sl_px > 0 and entry_px > sl_px):
            self.add_log(f"🚨 [FILL-SANITY BLOCKED] {opt_type} {strike}: invalid fill ₹{entry_px:.2f} vs Day High ₹{sl_px:.2f}.")
            record_runtime_anomaly("FILL_SANITY_BLOCKED", {"leg": opt_type, "strike": strike, "fill": entry_px, "sl": sl_px})
            state['entry_order_id'] = None
            state['entry_order_price'] = 0.0
            return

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
        elif filled_qty == self.lot_size:
            self._activate_filled_entry(opt_type, strike, state, fill_px, 1, current_time)
            return True
        elif filled_qty > 0:
            self.add_log(f"🚨 [ODD PARTIAL FILL] {opt_type} {strike} filled {filled_qty} qty; flattening to avoid lot mismatch.")
            record_runtime_anomaly("ODD_PARTIAL_FILL", {"leg": opt_type, "strike": strike, "filled_qty": filled_qty})
            symbol = self.get_option_symbol(strike, opt_type, current_time)
            self.place_zerodha_order(symbol, "BUY", filled_qty, order_type="MARKET")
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
            return True
        return False

    def _cancel_resting_entry(self, opt_type, strike, state, current_time):
        """Cancel an open resting LIMIT SELL order (simulated or real), or activate if already filled on Zerodha."""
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
        return False

    def _reconcile_or_heal_sl_order(self, opt_type, strike, st, current_time, source_tag):
        """Verify open position SL-L status; finalize filled SL or self-heal missing/inactive exchange SL-L."""
        pos = st.get('position')
        if not pos or not strike:
            return
        expected_qty = int(st.get('remaining_qty_override') or (self.lot_size * (2 if pos == 'SHORT_2_LOTS' else 1)))
        sl_id = st.get('sl_order_id')
        if not sl_id:
            if self._arm_exchange_sl(opt_type, strike, expected_qty, st.get('current_sl', 0.0), current_time, st):
                record_runtime_anomaly("SL_SELF_HEALED", {"source": source_tag, "leg": opt_type, "strike": strike, "qty": expected_qty})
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

    def _sync_active_sl_orders(self, current_time):
        """Every 20s in LIVE_REAL, verify active exchange SL-L orders and self-heal any missing/inactive SL-L."""
        if self.mode != "LIVE_REAL" or not self.kite:
            return
        now_mono = time.time()
        if now_mono - getattr(self, 'last_sl_sync_time', 0.0) < 20.0:
            return
        self.last_sl_sync_time = now_mono

        for opt_type in ['PE', 'CE']:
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
            # 1. Verify or self-heal SL-L on any restored open position
            if st.get('position'):
                self._reconcile_or_heal_sl_order(opt_type, strike, st, current_time, "RESTART RECONCILE")
            # 2. Check if a restored resting entry order filled/cancelled/partial-filled while offline
            elif st.get('entry_order_id'):
                snap = self._get_order_snapshot(st['entry_order_id'])
                if snap:
                    self._finalize_real_resting_snap(opt_type, strike, st, snap, st.get('entry_order_price', 0.0), current_time)

    def panic_square_off(self, reason="User Emergency Panic Button"):
        """
        One-click emergency square-off: cancels all open exchange SL orders, places market buyback orders
        for all open PE/CE legs at Zerodha, saves trade records, and halts execution.
        """
        self.add_log(f"⚡ Executing Emergency Panic Square-Off: {reason}...")
        current_time = self.get_current_time()
        for opt_type in ['PE', 'CE']:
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
        """Persists the live strategy state to disk so active positions survive server/process restarts."""
        try:
            current_time = self.get_current_time()
            target_date_str = current_time.strftime('%Y-%m-%d') if hasattr(current_time, 'strftime') else str(current_time)[:10]
            data = {
                "date": target_date_str,
                "updated_at": current_time.strftime('%Y-%m-%d %H:%M:%S') if hasattr(current_time, 'strftime') else str(current_time),
                "mode": self.mode,
                "status": self.status,
                "spot_price": self.spot_price,
                "realized_pnl": self.realized_pnl,
                "strategy_state": self.strategy_state,
                "logs": self.logs[-50:]
            }
            save_live_state(data)
        except Exception as e:
            print(f"Error in persist_state: {e}")

    def _ensure_nfo_instruments(self):
        """
        Fetches and caches NIFTY derivative instruments from Zerodha NFO master.
        Cached for 4 hours to minimize network traffic and API overhead.
        """
        if getattr(self, 'kite', None) is None:
            return None
        lock = getattr(self, '_instruments_lock', None)
        if lock is None:
            lock = threading.Lock()
            self._instruments_lock = lock
        with lock:
            now = time.time()
            if getattr(self, 'cached_nfo_instruments', None) is not None and (now - getattr(self, 'cached_nfo_instruments_time', 0.0)) < 14400:
                return self.cached_nfo_instruments
            try:
                insts = self.kite.instruments('NFO')
                nifty_insts = [i for i in insts if i.get('name') == 'NIFTY']
                if nifty_insts:
                    self.cached_nfo_instruments = nifty_insts
                    self.cached_nfo_instruments_time = now
                    return self.cached_nfo_instruments
            except Exception as e:
                self.add_log(f"⚠️ Error fetching Zerodha NFO instruments: {e}")
            return getattr(self, 'cached_nfo_instruments', None)

    def get_nearest_nifty_expiry(self, current_date):
        if hasattr(current_date, 'date'):
            current_date = current_date.date()
            
        if self.cached_expiry and self.cached_expiry >= current_date:
            return self.cached_expiry
            
        # Recalculate expiry dynamically
        # 1. Try Zerodha
        if getattr(self, 'kite_configured', False) and getattr(self, 'kite', None) is not None:
            try:
                nifty_insts = self._ensure_nfo_instruments()
                if nifty_insts:
                    expiries = sorted(list(set(i['expiry'] for i in nifty_insts if i.get('expiry'))))
                    valid_expiries = [e for e in expiries if (e if isinstance(e, datetime.date) else datetime.date.fromisoformat(str(e))) >= current_date]
                    if valid_expiries:
                        first_exp = valid_expiries[0]
                        self.cached_expiry = first_exp if isinstance(first_exp, datetime.date) else datetime.date.fromisoformat(str(first_exp))
                        self.add_log(f"Nearest Nifty expiry resolved from Zerodha: {self.cached_expiry}")
                        return self.cached_expiry
            except Exception as e:
                print(f"Error fetching expiry from Zerodha: {e}")
                
        # 2. Try NSE Scraper
        try:
            nse_data = self.fetch_nse_option_chain()
            if nse_data:
                records = nse_data.get('records', {})
                expiry_dates = records.get('expiryDates', [])
                if expiry_dates:
                    parsed_expiries = []
                    for estr in expiry_dates:
                        try:
                            edt = datetime.datetime.strptime(estr, "%d-%b-%Y").date()
                            parsed_expiries.append(edt)
                        except Exception:
                            pass
                    valid_expiries = sorted([e for e in parsed_expiries if e >= current_date])
                    if valid_expiries:
                        self.cached_expiry = valid_expiries[0]
                        self.add_log(f"Nearest Nifty expiry resolved from NSE: {self.cached_expiry}")
                        return self.cached_expiry
        except Exception as e:
            print(f"Error fetching expiry from NSE: {e}")
            
        # 3. Fallback to mathematical Tuesday expiry (with holiday adjustment)
        from nse_holidays import is_trading_holiday
        weekday = current_date.weekday()
        days_to_tuesday = (1 - weekday) % 7
        fallback_expiry = current_date + datetime.timedelta(days=days_to_tuesday)
        # If the calculated Tuesday is today but after market close (15:30), roll to next Tuesday
        if fallback_expiry == current_date and hasattr(current_date, 'hour') and current_date.time() >= datetime.time(15, 30):
            fallback_expiry += datetime.timedelta(days=7)
        # Roll back to previous business day if Tuesday is an exchange holiday or weekend
        while is_trading_holiday(fallback_expiry) or fallback_expiry.weekday() >= 5:
            fallback_expiry -= datetime.timedelta(days=1)
        self.cached_expiry = fallback_expiry
        self.add_log(f"Nearest Nifty expiry resolved via fallback (Tuesday cycle): {self.cached_expiry}")
        return self.cached_expiry

    def get_margin_metrics(self):
        """
        Calculates real-time Zerodha Margin metrics and Hedging benefits.
        """
        metrics = {
            "mode": self.mode,
            "is_real_account": (self.mode == "LIVE_REAL" and self.kite is not None),
            "utilized_margin": 0.0,
            "available_margin": round(self.capital, 2),
            "total_account_balance": round(self.capital + self.realized_pnl - getattr(self, 'realized_charges', 0.0), 2),
            "max_strategy_required_margin": 0.0,
            "hedging_benefit_amount": 0.0,
            "utilization_pct": 0.0
        }
        try:
            span_per_lot = 135000.0 * (self.lot_size / 65.0)
            exp_per_lot = 35000.0 * (self.lot_size / 65.0)
            single_leg_margin = span_per_lot + exp_per_lot
            
            max_pe_span = span_per_lot * 2
            max_ce_span = span_per_lot * 2
            max_pe_exp = exp_per_lot * 2
            max_ce_exp = exp_per_lot * 2
            
            unhedged_max = (single_leg_margin * 4)
            hedged_max = max(max_pe_span, max_ce_span) + max_pe_exp + max_ce_exp
            metrics["max_strategy_required_margin"] = round(hedged_max, 2)
            metrics["hedging_benefit_amount"] = round(unhedged_max - hedged_max, 2)
            
            if self.mode == "LIVE_REAL" and self.kite is not None:
                try:
                    margins = self.kite.margins('equity')
                    if margins:
                        utilised = margins.get('utilised', {})
                        available = margins.get('available', {})
                        net = margins.get('net', 0.0)
                        
                        used = float(utilised.get('debits', 0.0) or (utilised.get('span', 0.0) + utilised.get('exposure', 0.0)))
                        avail_cash = float(available.get('live_balance', 0.0) or available.get('cash', 0.0))
                        
                        metrics["utilized_margin"] = round(used, 2)
                        metrics["available_margin"] = round(avail_cash, 2)
                        metrics["total_account_balance"] = round(net or (used + avail_cash), 2)
                        if metrics["total_account_balance"] > 0:
                            metrics["utilization_pct"] = round((used / metrics["total_account_balance"]) * 100.0, 1)
                        return metrics
                except Exception as e:
                    print(f"Error fetching live Zerodha margins: {e}")

            pe_pos = self.strategy_state.get('PE', {}).get('position')
            ce_pos = self.strategy_state.get('CE', {}).get('position')
            
            pe_lots = 2 if pe_pos == 'SHORT_2_LOTS' else (1 if pe_pos == 'SHORT_1_LOT' else 0)
            ce_lots = 2 if ce_pos == 'SHORT_2_LOTS' else (1 if ce_pos == 'SHORT_1_LOT' else 0)
            
            if self.kite is not None and (pe_lots > 0 or ce_lots > 0):
                try:
                    orders = []
                    current_time = self.get_current_time()
                    pe_strike = self.strategy_state.get('PE', {}).get('strike')
                    ce_strike = self.strategy_state.get('CE', {}).get('strike')
                    
                    if pe_lots > 0 and pe_strike:
                        symbol = self.get_option_symbol(pe_strike, 'PE', current_time)
                        if symbol:
                            orders.append({
                                "exchange": "NFO", "tradingsymbol": symbol.replace("NFO:", ""),
                                "transaction_type": "SELL", "variety": "regular",
                                "product": "NRML", "order_type": "MARKET", "quantity": pe_lots * self.lot_size
                            })
                    if ce_lots > 0 and ce_strike:
                        symbol = self.get_option_symbol(ce_strike, 'CE', current_time)
                        if symbol:
                            orders.append({
                                "exchange": "NFO", "tradingsymbol": symbol.replace("NFO:", ""),
                                "transaction_type": "SELL", "variety": "regular",
                                "product": "NRML", "order_type": "MARKET", "quantity": ce_lots * self.lot_size
                            })
                        
                    if orders:
                        bm = self.kite.basket_order_margins(orders)
                        if bm and isinstance(bm, dict):
                            final_m = bm.get('final', {}).get('total', 0.0)
                            initial_m = bm.get('initial', {}).get('total', 0.0)
                            if final_m > 0:
                                net_realized = self.realized_pnl - getattr(self, 'realized_charges', 0.0)
                                metrics["utilized_margin"] = round(final_m, 2)
                                metrics["hedging_benefit_amount"] = round(max(0.0, initial_m - final_m), 2)
                                metrics["available_margin"] = round(max(0.0, self.capital - final_m + net_realized), 2)
                                metrics["total_account_balance"] = round(self.capital + net_realized, 2)
                                metrics["utilization_pct"] = round((final_m / metrics["total_account_balance"]) * 100.0, 1)
                                return metrics
                except Exception as ex:
                    print(f"Basket margin API check fallback: {ex}")
                    
            if pe_lots > 0 and ce_lots > 0:
                pe_span = span_per_lot * pe_lots
                ce_span = span_per_lot * ce_lots
                pe_exp = exp_per_lot * pe_lots
                ce_exp = exp_per_lot * ce_lots
                
                utilized = max(pe_span, ce_span) + pe_exp + ce_exp
                unhedged = (pe_span + pe_exp) + (ce_span + ce_exp)
                metrics["hedging_benefit_amount"] = round(unhedged - utilized, 2)
            else:
                utilized = (pe_lots + ce_lots) * single_leg_margin
                
            net_realized = self.realized_pnl - getattr(self, 'realized_charges', 0.0)
            metrics["utilized_margin"] = round(utilized, 2)
            metrics["total_account_balance"] = round(self.capital + net_realized, 2)
            metrics["available_margin"] = round(max(0.0, metrics["total_account_balance"] - utilized), 2)
            if metrics["total_account_balance"] > 0:
                metrics["utilization_pct"] = round((utilized / metrics["total_account_balance"]) * 100.0, 1)
        except Exception as e:
            print(f"Error in get_margin_metrics: {e}")
            
        return metrics

    def record_verified_symbol(self, expiry_str, strike, opt_type, tradingsymbol, method="DIRECT_MATCH"):
        """
        Saves verified tradingsymbol syntax and expiry pattern into the persistent knowledge base.
        Enables self-learning so the engine remembers exchange conventions across restarts.
        """
        try:
            data = load_symbol_knowledge()
            if "expiries" not in data:
                data["expiries"] = {}
            if "anomalies" not in data:
                data["anomalies"] = []
                
            clean_sym = tradingsymbol.replace("NFO:", "")
            months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
            is_monthly = any(m in clean_sym for m in months)
            format_type = "MONTHLY" if is_monthly else "WEEKLY"
            
            now_iso = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).isoformat()
            data["expiries"][expiry_str] = {
                "format": format_type,
                "example_symbol": clean_sym,
                "last_verified": now_iso,
                "method": method
            }
            
            if method in ["PERMUTATION_PROBE", "FUZZY_MATCH"]:
                data["anomalies"].append({
                    "timestamp": now_iso,
                    "expiry": expiry_str,
                    "method": method,
                    "resolved_symbol": clean_sym
                })
                data["anomalies"] = data["anomalies"][-50:]
                
            save_symbol_knowledge(data)
        except Exception as e:
            print(f"Error recording verified symbol: {e}")

    def probe_symbol_permutations(self, strike, opt_type, expiry_date):
        """
        Autonomous permutation probe: generates all valid exchange candidate naming conventions
        and tests them live against Zerodha quotes to discover working tradingsymbols.
        """
        if not getattr(self, 'kite', None):
            return None
            
        yy = str(expiry_date.year)[2:]
        months = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
        month_map = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}
        
        candidates = []
        
        # 1. Monthly 3-letter format (e.g. NIFTY26NOV25000CE)
        m_str = months[expiry_date.month]
        candidates.append(f"NIFTY{yy}{m_str}{int(strike)}{opt_type}")
        
        # 2. Weekly single-char month format (e.g. NIFTY26N2325000CE)
        w_m_str = month_map.get(expiry_date.month, str(expiry_date.month))
        candidates.append(f"NIFTY{yy}{w_m_str}{expiry_date.day:02d}{int(strike)}{opt_type}")
        
        # 3. Weekly alternate day shifts (±1, ±2 days for holidays)
        for delta in [-1, 1, -2, 2]:
            alt_d = expiry_date + datetime.timedelta(days=delta)
            if alt_d.month == expiry_date.month:
                candidates.append(f"NIFTY{yy}{w_m_str}{alt_d.day:02d}{int(strike)}{opt_type}")
                
        # 4. Standard Tuesday of current week
        days_to_tue = (1 - expiry_date.weekday()) % 7
        tue_d = expiry_date + datetime.timedelta(days=days_to_tue)
        if tue_d != expiry_date:
            tue_m_str = month_map.get(tue_d.month, str(tue_d.month))
            candidates.append(f"NIFTY{yy}{tue_m_str}{tue_d.day:02d}{int(strike)}{opt_type}")
            
        # Deduplicate candidates while preserving order
        unique_candidates = []
        for c in candidates:
            if c not in unique_candidates:
                unique_candidates.append(c)
                
        try:
            quote_keys = [f"NFO:{c}" for c in unique_candidates]
            quotes = self.kite.quote(quote_keys)
            for c in unique_candidates:
                qkey = f"NFO:{c}"
                if qkey in quotes:
                    q_data = quotes[qkey]
                    if q_data and (q_data.get("instrument_token") or "last_price" in q_data or "ohlc" in q_data):
                        self.record_verified_symbol(str(expiry_date), strike, opt_type, c, method="PERMUTATION_PROBE")
                        self.add_log(f"⚡ [Self-Healing] Discovered valid tradingsymbol via probe: {c}")
                        send_telegram_alert(f"⚡ <b>AUTONOMOUS SELF-HEALING</b>\nDiscovered valid option symbol via probe: <code>{c}</code>\nSaved to persistent Knowledge Base.")
                        return qkey
        except Exception as e:
            self.add_log(f"⚠️ Permutation probe failed: {e}")
            
        return None

    def get_option_symbol(self, strike, opt_type, current_date):
        if hasattr(current_date, 'date'):
            current_date = current_date.date()
        
        expiry_date = self.get_nearest_nifty_expiry(current_date)
        exp_str = str(expiry_date)
        
        # Tier 1: Consult Persistent Symbol Knowledge Base
        knowledge = load_symbol_knowledge()
        learned_exp = knowledge.get("expiries", {}).get(exp_str)
        if learned_exp and learned_exp.get("format"):
            yy = str(expiry_date.year)[2:]
            if learned_exp["format"] == "MONTHLY":
                months = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
                month_str = months[expiry_date.month]
                learned_sym = f"NIFTY{yy}{month_str}{int(strike)}{opt_type}"
                return f"NFO:{learned_sym}"
            elif learned_exp["format"] == "WEEKLY":
                month_map = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}
                m_str = month_map.get(expiry_date.month, str(expiry_date.month))
                dd = f"{expiry_date.day:02d}"
                learned_sym = f"NIFTY{yy}{m_str}{dd}{int(strike)}{opt_type}"
                return f"NFO:{learned_sym}"

        # Tier 2: Authoritative Lookup from Zerodha Instrument Master
        if getattr(self, 'kite', None) is not None:
            insts = self._ensure_nfo_instruments()
            if insts:
                for inst in insts:
                    if (inst.get("strike") == float(strike)
                            and inst.get("instrument_type") == opt_type
                            and str(inst.get("expiry")) == exp_str):
                        ts = inst.get("tradingsymbol")
                        if ts:
                            self.record_verified_symbol(exp_str, strike, opt_type, ts, method="DIRECT_MATCH")
                            return f"NFO:{ts}"

                # Tier 3: Fuzzy Match on Instrument Master (within ±3 days to absorb holiday shifts)
                fuzzy_matches = []
                for inst in insts:
                    if (inst.get("strike") == float(strike) and inst.get("instrument_type") == opt_type):
                        inst_exp = inst.get("expiry")
                        if inst_exp:
                            inst_exp_dt = inst_exp if isinstance(inst_exp, datetime.date) else datetime.date.fromisoformat(str(inst_exp))
                            delta_days = abs((inst_exp_dt - expiry_date).days)
                            if delta_days <= 3 and inst_exp_dt >= current_date:
                                fuzzy_matches.append((delta_days, inst))
                if fuzzy_matches:
                    fuzzy_matches.sort(key=lambda x: x[0])
                    best_inst = fuzzy_matches[0][1]
                    ts = best_inst.get("tradingsymbol")
                    if ts:
                        self.cached_expiry = best_inst.get("expiry") if isinstance(best_inst.get("expiry"), datetime.date) else datetime.date.fromisoformat(str(best_inst.get("expiry")))
                        self.record_verified_symbol(exp_str, strike, opt_type, ts, method="FUZZY_MATCH")
                        self.add_log(f"⚡ [Self-Healing] Fuzzy matched holiday shifted expiry {self.cached_expiry} for {opt_type} {strike}: {ts}")
                        return f"NFO:{ts}"

                # Tier 4: Autonomous Permutation Probe
                probed = self.probe_symbol_permutations(strike, opt_type, expiry_date)
                if probed:
                    return probed

        # Tier 5: Fallback heuristic string construction (for offline simulation / unit tests)
        is_monthly = False
        cached_insts = getattr(self, 'cached_nfo_instruments', None)
        if cached_insts:
            other_expiries = []
            for i in cached_insts:
                exp = i.get('expiry')
                if not exp:
                    continue
                if isinstance(exp, str):
                    try:
                        exp = datetime.date.fromisoformat(exp)
                    except Exception:
                        continue
                if exp.year == expiry_date.year and exp.month == expiry_date.month and exp > expiry_date:
                    other_expiries.append(exp)
            if not other_expiries:
                is_monthly = True
        else:
            is_monthly = (expiry_date + datetime.timedelta(days=7)).month != expiry_date.month or expiry_date.day >= 23

        yy = str(expiry_date.year)[2:]
        if is_monthly:
            months = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
            month_str = months[expiry_date.month]
            symbol = f"NIFTY{yy}{month_str}{int(strike)}{opt_type}"
        else:
            month_map = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}
            m_str = month_map.get(expiry_date.month, str(expiry_date.month))
            dd = f"{expiry_date.day:02d}"
            symbol = f"NIFTY{yy}{m_str}{dd}{int(strike)}{opt_type}"
            
        return f"NFO:{symbol}"

    def autonomous_heal_strike(self, opt_type, strike, current_time):
        """
        Autonomous recovery protocol: triggered whenever Day High (X) or price is invalid (<= 0.0)
        at or after 09:30 AM in LIVE modes.
        Force-refreshes instruments, probes permutations, re-queries quotes, sets valid X,
        and arms WebSocket subscriptions.
        """
        self.add_log(f"⚡ [Self-Healing] Initiating autonomous recovery for {opt_type} {strike}...")
        state = self.strategy_state.get(opt_type, {})
        attempts = self.consecutive_heal_attempts.get(opt_type, 0) + 1
        self.consecutive_heal_attempts[opt_type] = attempts
        
        if not self.kite:
            try:
                self.kite = self.get_kite_client()
            except Exception:
                pass
                
        # 1. Ensure NFO instrument master is loaded (cached for 4h)
        self._ensure_nfo_instruments()
        
        # 2. Re-resolve option symbol with full permutation probe
        resolved_symbol = self.get_option_symbol(strike, opt_type, current_time)
        
        # 3. Query real Zerodha quote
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
                
        # 4. Fallback estimation if market has 0 volume or exchange quote high is 0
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

        # 5. Apply recovered state
        state['day_high'] = z_high
        state['price'] = z_price
        state['target'] = state['day_high'] * (1.0 - self.lot_1_target_pct)
        state['current_sl'] = state['day_high']
        target_entry = state['day_high'] * (1.0 - self.entry_discount)
        if state['price'] > 0:
            grace_lower_bound = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
            if state.get('entry_count', 0) == 0 and grace_lower_bound <= state['price'] <= target_entry:
                state['above_entry_threshold'] = True
            else:
                state['above_entry_threshold'] = (state['price'] > target_entry)
            
        # 6. Re-subscribe WebSocket tokens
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
        """
        Automated pre-flight diagnostic run between 09:15 and 09:28 AM IST.
        Validates Zerodha connectivity, nearest expiry resolution, and quotes
        for ATM strikes BEFORE 09:30 strike selection.
        """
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
            quotes = self.kite.quote([test_ce, test_pe])
            
            ce_tok = quotes.get(test_ce, {}).get("instrument_token")
            pe_tok = quotes.get(test_pe, {}).get("instrument_token")
            
            if ce_tok and pe_tok:
                self.preflight_completed_date = today_str
                self.add_log(f"✅ [Pre-Flight Passed] Expiry {exp} validated. CE: {test_ce} ({ce_tok}) | PE: {test_pe} ({pe_tok}). System ready for 09:30.")
                return True
            else:
                self.add_log(f"⚠️ [Pre-Flight Alert] Token lookup failed on test strikes: CE={ce_tok}, PE={pe_tok}. Triggering proactive self-healing probe...")
                self.probe_symbol_permutations(25000, 'CE', exp)
                self.probe_symbol_permutations(25000, 'PE', exp)
                return False
        except Exception as e:
            self.add_log(f"⚠️ [Pre-Flight Error] Diagnostic check encountered exception: {e}")
            return False

    def get_health_status(self):
        """
        Returns real-time autonomous system health status, verified symbols,
        knowledge base statistics, and feed diagnostics.
        """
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
            "pe_leg": {
                "strike": pe_state.get('strike'),
                "day_high": pe_state.get('day_high', 0.0),
                "price": pe_state.get('price', 0.0),
                "position": pe_state.get('position')
            },
            "ce_leg": {
                "strike": ce_state.get('strike'),
                "day_high": ce_state.get('day_high', 0.0),
                "price": ce_state.get('price', 0.0),
                "position": ce_state.get('position')
            },
            "warnings": warnings,
            "checked_at": datetime.datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%Y-%m-%d %H:%M:%S')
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
            # Initialize cookie session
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
                # Session expired/unauthorized, try re-seeding cookies once with fast timeout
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
        records = data.get('records', {})
        data_list = records.get('data', [])
        target_expiry = expiry_date_str.upper()
        for item in data_list:
            item_expiry = str(item.get('expiryDate', '')).upper()
            if item.get('strikePrice') == strike and item_expiry == target_expiry:
                opt_data = item.get(opt_type, {})
                if opt_data:
                    return {
                        "last_price": opt_data.get('lastPrice', 0.0),
                        "high": opt_data.get('high', 0.0),
                        "low": opt_data.get('low', 0.0)
                    }
        return None

    def get_kite_client(self):
        config = load_strategy_config()
        api_key = config.get('kite_api_key', '')
        if not api_key:
            raise ValueError("Zerodha API Key must be configured.")

        today_str = datetime.date.today().isoformat()
        shared_path = os.path.join(os.path.expanduser("~"), ".kite_shared_token.json")
        access_token = None
        token_date = None
        token_api_key = None
        if os.path.exists(shared_path):
            try:
                with open(shared_path, 'r') as f:
                    data = json.load(f)
                    access_token = data.get("access_token")
                    token_date = data.get("token_date") or data.get("date")
                    token_api_key = data.get("api_key")
            except Exception:
                pass

        # Optional remote pull ONLY when ORACLE_SHARED_TOKEN_URL is explicitly configured
        oracle_url = os.getenv("ORACLE_SHARED_TOKEN_URL", "").strip()
        if oracle_url and not (access_token and token_date == today_str):
            try:
                import urllib.request
                import base64
                req = urllib.request.Request(oracle_url)
                auth_user = os.getenv("BASIC_AUTH_USER", "admin")
                auth_pass = os.getenv("BASIC_AUTH_PASS", "admin")
                auth_str = f"{auth_user}:{auth_pass}".encode("utf-8")
                creds = base64.b64encode(auth_str).decode("utf-8")
                req.add_header("Authorization", f"Basic {creds}")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("ok") and data.get("date") == today_str and data.get("access_token"):
                            access_token = data["access_token"]
                            token_date = data["date"]
                            with open(shared_path, 'w') as f:
                                json.dump({"access_token": access_token, "token_date": token_date, "source": "self-healed-pull"}, f, indent=2)
                            self.add_log("⚡ [Self-Healing] Successfully fetched today's shared token from remote API!")
            except Exception:
                pass

        from kiteconnect import KiteConnect

        now_mono = time.monotonic()
        if token_api_key and token_api_key != api_key and token_date == today_str:
            access_token = None

        if access_token and token_date == today_str:
            try:
                k_client = KiteConnect(api_key=api_key)
                k_client.set_access_token(access_token)
                if hasattr(k_client, 'reqsession') and hasattr(k_client.reqsession, 'timeout'):
                    k_client.reqsession.timeout = 15
                k_client.profile()
                if self._token_wait_started_mono is not None:
                    waited_s = int(now_mono - self._token_wait_started_mono)
                    self._token_wait_started_mono = None
                    self._last_token_wait_log_mono = None
                    record_runtime_anomaly("SHARED_TOKEN_RECOVERED", {"date": today_str, "waited_seconds": waited_s})
                    self.add_log(f"⚡ [Token Recovered] Consumed valid shared Zerodha token after {waited_s}s.")
                else:
                    self.add_log("Reusing valid Zerodha access token from Oracle VPS for today.")
                return k_client
            except Exception as e:
                if self._last_token_wait_log_mono is None or (now_mono - self._last_token_wait_log_mono) >= 30.0:
                    self._last_token_wait_log_mono = now_mono
                    self.add_log(f"Stored shared token rejected ({e}). Awaiting updated token from external refresher...")

        # Passive consumer only: never mint a Zerodha token here (external minter owns session)
        if self._token_wait_started_mono is None:
            self._token_wait_started_mono = now_mono

        if self._last_token_wait_log_mono is None or (now_mono - self._last_token_wait_log_mono) >= 30.0:
            self._last_token_wait_log_mono = now_mono
            self.add_log(f"[TOKEN] Waiting for valid token ({today_str}) in ~/.kite_shared_token.json...")

        now_ist = datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
        waited_secs = now_mono - self._token_wait_started_mono
        if (now_ist.date().isoformat() == today_str
                and datetime.time(8, 50) <= now_ist.time() < datetime.time(15, 30)
                and (now_ist.time() >= datetime.time(9, 20) or waited_secs >= 600.0)
                and self._token_delayed_alert_date != today_str):
            self._token_delayed_alert_date = today_str
            record_runtime_anomaly("SHARED_TOKEN_DELAYED", {"date": today_str, "time": now_ist.strftime("%H:%M:%S")})
            send_telegram_alert(
                f"🚨 <b>SHARED TOKEN MISSING ({today_str})</b>\n"
                f"Theta Gang 2 is waiting at {now_ist.strftime('%H:%M:%S')} IST for ~/.kite_shared_token.json from the external token refresher."
            )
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
        """Returns the current timezone-aware IST time or mock time."""
        ist = pytz.timezone('Asia/Kolkata')
        if self.mode == "MOCK" and self.simulated_dt:
            return self.simulated_dt
        return datetime.datetime.now(ist)

    def get_live_spot_price(self):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{self.symbol}?interval=1m&range=1d"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
        try:
            import requests
            r = requests.get(url, headers=headers, timeout=5)
            if r.status_code == 200:
                data = r.json()
                meta = data['chart']['result'][0]['meta']
                return float(meta['regularMarketPrice'])
        except Exception as e:
            print(f"Error fetching live spot price: {e}")
        return None

    def get_live_broker_margins(self):
        if not self.kite:
            return None
        now_ts = time.time()
        if self._cached_broker_margins and (now_ts - self._cached_broker_margins_time < 60.0):
            return self._cached_broker_margins
        try:
            m = self.kite.margins("equity")
            avail = m.get("available", {})
            utilised = m.get("utilised", {})
            
            cash = float(avail.get("live_balance") or avail.get("cash") or 0.0)
            used = float(utilised.get("debits") or (float(utilised.get("span", 0)) + float(utilised.get("exposure", 0))))
            res = {
                "available": cash,
                "utilised": used
            }
            self._cached_broker_margins = res
            self._cached_broker_margins_time = now_ts
            return res
        except Exception as e:
            if self._cached_broker_margins:
                return self._cached_broker_margins
            print(f"Error fetching live account margins: {e}")
            return None

    def calculate_margins(self, current_time=None, extra_leg=None, extra_lots=0):
        pe_pos = self.strategy_state.get('PE', {}).get('position')
        ce_pos = self.strategy_state.get('CE', {}).get('position')
        pe_lots = 2 if pe_pos == 'SHORT_2_LOTS' else (1 if pe_pos == 'SHORT_1_LOT' else 0)
        ce_lots = 2 if ce_pos == 'SHORT_2_LOTS' else (1 if ce_pos == 'SHORT_1_LOT' else 0)

        if extra_leg == 'PE' and extra_lots > 0 and pe_lots == 0:
            pe_lots = extra_lots
        elif extra_leg == 'CE' and extra_lots > 0 and ce_lots == 0:
            ce_lots = extra_lots

        if pe_lots == 0 and ce_lots == 0:
            return 0.0, 0.0
            
        now_ts = time.time()
        cache_key = (
            pe_lots, ce_lots,
            self.strategy_state.get('PE', {}).get('strike'),
            self.strategy_state.get('CE', {}).get('strike')
        )
        if (self._cached_calculated_margins and 
            self._cached_calculated_margins_key == cache_key and 
            (now_ts - self._cached_calculated_margins_time < 60.0)):
            return self._cached_calculated_margins

        lot_size = self.lot_size
        
        # If Kite is active, try to fetch real-time margins from Zerodha API
        if getattr(self, 'kite', None):
            try:
                if current_time is None:
                    if self.mode == "MOCK" and self.simulated_dt:
                        current_time = self.simulated_dt
                    else:
                        ist = pytz.timezone('Asia/Kolkata')
                        current_time = datetime.datetime.now(ist)

                params = []
                for opt, lots in (('PE', pe_lots), ('CE', ce_lots)):
                    if lots > 0:
                        strike = self.strategy_state[opt]['strike']
                        symbol = self.get_option_symbol(strike, opt, current_time) if strike else None
                        if symbol:
                            params.append({
                                "exchange": "NFO",
                                "tradingsymbol": symbol.split(":")[1] if ":" in symbol else symbol,
                                "transaction_type": "SELL",
                                "variety": "regular",
                                "product": "NRML",
                                "order_type": "MARKET",
                                "quantity": lots * lot_size,
                                "price": 0,
                                "trigger_price": 0
                            })
                    
                if params:
                    # Call Zerodha basket margins API: prefer post-hedge/premium final.total (fallback initial.total)
                    res = self.kite.basket_order_margins(params)
                    final_total = float((res.get("final") or {}).get("total", 0.0) or 0.0)
                    init_total = float((res.get("initial") or {}).get("total", 0.0) or 0.0)
                    margin_required = final_total if final_total > 0 else init_total
                    if margin_required > 0:
                        margin_res = (round(margin_required, 2), round(margin_required * 1.20, 2))
                        self._cached_calculated_margins = margin_res
                        self._cached_calculated_margins_time = now_ts
                        self._cached_calculated_margins_key = cache_key
                        return margin_res
            except Exception as e:
                print(f"Error fetching margins from Zerodha API: {e}. Using fallback calculation.")
                
        # Fallback margin estimation aligned with get_margin_metrics (Nifty ~25,750 / 65 qty):
        span_per_lot = 135000.0 * (lot_size / 65.0)
        exp_per_lot = 35000.0 * (lot_size / 65.0)
        if pe_lots > 0 and ce_lots > 0:
            margin_required = max(pe_lots, ce_lots) * span_per_lot + (pe_lots + ce_lots) * exp_per_lot
        else:
            margin_required = (pe_lots + ce_lots) * (span_per_lot + exp_per_lot)
            
        margin_res = (round(margin_required, 2), round(margin_required * 1.20, 2))
        self._cached_calculated_margins = margin_res
        self._cached_calculated_margins_time = now_ts
        self._cached_calculated_margins_key = cache_key
        return margin_res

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
            
            # Load Kite settings from saved config.json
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
            self.last_peak_reconcile_time = 0.0
            self.last_sl_sync_time = 0.0
            self._strikes_selected_utc = None
            self._sync_in_progress = False
            self.circuit_breaker_tripped = False
            # Determine if Zerodha is configured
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
            
            # Initialize Strategy State
            self.strategy_state = {
                'PE': self._new_leg_state(),
                'CE': self._new_leg_state()
            }
            
            # Setup simulated clock for Mock Mode
            if self.mode == "MOCK":
                ist = pytz.timezone('Asia/Kolkata')
                now_ist = datetime.datetime.now(ist)
                self.simulated_dt = now_ist.replace(hour=9, minute=25, second=0, microsecond=0)
                self.spot_price = 23200.0
                self.add_log(f"Starting Mock Simulator at {self.simulated_dt.strftime('%Y-%m-%d %H:%M:%S')} IST (Nifty Spot: {self.spot_price:.2f})")
            else:
                # Live Trading Modes: verify market is open today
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
            try:
                if hasattr(ws, 'stop_retry'):
                    ws.stop_retry()
            except Exception:
                pass
            try:
                ws.close()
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
            
            # Square off positions / cancel resting orders on stop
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
        """
        Downloads today's Nifty 1-minute spot bars and replays the strategy
        up to the current time to catch up on positions, day highs, and PnL.
        """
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

            if self.mode in ["LIVE", "LIVE_REAL"] and saved_pe_k and saved_ce_k:
                pe_strike = int(saved_pe_k)
                ce_strike = int(saved_ce_k)
                self.strategy_state.setdefault('PE', self._new_leg_state())['strike'] = pe_strike
                self.strategy_state.setdefault('CE', self._new_leg_state())['strike'] = ce_strike
                self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                self.add_log(f"[Sync] Restored 09:30 Strikes from live_state.json: PE {pe_strike} | CE {ce_strike}")
            else:
                df = yf.download(tickers=self.symbol, period='1d', interval='1m')
                if df.empty:
                    self.add_log("No historical spot data available for today yet. Waiting for market ticks.")
                    return
                
                # Flatten columns
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = [col[0] for col in df.columns]
                    
                df = df.reset_index()
                df['Datetime'] = pd.to_datetime(df['Datetime'])
                
                try:
                    df['Datetime'] = df['Datetime'].dt.tz_convert('Asia/Kolkata')
                except TypeError:
                    if df['Datetime'].dt.tz is None:
                        df['Datetime'] = df['Datetime'].dt.localize('UTC').dt.tz_convert('Asia/Kolkata')
                        
                df = df.sort_values('Datetime').reset_index(drop=True)
                
                # Filter up to current time
                df = df[df['Datetime'] <= current_time]
                if df.empty:
                    return
                    
                # Find 09:30 AM close
                bars_before_930 = df[df['Datetime'].dt.time <= datetime.time(9, 30)]
                if bars_before_930.empty:
                    self.add_log("Time is before 09:30 AM. Ticks will be processed in real-time.")
                    return
                    
                spot_930 = bars_before_930.iloc[-1]['Close']
                pe_strike = round_to_nearest_strike(spot_930 + self.strike_offset_pe)
                ce_strike = round_to_nearest_strike(spot_930 + self.strike_offset_ce)
                
                self.strategy_state['PE']['strike'] = pe_strike
                self.strategy_state['CE']['strike'] = ce_strike
                self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                self.add_log(f"Strikes Selected at 09:30 AM close ({spot_930:.2f}): PE {pe_strike} | CE {ce_strike}")
            
            modes = []
            if self.strategy_type in ['PE_SELL', 'BOTH']:
                modes.append('PE')
            if self.strategy_type in ['CE_SELL', 'BOTH']:
                modes.append('CE')
                
            if self.mode == "MOCK":
                for opt_type in modes:
                    state = self.strategy_state[opt_type]
                    state['above_entry_threshold'] = None
                    strike = state['strike']
                    
                    # Replay each bar (MOCK simulation only)
                    for idx, row in df.iterrows():
                        bar_dt = row['Datetime']
                        bar_time = bar_dt.time()
                        t_years = get_time_to_expiry_years(bar_dt, self.get_nearest_nifty_expiry(bar_dt))
                        
                        # Option pricing
                        if opt_type == 'CE':
                            o_open = black_scholes(row['Open'], strike, t_years, self.r, self.iv, 'CE')
                            o_high = black_scholes(row['High'], strike, t_years, self.r, self.iv, 'CE')
                            o_low = black_scholes(row['Low'], strike, t_years, self.r, self.iv, 'CE')
                            o_close = black_scholes(row['Close'], strike, t_years, self.r, self.iv, 'CE')
                        else:
                            o_open = black_scholes(row['Open'], strike, t_years, self.r, self.iv, 'PE')
                            o_high = black_scholes(row['Low'], strike, t_years, self.r, self.iv, 'PE')
                            o_low = black_scholes(row['High'], strike, t_years, self.r, self.iv, 'PE')
                            o_close = black_scholes(row['Close'], strike, t_years, self.r, self.iv, 'PE')
                            
                        # 1. Day High Tracking before 09:30
                        if bar_time <= datetime.time(9, 30):
                            if o_high > state['day_high']:
                                state['day_high'] = o_high
                            state['price'] = o_close
                            continue
                            
                        # 2. Square-off at 15:15
                        if bar_time >= datetime.time(15, 15):
                            if state['position'] is not None:
                                pnl = 0.0
                                if state['position'] == 'SHORT_2_LOTS':
                                    pnl = (round(state['entry_price'], 2) - round(o_close, 2)) * 2 * self.lot_size
                                elif state['position'] == 'SHORT_1_LOT':
                                    pnl = (round(state['entry_price'], 2) - round(o_close, 2)) * self.lot_size
                                self.realized_pnl += pnl
                                state['position'] = None
                                state['unrealized'] = 0.0
                            continue
                            
                        # 3. Position Logic
                        if state['position'] is None:
                            if o_high > state['day_high']:
                                state['day_high'] = o_high
                            target_entry = state['day_high'] * (1.0 - self.entry_discount)
                            
                            # Initialize or track above_entry_threshold
                            if state.get('above_entry_threshold') is None:
                                state['above_entry_threshold'] = (o_open > target_entry)
                            if o_high > target_entry:
                                state['above_entry_threshold'] = True
                                
                            if state['entry_count'] < self.max_reentries:
                                if state.get('above_entry_threshold', False) and o_low <= target_entry:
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
                            
                            # Once the premium reaches X-30%, SL should shift to X-10% for Lot 1 & Lot 2
                            if state['min_price'] <= state['day_high'] * 0.7:
                                state['current_sl'] = state['day_high'] * 0.9
                            else:
                                state['current_sl'] = state['day_high']
                                
                            if o_high >= state['current_sl']:
                                pnl = (round(state['entry_price'], 2) - round(state['current_sl'], 2)) * 2 * self.lot_size
                                self.realized_pnl += pnl
                                state['position'] = None
                                state['unrealized'] = 0.0
                                state['day_high'] = max(state['day_high'], o_high)
                                state['above_entry_threshold'] = None
                            elif o_low <= state['target']:
                                pnl = (round(state['entry_price'], 2) - round(state['target'], 2)) * self.lot_size
                                self.realized_pnl += pnl
                                state['position'] = 'SHORT_1_LOT'
                                state['unrealized'] = (state['entry_price'] - o_close) * self.lot_size
                                state['current_sl'] = get_trailed_sl(state['min_price'], state['day_high'])
                                
                        elif state['position'] == 'SHORT_1_LOT':
                            state['min_price'] = min(state['min_price'], o_low)
                            state['current_sl'] = get_trailed_sl(state['min_price'], state['day_high'])
                            state['unrealized'] = (state['entry_price'] - o_close) * self.lot_size
                            
                            if o_high >= state['current_sl']:
                                pnl = (round(state['entry_price'], 2) - round(state['current_sl'], 2)) * self.lot_size
                                self.realized_pnl += pnl
                                state['position'] = None
                                state['unrealized'] = 0.0
                                state['day_high'] = max(state['day_high'], o_high)
                                state['above_entry_threshold'] = None
                                
                        state['price'] = o_close
            else:
                # LIVE / LIVE_REAL Mode: Sourced 100% from genuine Zerodha Exchange Quotes
                if self.kite:
                    self.add_log("[Sync] Fetching official exchange Day High and Quotes from Zerodha...")
                    symbols_to_fetch = []
                    opt_types = []
                    for opt_type in modes:
                        state = self.strategy_state[opt_type]
                        strike = state['strike']
                        if strike:
                            opt_symbol = self.get_option_symbol(strike, opt_type, current_time)
                            symbols_to_fetch.append(opt_symbol)
                            opt_types.append(opt_type)
                            
                    if symbols_to_fetch:
                        try:
                            quotes = self.kite.quote(symbols_to_fetch)
                            for opt_type in opt_types:
                                state = self.strategy_state[opt_type]
                                strike = state['strike']
                                opt_symbol = self.get_option_symbol(strike, opt_type, current_time)
                                if opt_symbol in quotes:
                                    quote_data = quotes[opt_symbol]
                                    z_high = float(quote_data.get("ohlc", {}).get("high", 0.0))
                                    z_price = float(quote_data.get("last_price", 0.0))
                                    z_low = float(quote_data.get("ohlc", {}).get("low", z_price))
                                    
                                    state['day_high'] = z_high
                                    state['price'] = z_price
                                    state['min_price'] = z_low
                                    
                                    target_entry = state['day_high'] * (1.0 - self.entry_discount)
                                    if state['price'] > 0:
                                        grace_lower_bound = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
                                        if state.get('entry_count', 0) == 0 and grace_lower_bound <= state['price'] <= target_entry:
                                            state['above_entry_threshold'] = True
                                        else:
                                            state['above_entry_threshold'] = (state['price'] > target_entry)
                                        
                                    self.add_log(f"[Sync] {opt_type} {strike} Official Zerodha High (X): {state['day_high']:.2f} | LTP: {state['price']:.2f}")

                                # Invariant Enforcement in Sync: Day High and Price must be strictly positive
                                if state.get('day_high', 0.0) <= 0.0 or state.get('price', 0.0) <= 0.0:
                                    self.add_log(f"⚡ [Sync Invariant Breach] {opt_type} {strike} has invalid Day High or price. Triggering autonomous recovery...")
                                    self.autonomous_heal_strike(opt_type, strike, current_time)
                        except Exception as ex:
                            self.add_log(f"⚠️ [Sync] Error fetching Zerodha quotes: {ex}")
                            for opt_type in opt_types:
                                state = self.strategy_state[opt_type]
                                strike = state.get('strike')
                                if strike and (state.get('day_high', 0.0) <= 0.0 or state.get('price', 0.0) <= 0.0):
                                    self.autonomous_heal_strike(opt_type, strike, current_time)
                else:
                    self.add_log("⚠️ [Sync] Zerodha not connected. Cannot fetch exchange quotes. Awaiting token...")
                    for opt_type in modes:
                        state = self.strategy_state[opt_type]
                        strike = state.get('strike')
                        if strike and (state.get('day_high', 0.0) <= 0.0 or state.get('price', 0.0) <= 0.0):
                            self.autonomous_heal_strike(opt_type, strike, current_time)
            
            # 3.5 Restore active in-flight positions across service restarts
            target_date_str = current_time.strftime('%Y-%m-%d') if hasattr(current_time, 'strftime') else str(current_time)[:10]
            saved_state = load_live_state()
            restored_legs = set()
            if saved_state and saved_state.get('date') == target_date_str:
                for opt_type in ['PE', 'CE']:
                    s_leg = saved_state.get('strategy_state', {}).get(opt_type, {})
                    leg = self.strategy_state[opt_type]
                    if s_leg.get('recent_sl_times'):
                        leg['recent_sl_times'] = s_leg['recent_sl_times']
                    if s_leg.get('cooldown_until'):
                        leg['cooldown_until'] = s_leg['cooldown_until']
                    if s_leg.get('open_premium', 0.0) > 0:
                        leg['open_premium'] = s_leg['open_premium']
                    if 'runaway_blocked' in s_leg:
                        leg['runaway_blocked'] = bool(s_leg['runaway_blocked'])
                    if 'consec_sl' in s_leg:
                        leg['consec_sl'] = int(s_leg['consec_sl'] or 0)
                    if 'trend_frozen' in s_leg:
                        leg['trend_frozen'] = bool(s_leg['trend_frozen'])
                    if 'target_win_locked' in s_leg:
                        leg['target_win_locked'] = bool(s_leg['target_win_locked'])
                    if s_leg.get('last_sl_exit_time'):
                        leg['last_sl_exit_time'] = s_leg['last_sl_exit_time']
                    if 'entry_brokerage_pending' in s_leg:
                        leg['entry_brokerage_pending'] = bool(s_leg['entry_brokerage_pending'])
                    if s_leg.get('sl_order_id'):
                        leg['sl_order_id'] = s_leg.get('sl_order_id')
                    if s_leg.get('entry_order_id'):
                        leg['entry_order_id'] = s_leg.get('entry_order_id')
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
                self._reconcile_broker_state_on_sync(current_time)
                if saved_state.get('logs') and len(self.logs) <= 5:
                    self.logs = saved_state.get('logs', []) + self.logs
            
            # 4. Reconstruct state using actual trades from live_trades.json
            try:
                trades = load_live_trades()
                today_trades = [t for t in trades if t.get('date') == target_date_str]
                
                if today_trades:
                    # Overwrite realized PnL & charges with actual sum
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
                                state['target'] = last_trade.get('target', 0.0)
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
                                
                            # Sync the entry count (unique entry times)
                            unique_entries = len(set(t.get('entry_time') for t in opt_trades))
                            state['entry_count'] = max(state.get('entry_count', 1), unique_entries)

                # In LIVE_REAL mode, query Zerodha live positions & orders to reconcile broker-truth
                if self.mode == "LIVE_REAL" and self.kite:
                    try:
                        self.add_log("[Sync] Reconciling live positions and open SL orders with Zerodha broker...")
                        positions_resp = self.kite.positions()
                        net_positions = positions_resp.get("net", [])
                        
                        open_orders = []
                        try:
                            all_orders = self.kite.orders()
                            open_orders = [o for o in all_orders if o.get("status") in ["OPEN", "TRIGGER PENDING"]]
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
                                net_qty = broker_match.get("quantity", 0)
                                if net_qty < 0:  # Short option position
                                    short_lots = abs(net_qty) // self.lot_size
                                    state['position'] = 'SHORT_2_LOTS' if short_lots >= 2 else 'SHORT_1_LOT'
                                    avg_p = float(broker_match.get("average_price") or broker_match.get("buy_price") or state.get('entry_price', 0.0))
                                    if avg_p > 0:
                                        state['entry_price'] = avg_p
                                    self.add_log(f"🎯 [Broker Reconciled] {opt_type} {strike}: Confirmed {state['position']} on Zerodha @ ₹{state['entry_price']:.2f}")
                                    
                                    # Match pending SL order
                                    sl_match = next((o for o in open_orders if o.get("tradingsymbol") == tsym and o.get("transaction_type") == "BUY" and o.get("order_type") == "SL"), None)
                                    if sl_match:
                                        state['sl_order_id'] = sl_match.get("order_id")
                                        state['current_sl'] = float(sl_match.get("trigger_price", state.get('current_sl', 0.0)))
                                        self.add_log(f"🛡️ [Broker Reconciled] Found active SL-L order {state['sl_order_id']} for {opt_type} {strike} (Trigger: ₹{state['current_sl']:.2f})")
                                elif net_qty == 0 and state['position'] is not None:
                                    self.add_log(f"ℹ️ [Broker Reconciled] {opt_type} {strike} is flat on Zerodha. Clearing local state.")
                                    state['position'] = None
                                    state['sl_order_id'] = None
                    except Exception as e:
                        self.add_log(f"⚠️ [Broker Position Sync Warning] {e}")

                # After updating day highs, re-calculate SL and target for any active positions
                for opt_type in ['PE', 'CE']:
                    state = self.strategy_state[opt_type]
                    if state['position'] == 'SHORT_1_LOT':
                        state['current_sl'] = get_trailed_sl(state['min_price'], state['day_high'])
                    elif state['position'] == 'SHORT_2_LOTS':
                        state['target'] = round_to_tick(state['day_high'] * (1.0 - self.lot_1_target_pct)) if self.mode in ("LIVE", "LIVE_REAL") else state['day_high'] * (1.0 - self.lot_1_target_pct)
                        if state['min_price'] <= state['day_high'] * 0.7:
                            state['current_sl'] = state['day_high'] * 0.9
                        else:
                            state['current_sl'] = state['day_high']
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
        """
        Evaluate Runaway +50% Premium Shield strictly against live LTP (o_price), never stale cumulative ohlc.high,
        with autonomous oscillation detection & silent 15-minute cooldown protection.
        Always resets above_entry_threshold on lock/unlock to prevent phantom limit fills far below target_entry.
        """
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
        """Calculate realistic virtual SL exit price using live best_ask (depth) or LTP + 0.05 tick rounding."""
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
            return
            
        # Position Logic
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

            # Dynamic Runaway Premium Shield & Reversion Unlock (live LTP only + oscillation protection)
            if self._evaluate_runaway_shield(opt_type, strike, state, o_price, current_time):
                if state.get('entry_order_id'):
                    self._cancel_resting_entry(opt_type, strike, state, current_time)
                return
                
            # Recommendation 2: Cooldown Circuit Breaker Check (45m on 3 SLs)
            cooldown_until = state.get('cooldown_until')
            if cooldown_until:
                cooldown_until_dt = self._normalize_dt_tz(cooldown_until, current_time)
                if cooldown_until_dt:
                    if current_time < cooldown_until_dt:
                        if state.get('entry_order_id'):
                            self._cancel_resting_entry(opt_type, strike, state, current_time)
                        return
                    else:
                        state['cooldown_until'] = None
                        self.add_log(f"🟢 [COOLDOWN EXPIRED] {opt_type} 45-minute cooling period ended. Resuming trade evaluation.")
                        send_telegram_alert(f"🟢 <b>COOLDOWN EXPIRED</b>\n{opt_type} cooling period ended. Resuming trade evaluation.")

            # Post-SL Micro-Whipsaw Guard (default 20s): blocks instant 2s-4s re-entries at the same stopped level
            sl_cd_sec = int(getattr(self, 'post_sl_cooldown_seconds', 20) or 0)
            last_sl_dt = self._normalize_dt_tz(state.get('last_sl_exit_time'), current_time)
            if sl_cd_sec > 0 and last_sl_dt and hasattr(current_time, '__sub__'):
                if (current_time - last_sl_dt).total_seconds() < sl_cd_sec:
                    if state.get('entry_order_id'):
                        self._cancel_resting_entry(opt_type, strike, state, current_time)
                    return

            raw_target_entry = state['day_high'] * (1.0 - self.entry_discount)
            target_entry = round_to_tick(raw_target_entry) if self.mode in ("LIVE", "LIVE_REAL") else raw_target_entry
            
            # Option A: Initial Entry Grace Band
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
                        return

                if is_resting_sim and state.get('above_entry_threshold', False) and desired_limit > 0 and o_price > 0:
                    existing_id = state.get('entry_order_id')
                    if existing_id and str(existing_id).startswith("SIM-"):
                        armed_px = state.get('entry_order_price', desired_limit)
                        if o_price <= armed_px:
                            self._activate_filled_entry(opt_type, strike, state, armed_px, 2, current_time)
                            return
                        elif abs(desired_limit - armed_px) >= 0.05 and o_price > desired_limit:
                            state['entry_order_price'] = desired_limit
                            self.add_log(f"🔄 [SIM RESTING LIMIT UPDATED] {opt_type} {strike} -> ₹{desired_limit:.2f}")
                        return
                    elif o_price > target_entry:
                        if self._check_entry_margin_ok(opt_type, 2, current_time):
                            state['entry_order_id'] = f"SIM-{opt_type}-{state['entry_count'] + 1}"
                            state['entry_order_price'] = desired_limit
                            self.add_log(f"📌 [SIM RESTING LIMIT ARMED] {opt_type} {strike} LIMIT SELL 2 Lots @ ₹{desired_limit:.2f} (Order {state['entry_order_id']})")
                        return

                if o_price <= target_entry and o_price > 0 and state.get('above_entry_threshold', False):
                    raw_bid = float(state.get('best_bid', 0.0) or 0.0) if self.mode in ("LIVE", "LIVE_REAL") else 0.0
                    mkt_bid = round_to_tick(raw_bid if raw_bid > 0 else o_price) if self.mode in ("LIVE", "LIVE_REAL") else round(o_price, 2)
                    if grace_triggered_now:
                        # Grace Band opened <= target_entry: fill/place at actual market price (1:1 parity across LIVE & LIVE_REAL)
                        entry_fill_price = min(desired_limit, mkt_bid) if desired_limit > 0 else mkt_bid
                    else:
                        entry_fill_price = desired_limit if self.mode in ("LIVE", "LIVE_REAL") else round(target_entry, 2)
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
            if new_sl != old_sl:
                state['current_sl'] = new_sl
                if not self._sync_exchange_sl_order(opt_type, strike, sl_qty_2, new_sl, current_time, state):
                    return
                
            # Check SL
            if o_price >= state['current_sl']:
                exit_fill_price = self._calc_paper_sl_fill(state, o_price, state['current_sl'])
                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    exit_fill_price = self._close_position_real(symbol, sl_qty_2, state, exit_fill_price, cancel_first=False)

                self._finalize_sl_exit(opt_type, strike, state, exit_fill_price, current_time)
                
            # Check Target Lot 1
            elif state.get('target', 0.0) > 0 and o_price <= state['target']:
                raw_ask = float(state.get('best_ask', 0.0) or 0.0) if self.mode == "LIVE" else 0.0
                if self.mode == "LIVE" and raw_ask > 0:
                    exit_fill_price = round_to_tick(raw_ask)
                else:
                    exit_fill_price = round_to_tick(state['target']) if self.mode in ("LIVE", "LIVE_REAL") else state['target']
                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    filled_l1, avg_l1 = self._execute_market_buy_with_sweep(symbol, 1 * self.lot_size, exit_fill_price)
                    if filled_l1 == 0:
                        self.add_log(f"🔴 [TARGET EXIT FAILED] {opt_type} {strike} Lot 1 BUY filled 0 qty. Keeping SHORT_2_LOTS.")
                        record_runtime_anomaly("TARGET_EXIT_FAILED", {"leg": opt_type, "strike": strike})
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
                        return
                        
                pnl, _, _ = self._record_trade_slice(
                    opt_type, strike, 1, state['entry_price'], exit_fill_price,
                    state['day_high'], state['day_high'], "Target (Lot 1)", current_time, state
                )
                
                # Reset consecutive loss tracking when profit target is hit & lock leg for 1-Win-Done if enabled
                state['consec_sl'] = 0
                state['recent_sl_times'] = []
                if getattr(self, 'lock_leg_after_target_win', True):
                    state['target_win_locked'] = True
                
                state['position'] = 'SHORT_1_LOT'
                state['unrealized'] = (state['entry_price'] - o_price) * self.lot_size
                trailed = get_trailed_sl(state['min_price'], state['day_high'])
                state['current_sl'] = round_to_tick(trailed) if self.mode in ("LIVE", "LIVE_REAL") else trailed

                # Modify (or cancel+replace) existing exchange SL-L order to protect remaining 1 Lot
                self._sync_exchange_sl_order(opt_type, strike, 1 * self.lot_size, state['current_sl'], current_time, state)

                self.add_log(f"[TARGET LOT 1] {opt_type} Target reached at {exit_fill_price:.2f} (Realized: +₹{pnl:.2f})")
                send_telegram_alert(f"🎯 <b>TARGET LOT 1 REACHED</b>\n{opt_type} {strike} Exited 1 Lot @ ₹{exit_fill_price:.2f}\nRealized PnL: +₹{pnl:.2f}")
                
        elif state['position'] == 'SHORT_1_LOT':
            state['min_price'] = min(state['min_price'], o_price)
            trailed = get_trailed_sl(state['min_price'], state['day_high'])
            new_sl = round_to_tick(trailed) if self.mode in ("LIVE", "LIVE_REAL") else trailed
            if new_sl < state['current_sl']:
                state['current_sl'] = new_sl
                if not self._sync_exchange_sl_order(opt_type, strike, 1 * self.lot_size, new_sl, current_time, state):
                    return

            state['unrealized'] = (state['entry_price'] - o_price) * self.lot_size
            
            # Check Trailing SL
            if o_price >= state['current_sl']:
                exit_fill_price = self._calc_paper_sl_fill(state, o_price, state['current_sl'])
                if self.mode == "LIVE_REAL" and self.kite:
                    symbol = self.get_option_symbol(strike, opt_type, current_time)
                    exit_fill_price = self._close_position_real(symbol, 1 * self.lot_size, state, exit_fill_price, cancel_first=False)

                self._finalize_sl_exit(opt_type, strike, state, exit_fill_price, current_time)

    def _reconcile_peak_x_from_exchange(self, current_time):
        """Every 60s while flat, reconcile Day High X against Zerodha intraday OHLC.high to self-heal phantom ticks."""
        if self.mode not in ["LIVE", "LIVE_REAL"] or not self.kite:
            return
        now_mono = time.time()
        if now_mono - getattr(self, 'last_peak_reconcile_time', 0.0) < 60.0:
            return
        self.last_peak_reconcile_time = now_mono

        sym_map = {}
        for opt_type in ['PE', 'CE']:
            st = self.strategy_state.get(opt_type, {})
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

        with self.lock:
            for opt_type, sym in sym_map.items():
                q = quotes.get(sym, {})
                ex_high = float(q.get("ohlc", {}).get("high", 0.0) or 0.0)
                if ex_high <= 0:
                    continue
                st = self.strategy_state.get(opt_type, {})
                if st.get('position') is not None:
                    continue
                old_x = st.get('day_high', 0.0)
                if abs(ex_high - old_x) > 0.05:
                    st['day_high'] = ex_high
                    self.add_log(f"🔧 [PEAK HEALED] {opt_type} {st['strike']} Day High X synchronized to exchange OHLC: ₹{old_x:.2f} -> ₹{ex_high:.2f}")

    @staticmethod
    def _extract_depth_top(payload):
        """Extract best bid and best ask prices from Zerodha MODE_FULL depth if present."""
        depth = payload.get("depth") if isinstance(payload, dict) else None
        if not isinstance(depth, dict):
            return 0.0, 0.0
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []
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
        # Prevent duplicate parallel WebSocket connects during handshake (e.g., 09:30 race)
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
            
            # Define generation-guarded callbacks so orphaned sockets self-terminate cleanly
            def _is_stale(sock):
                return (my_gen != self._ws_generation) or (self.kws is not sock) or (self.status == "STOPPED")

            def on_ticks(sock, ticks):
                if _is_stale(sock):
                    try:
                        if hasattr(sock, 'stop_retry'): sock.stop_retry()
                        sock.close()
                    except Exception:
                        pass
                    return
                with self.lock:
                    if _is_stale(sock):
                        return
                    self.last_websocket_tick_time = datetime.datetime.now(datetime.timezone.utc)
                    current_time = self.get_current_time()
                    
                    for tick in ticks:
                        token = tick.get("instrument_token")
                        ltp = tick.get("last_price")
                        if not token or ltp is None:
                            continue
                            
                        # Spot check
                        if token == self.spot_token:
                            self.spot_price = ltp
                            continue
                            
                        # Options check
                        mapping = self.websocket_tokens.get(token)
                        if mapping:
                            opt_type = mapping["opt_type"]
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
                        try:
                            if hasattr(sock, 'stop_retry'): sock.stop_retry()
                            sock.close()
                        except Exception:
                            pass
                        return
                    self.add_log("Zerodha WebSocket connected.")
                    self.websocket_active = True
                    self._ws_connecting_since = 0.0
                    tokens_to_sub = []
                    if self.spot_token:
                        tokens_to_sub.append(self.spot_token)
                    for tok in self.websocket_tokens.keys():
                        tokens_to_sub.append(tok)
                        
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
                    
            def on_reconnect(sock, attempts_count):
                if _is_stale(sock):
                    try:
                        if hasattr(sock, 'stop_retry'): sock.stop_retry()
                        sock.close()
                    except Exception:
                        pass
                    return
                self.add_log(f"Zerodha WebSocket reconnecting (attempt {attempts_count})...")
                
            def on_error(sock, code, reason):
                if _is_stale(sock):
                    try:
                        if hasattr(sock, 'stop_retry'): sock.stop_retry()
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
                with self.lock:
                    if _is_stale(sock):
                        return
                    status = data.get("status")
                    filled_qty = int(data.get("filled_quantity", 0) or 0)
                    avg_px = float(data.get("average_price", 0.0) or 0.0)
                    current_time = self.get_current_time()
                    for opt_type in ('PE', 'CE'):
                        state = self.strategy_state.get(opt_type, {})
                        strike = state.get('strike')
                        if not strike:
                            continue
                        if state.get('entry_order_id') and str(state.get('entry_order_id')) == order_id and state.get('position') is None:
                            snap = {"status": status, "filled_quantity": filled_qty, "average_price": avg_px}
                            self._finalize_real_resting_snap(opt_type, strike, state, snap, state.get('entry_order_price', 0.0), current_time)
                            break
                        elif state.get('sl_order_id') and str(state.get('sl_order_id')) == order_id and state.get('position') is not None:
                            req_qty = self.lot_size * (2 if state.get('position') == 'SHORT_2_LOTS' else 1)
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
            
            # Start in a separate daemon thread
            ws.connect(threaded=True)
        except Exception as e:
            self.add_log(f"Failed to start WebSocket: {e}")
            self.websocket_active = False
            self._ws_connecting_since = 0.0

    def _resolve_and_subscribe_tokens(self, current_time):
        # Resolve tokens from quote (never acquire KiteTicker lock across HTTP quote call)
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
                # Get Spot Token
                spot_q = quotes.get("NSE:NIFTY 50", {})
                self.spot_token = spot_q.get("instrument_token")
                
                # Clear previous tokens
                self.websocket_tokens = {}
                
                pe_tok = None
                if pe_symbol and pe_symbol in quotes:
                    pe_q = quotes[pe_symbol]
                    pe_tok = pe_q.get("instrument_token")
                    if pe_tok:
                        self.websocket_tokens[pe_tok] = {"opt_type": "PE", "symbol": pe_symbol}
                        
                ce_tok = None
                if ce_symbol and ce_symbol in quotes:
                    ce_q = quotes[ce_symbol]
                    ce_tok = ce_q.get("instrument_token")
                    if ce_tok:
                        self.websocket_tokens[ce_tok] = {"opt_type": "CE", "symbol": ce_symbol}
                        
                self.add_log(f"Resolved tokens for WebSocket: Spot={self.spot_token} | PE={pe_strike} ({pe_symbol} -> {pe_tok}) | CE={ce_strike} ({ce_symbol} -> {ce_tok})")
                
                if not self.websocket_tokens:
                    self.add_log(f"⚠️ Warning: No option tokens resolved for WebSocket. PE={pe_symbol}, CE={ce_symbol}")
                
                # Connect or update subscription cleanly under singleton guard
                if self.kws and self.kws.is_connected():
                    tokens_to_sub = []
                    if self.spot_token:
                        tokens_to_sub.append(self.spot_token)
                    for tok in self.websocket_tokens.keys():
                        tokens_to_sub.append(tok)
                    if tokens_to_sub:
                        self.kws.subscribe(tokens_to_sub)
                        self.kws.set_mode(self.kws.MODE_FULL, tokens_to_sub)
                else:
                    self._start_websocket_locked()
        except Exception as e:
            self.add_log(f"Error resolving tokens for WebSocket: {e}")

    def _run_loop(self, session_id):
        self.broadcast({"event": "status", "status": "RUNNING", "log": "Session Started."})
        
        # Synchronization catch-up on startup (Live mode only)
        if self.mode in ["LIVE", "LIVE_REAL"]:
            if getattr(self, 'kite_configured', False) and self.kite is None:
                try:
                    self.add_log("Initializing Zerodha Kite client for synchronization...")
                    self.kite = self.get_kite_client()
                except Exception as e:
                    self.add_log(f"Zerodha initialization failed on startup: {e}. Will fallback to other sources.")
                    self.kite = None

            current_time = self.get_current_time()
            t_time = current_time.time()
            # Only sync if we are within/after trading hours
            if current_time.weekday() < 5 and t_time >= datetime.time(9, 15):
                self._sync_session(current_time)
                
        # Poll interval: 5s for Mock (6x speed), 15s for Live
        tick_interval = 5.0 if self.mode == "MOCK" else 15.0
        
        # Load yfinance ticker once
        yf_ticker = yf.Ticker(self.symbol) if self.mode in ["LIVE", "LIVE_REAL"] else None
        
        # Zerodha client is initialized dynamically in the loop if credentials exist
                
        while self.status in ["RUNNING", "FEED_DISRUPTED", "AWAITING_TOKEN"] and session_id == self.session_id:
            try:
                current_time = self.get_current_time()
                t_time = current_time.time()
                
                spot = 0.0
                expiry_date_str = ""
                expiry_date = None
                
                # Check Market Hours & Holiday Status (09:08 to 15:30 IST)
                is_market_open = True
                if self.mode in ["LIVE", "LIVE_REAL"]:
                    is_trading_day, day_reason = get_market_day_status(current_time)
                    if not is_trading_day:
                        self.add_log(f"Market is closed today ({day_reason}). Stopping session.")
                        self.broadcast({"event": "market_status", "status": f"CLOSED ({day_reason})", "reason": day_reason})
                        self._stop_internal()
                        break
                    elif t_time >= datetime.time(15, 30):
                        self.add_log("Market has closed for the day (15:30 IST). Session completed.")
                        self.broadcast({"event": "market_status", "status": "CLOSED"})
                        self._stop_internal()
                        break
                    elif t_time < datetime.time(9, 8):
                        is_market_open = False
                
                if not is_market_open:
                    self.add_log("Market is currently CLOSED. Waiting for market open...")
                    self.broadcast({"event": "market_status", "status": "CLOSED"})
                    time.sleep(30.0)
                    continue
                
                # Pre-initialize tick variables to guarantee defined scope
                pe_price = ce_price = pe_high = ce_high = pe_low = ce_low = 0.0
                tick_feed = "NONE"

                # 1. Fetch/Generate Spot Price & Option Prices
                if self.mode == "MOCK":
                    change_pct = random.normalvariate(0.0, 0.0004)
                    self.spot_price = self.spot_price * (1.0 + change_pct)
                    spot = self.spot_price
                    expiry_date_str = "Current Weekly Expiry"
                    tick_feed = "MOCK"
                else:
                    # Live Mode: Tiered data extraction
                    expiry_date = self.get_nearest_nifty_expiry(current_time)
                    expiry_date_str = expiry_date.strftime("%d-%b-%Y")
                    
                    pe_strike = self.strategy_state['PE']['strike']
                    ce_strike = self.strategy_state['CE']['strike']
                       # --- Live Trading Feeds ---
                    if self.mode in ["LIVE", "LIVE_REAL"]:
                        # In LIVE and LIVE_REAL modes, we strictly require authentic Zerodha Kite data.
                        # We NEVER fall back to NSE scraper or Black-Scholes synthetic math.
                        if self.kite is None:
                            try:
                                self.kite = self.get_kite_client()
                            except Exception:
                                self.kite = None
                                
                        if self.kite is None:
                            # Token not yet pushed by Oracle VPS -> Wait gracefully
                            tick_feed = "AWAITING_TOKEN"
                            self.status = "AWAITING_TOKEN"
                            if self.feed_source != "AWAITING_TOKEN":
                                self.feed_source = "AWAITING_TOKEN"
                                self.broadcast({"event": "status", "status": "AWAITING_TOKEN", "feed_source": "AWAITING_TOKEN", "log": "Waiting for Oracle VPS to push daily Zerodha token..."})
                            time.sleep(3)
                            continue
                            
                        # If Kite is connected, fetch live Zerodha quotes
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
                                if bid_p > 0: self.strategy_state['PE']['best_bid'] = bid_p
                                if ask_p > 0: self.strategy_state['PE']['best_ask'] = ask_p
                            if ce_symbol and ce_symbol in quotes:
                                ce_quote = quotes[ce_symbol]
                                ce_price = ce_quote.get("last_price", 0.0)
                                bid_c, ask_c = self._extract_depth_top(ce_quote)
                                if bid_c > 0: self.strategy_state['CE']['best_bid'] = bid_c
                                if ask_c > 0: self.strategy_state['CE']['best_ask'] = ask_c
                                ce_high = ce_quote.get("ohlc", {}).get("high", ce_price)
                                ce_low = ce_quote.get("ohlc", {}).get("low", ce_price)
                                
                            tick_feed = "ZERODHA"
                        except Exception as e:
                            err_msg = str(e)
                            self.zerodha_consecutive_errors = getattr(self, 'zerodha_consecutive_errors', 0) + 1
                            if "403" in err_msg or "token" in err_msg.lower() or "Forbidden" in err_msg:
                                self.kite = None
                                self.add_log(f"Zerodha session expired ({err_msg}). Waiting for Oracle VPS token refresh...")
                                tick_feed = "AWAITING_TOKEN"
                                time.sleep(2)
                                continue
                            else:
                                tick_feed = "ERROR"
                                if self.zerodha_consecutive_errors >= 2:
                                    self.add_log(f"Zerodha network lag ({err_msg}). Retrying next tick...")
                                time.sleep(1)
                                continue
                    else:
                        # MOCK mode simulation
                        tick_feed = "BS"
                        spot = self.get_live_spot_price() or self.spot_price or 24000.0
                        self.spot_price = spot
                        t_years = get_time_to_expiry_years(current_time, expiry_date)
                        if pe_strike:
                            pe_price = black_scholes(spot, pe_strike, t_years, self.r, self.iv, 'PE')
                            pe_high = pe_price
                            pe_low = pe_price
                        if ce_strike:
                            ce_price = black_scholes(spot, ce_strike, t_years, self.r, self.iv, 'CE')
                            ce_high = ce_price
                            ce_low = ce_price

                    # Update active feed source state
                    if self.feed_source != tick_feed:
                        self.feed_source = tick_feed
                        self.add_log(f"Feed switched to: {tick_feed}")
                        self.broadcast({"event": "status", "status": self.status, "feed_source": self.feed_source, "log": f"Active Feed Source: {self.feed_source}"})
                        
                    # Handle disruption alert state (Only in Live modes)
                    if self.mode in ["LIVE", "LIVE_REAL"]:
                        if tick_feed in ["ERROR", "AWAITING_TOKEN"]:
                            self.disruption_counter = getattr(self, 'disruption_counter', 0) + 1
                            if self.disruption_counter >= 5:
                                if not self.feed_disrupted:
                                    self.feed_disrupted = True
                                    self.status = "FEED_DISRUPTED"
                                    self.add_log(f"🟡 Zerodha live feed disrupted ({tick_feed}). Awaiting reconnect...")
                                    self.broadcast({"event": "status", "status": "FEED_DISRUPTED", "feed_source": self.feed_source, "log": f"Feed disrupted ({tick_feed})."})
                                
                t_years = get_time_to_expiry_years(current_time, expiry_date)
                
                # 2. Strategy Execution State Machine
                modes = []
                if self.strategy_type in ['PE_SELL', 'BOTH']:
                    modes.append('PE')
                if self.strategy_type in ['CE_SELL', 'BOTH']:
                    modes.append('CE')
                
                # A. Strike Selection at 09:30 AM
                if t_time >= datetime.time(9, 30) and self.strategy_state['PE']['strike'] is None:
                    spot_930 = spot
                    pe_strike = round_to_nearest_strike(spot_930 + self.strike_offset_pe)
                    ce_strike = round_to_nearest_strike(spot_930 + self.strike_offset_ce)
                    
                    for opt_type in ['PE', 'CE']:
                        state = self.strategy_state[opt_type]
                        strike = pe_strike if opt_type == 'PE' else ce_strike
                        state['strike'] = strike
                        
                        if self.mode in ["LIVE", "LIVE_REAL"]:
                            if self.kite:
                                opt_symbol = self.get_option_symbol(strike, opt_type, current_time)
                                try:
                                    opt_quotes = self.kite.quote([opt_symbol])
                                    quote_data = opt_quotes.get(opt_symbol, {})
                                    val = float(quote_data.get("last_price", 0.0))
                                    state['day_high'] = float(quote_data.get("ohlc", {}).get("high", val))
                                    state['price'] = val
                                except Exception as e:
                                    self.add_log(f"⚠️ Error fetching initial Zerodha quote for {opt_symbol}: {e}")
                                    val = 0.0
                                    state['day_high'] = 0.0
                                    state['price'] = 0.0
                            else:
                                self.add_log(f"⚠️ Cannot initialize {opt_type} {strike} - Zerodha not connected.")
                                val = 0.0
                                state['day_high'] = 0.0
                                state['price'] = 0.0

                            # Invariant Enforcement: Day High (X) must NEVER be <= 0.0 at or after 09:30 AM
                            if state.get('day_high', 0.0) <= 0.0 or state.get('price', 0.0) <= 0.0:
                                self.add_log(f"⚡ [Invariant Breach at 09:30] {opt_type} {strike} Day High ({state.get('day_high', 0.0)}) <= 0. Triggering autonomous recovery...")
                                self.autonomous_heal_strike(opt_type, strike, current_time)
                        else:
                            # MOCK mode only
                            val = black_scholes(spot, strike, t_years, self.r, self.iv, opt_type)
                            state['day_high'] = val * 1.15
                            state['price'] = val
                        
                        self.add_log(f"Strike Selected: {opt_type} {strike} | Day High (X): {state['day_high']:.2f}")
                        state['open_premium'] = state['price'] if state['price'] > 0 else state['day_high']
                        state['runaway_blocked'] = False
                        state['consec_sl'] = 0
                        state['trend_frozen'] = False
                        state['target_win_locked'] = False
                        target_entry = round_to_tick(state['day_high'] * (1.0 - self.entry_discount)) if self.mode in ("LIVE", "LIVE_REAL") else (state['day_high'] * (1.0 - self.entry_discount))
                        if state['price'] > 0:
                            grace_lower_bound = state['day_high'] * (1.0 - (self.entry_discount + 0.05))
                            if state.get('entry_count', 0) == 0 and grace_lower_bound <= state['price'] <= target_entry:
                                state['above_entry_threshold'] = True
                                self.add_log(f"🎯 [GRACE BAND ACTIVE at 09:30] {opt_type} {strike} opened at ₹{state['price']:.2f} within 5% grace band [{grace_lower_bound:.2f} - {target_entry:.2f}]. Enabling immediate entry.")
                            else:
                                state['above_entry_threshold'] = (state['price'] > target_entry)
                        else:
                            state['above_entry_threshold'] = None
                            
                    self._strikes_selected_utc = datetime.datetime.now(datetime.timezone.utc)
                    if self.mode in ["LIVE", "LIVE_REAL"]:
                        self._resolve_and_subscribe_tokens(current_time)
                
                # B. Strategy Rules check
                if self.strategy_state['PE']['strike'] is not None or self.strategy_state['CE']['strike'] is not None:
                    # Periodic 60s exchange OHLC peak X reconciliation while flat & 20s SL order sync while in trade
                    if t_time >= datetime.time(9, 30) and t_time < datetime.time(15, 15):
                        self._reconcile_peak_x_from_exchange(current_time)
                        self._sync_active_sl_orders(current_time)
                    elif self.mode in ["LIVE", "LIVE_REAL"] and t_time >= datetime.time(15, 25):
                        self._run_eod_self_audit(current_time)

                    # Watchdog Check for WebSocket Heartbeat (Live mode only)
                    if self.mode in ["LIVE", "LIVE_REAL"] and self.websocket_active and self.last_websocket_tick_time:
                        elapsed = (datetime.datetime.now(datetime.timezone.utc) - self.last_websocket_tick_time).total_seconds()
                        if elapsed > 45.0:
                            self.add_log(f"⚠️ WebSocket heartbeat timeout! No ticks received for {elapsed:.1f}s. Reconnecting...")
                            self._teardown_websocket()
                            self._start_websocket()

                    if not self.websocket_active:
                        # Fallback Mode: Evaluate strategy using REST quotes/fallbacks
                        if self.mode in ["LIVE", "LIVE_REAL"]:
                            # In Live modes, only evaluate ticks if Zerodha REST quote succeeded
                            if tick_feed == "ZERODHA":
                                for opt_type in modes:
                                    state = self.strategy_state[opt_type]
                                    strike = state['strike']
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
                            # MOCK simulation fallback
                            for opt_type in modes:
                                state = self.strategy_state[opt_type]
                                strike = state['strike']
                                o_price = black_scholes(spot, strike, t_years, self.r, self.iv, opt_type)
                                o_high = o_price
                                o_low = o_price
                                if state['position'] is None and o_price > state['day_high']:
                                    state['day_high'] = o_price
                                state['price'] = o_price
                                self._evaluate_strategy_for_leg(opt_type, o_price, o_high, o_low, current_time)
                
                # C. Compute total unrealized and packet updates
                total_unrealized = sum(self.strategy_state[k]['unrealized'] for k in modes)
                
                # Daily Drawdown Circuit Breaker Check (configurable %, default 6%)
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

                pe_packet = self.strategy_state['PE']
                ce_packet = self.strategy_state['CE']
                
                broker_margins = self.get_live_broker_margins()
                live_cap = self.capital
                broker_utilised = 0.0
                if self.mode == "LIVE_REAL" and broker_margins:
                    # In LIVE_REAL mode, equity balance is free cash + utilised margin (do not shrink by blocked margin)
                    free_cash = broker_margins.get("available", 0.0)
                    broker_utilised = broker_margins.get("utilised", 0.0)
                    if free_cash > 0.0 or broker_utilised > 0.0:
                        live_cap = free_cash + broker_utilised
                
                margin_required, margin_safe = self.calculate_margins(current_time)
                
                tick_packet = {
                    "event": "tick",
                    "datetime": current_time.strftime('%Y-%m-%d %H:%M:%S'),
                    "spot": round(spot, 2),
                    "expiry": expiry_date_str,
                    "market_status": "OPEN" if is_market_open else "CLOSED",
                    "mode": self.mode,
                    "account": {
                        "balance": round(live_cap + display_realized + total_unrealized, 2),
                        "realized_pnl": round(self.realized_pnl, 2),
                        "charges": round(getattr(self, 'realized_charges', 0.0), 2),
                        "net_realized_pnl": round(net_realized, 2),
                        "unrealized_pnl": round(total_unrealized, 2),
                        "capital": live_cap
                    },
                    "margin": {
                        "required": margin_required,
                        "safe": margin_safe,
                        "utilised": broker_utilised
                    },
                    "margin_info": self.get_margin_metrics(),
                    "pe": {
                        "strike": pe_packet['strike'],
                        "price": round(pe_packet['price'], 2),
                        "day_high": round(pe_packet['day_high'], 2),
                        "position": str(pe_packet['position']),
                        "entry_price": round(pe_packet['entry_price'], 2),
                        "sl": round(pe_packet['current_sl'], 2),
                        "target": round(pe_packet['target'], 2),
                        "reentries": pe_packet['entry_count'],
                        "entry_time": pe_packet.get('entry_time'),
                        "unrealized": round(pe_packet.get('unrealized', 0.0), 2)
                    } if pe_packet['strike'] else {},
                    "ce": {
                        "strike": ce_packet['strike'],
                        "price": round(ce_packet['price'], 2),
                        "day_high": round(ce_packet['day_high'], 2),
                        "position": str(ce_packet['position']),
                        "entry_price": round(ce_packet['entry_price'], 2),
                        "sl": round(ce_packet['current_sl'], 2),
                        "target": round(ce_packet['target'], 2),
                        "reentries": ce_packet['entry_count'],
                        "entry_time": ce_packet.get('entry_time'),
                        "unrealized": round(ce_packet.get('unrealized', 0.0), 2)
                    } if ce_packet['strike'] else {},
                    "inception": get_inception_summary(total_unrealized)
                }
                self.broadcast(tick_packet)
                
                # Record successful tick timestamp for watchdog
                self.last_tick_time = datetime.datetime.now(datetime.timezone.utc)
                self._loop_error_count = 0  # Reset consecutive error counter on success
                self.persist_state()
                
                # D. Progress Simulated Clock in Mock Mode (6x speed: 30s sim time / 5s real)
                if self.mode == "MOCK" and self.simulated_dt is not None:
                    self.simulated_dt += datetime.timedelta(seconds=30)
                
            except Exception as e:
                import traceback
                print(f"Error in Live Feed loop: {e}")
                traceback.print_exc()
                self.add_log(f"System Error: {str(e)}")
                self._loop_error_count += 1
                if self._loop_error_count >= 5:
                    # 5 consecutive errors — log critical alert and re-raise so systemd
                    # can auto-restart the service cleanly with the latest code.
                    self.add_log(f"🔴 CRITICAL: Loop has failed {self._loop_error_count} times in a row. Triggering service restart...")
                    self.broadcast({"event": "status", "status": "CRITICAL",
                                    "log": f"🔴 CRITICAL: {self._loop_error_count} consecutive errors. Service restarting..."})
                    time.sleep(2)  # Brief pause so broadcast can flush
                    raise  # Re-raise → systemd Restart=always will restart the service
                
        # Instantiate the loop end cleanly; add EOD Self-Audit helper below
            time.sleep(tick_interval)

    def _run_eod_self_audit(self, current_time):
        """Run once daily (>= 15:25 IST) to compute gross/charges/net, rolling 10-day CE vs PE edge & persist telemetry."""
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

            recent_dates = sorted(set(t.get('date') for t in trades if t.get('date')))[-10:]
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

            kb = load_symbol_knowledge()
            hist = kb.setdefault("daily_telemetry", [])
            hist = [h for h in hist if h.get("date") != today_str]
            entry_rec = {
                "date": today_str, "mode": self.mode, "trades": len(today_tr),
                "gross_pnl": round(g_day, 2), "charges": round(c_day, 2), "net_pnl": round(n_day, 2),
                "ce_net": round(ce_day, 2), "pe_net": round(pe_day, 2),
                "rolling10_ce_net": round(r_ce, 2), "rolling10_pe_net": round(r_pe, 2),
            }
            if self.mode == "LIVE_REAL":
                entry_rec["broker_verified"] = broker_verified
                entry_rec["open_bot_qty"] = open_bot_qty
            hist.append(entry_rec)
            kb["daily_telemetry"] = hist[-60:]
            save_symbol_knowledge(kb)

            msg = (f"📊 [EOD SELF-AUDIT {today_str}] {len(today_tr)} slices | Gross ₹{g_day:+.2f} | "
                   f"Charges ₹{c_day:.2f} | Net ₹{n_day:+.2f} (CE ₹{ce_day:+.2f} / PE ₹{pe_day:+.2f}) | "
                   f"10D Rolling CE ₹{r_ce:+.2f} / PE ₹{r_pe:+.2f}")
            self.add_log(msg)
            send_telegram_alert(
                f"📊 <b>EOD SELF-AUDIT ({today_str})</b>\n"
                f"Mode: {self.mode} | Slices: {len(today_tr)}\n"
                f"Gross: ₹{g_day:+.2f} | Charges: ₹{c_day:.2f} | <b>Net: ₹{n_day:+.2f}</b>\n"
                f"10-Day Rolling Net: CE ₹{r_ce:+.2f} | PE ₹{r_pe:+.2f}"
            )
        except Exception as e:
            self.add_log(f"⚠️ EOD Self-Audit error: {e}")

# Create a global LiveManager instance
live_manager = LiveManager()

class AutoPilotScheduler:
    def __init__(self, manager):
        self.live_manager = manager
        self.running = False
        self.thread = None
        self.manually_stopped_today = False
        self.last_checked_date = None
        self.last_holiday_logged = None
        self.preflight_checked_date = None

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._scheduler_loop, daemon=True)
            self.thread.start()
            print("Auto-Pilot Scheduler thread started.")

    def stop(self):
        self.running = False

    def _scheduler_loop(self):
        ist = pytz.timezone('Asia/Kolkata')
        while self.running:
            try:
                config = load_strategy_config()
                is_auto_pilot = config.get("auto_pilot", False)
                
                now = datetime.datetime.now(ist)
                current_date = now.date()
                current_time = now.time()
                
                # Reset manual override at midnight
                if self.last_checked_date != current_date:
                    self.manually_stopped_today = False
                    self.last_checked_date = current_date
                
                is_trading_day, day_reason = get_market_day_status(now)
                
                if not is_trading_day:
                    if self.last_holiday_logged != current_date:
                        self.live_manager.add_log(f"[Auto-Pilot] {day_reason} detected ({current_date}). Trading engine will remain inactive.")
                        self.last_holiday_logged = current_date
                        self.live_manager.broadcast({"event": "market_status", "status": f"CLOSED ({day_reason})", "reason": day_reason})
                    
                    if self.live_manager.status in ["RUNNING", "FEED_DISRUPTED", "AWAITING_TOKEN"]:
                        self.live_manager.add_log(f"[Auto-Pilot] {day_reason} detected. Auto-stopping trading engine...")
                        self.live_manager.stop()
                        self.manually_stopped_today = False
                    
                    time.sleep(10.0)
                    continue

                if is_auto_pilot and is_trading_day:
                    # Pre-flight diagnostic (09:15 - 09:28 IST): retry every 30s if still waiting on token
                    if datetime.time(9, 15) <= current_time < datetime.time(9, 28):
                        if self.preflight_checked_date != current_date:
                            now_mono = time.monotonic()
                            last_att = getattr(self.live_manager, '_last_preflight_attempt_mono', 0.0)
                            if (now_mono - last_att) >= 30.0:
                                self.live_manager._last_preflight_attempt_mono = now_mono
                                if self.live_manager.preflight_health_check(now):
                                    self.preflight_checked_date = current_date

                    start_time = datetime.time(9, 8)
                    stop_time = datetime.time(15, 30)
                    
                    if start_time <= current_time < stop_time:
                        thread_dead = (self.live_manager.thread is None or not self.live_manager.thread.is_alive())
                        if (self.live_manager.status == "STOPPED" or thread_dead) and not self.manually_stopped_today:
                            self.live_manager.add_log("[Auto-Pilot] Scheduled start time reached (09:08 - 15:30 IST). Auto-starting trading engine...")
                            self.live_manager.start(
                                mode=config.get("mode", "LIVE"),
                                capital=config.get("capital", 500000.0),
                                strategy_type=config.get("strategy_type", "BOTH"),
                                strike_offset_pe=config.get("strike_offset_pe", 100),
                                strike_offset_ce=config.get("strike_offset_ce", -100),
                                entry_discount=config.get("entry_discount", 10.0),
                                lot_1_target=config.get("lot_1_target", 40.0),
                                max_reentries=config.get("max_reentries", 5),
                                lot_size=config.get("lot_size", 65),
                                iv=config.get("iv", 15.0),
                                r=config.get("r", 7.0)
                            )
                        
                        # --- AUTONOMOUS WATCHDOG: Invariant Enforcement & Silent Tick Recovery ---
                        elif self.live_manager.status in ["RUNNING", "FEED_DISRUPTED"]:
                            # 1. Invariant Watchdog: 20s startup grace after 09:30 AM IST so strike selection + WS handshake finish cleanly
                            strikes_ready = (self.live_manager.strategy_state.get('PE', {}).get('strike') is not None
                                             or self.live_manager.strategy_state.get('CE', {}).get('strike') is not None)
                            if current_time >= datetime.time(9, 30, 20) and strikes_ready and not getattr(self.live_manager, '_sync_in_progress', False) and self.live_manager.mode in ["LIVE", "LIVE_REAL"]:
                                st_type = self.live_manager.strategy_type
                                check_legs = []
                                if st_type in ['PE_SELL', 'BOTH']:
                                    check_legs.append('PE')
                                if st_type in ['CE_SELL', 'BOTH']:
                                    check_legs.append('CE')
                                
                                selected_utc = getattr(self.live_manager, '_strikes_selected_utc', None)
                                since_sel = (datetime.datetime.now(datetime.timezone.utc) - selected_utc).total_seconds() if selected_utc else 999.0
                                for leg_type in check_legs:
                                    leg_state = self.live_manager.strategy_state.get(leg_type, {})
                                    leg_strike = leg_state.get('strike')
                                    needs_heal = leg_strike and (
                                        leg_state.get('day_high', 0.0) <= 0.0
                                        or (leg_state.get('price', 0.0) <= 0.0 and since_sel >= 25.0)
                                    )
                                    if needs_heal:
                                        self.live_manager.add_log(f"⚡ [Auto-Pilot Watchdog] Invariant breach detected on {leg_type} {leg_strike} (Day High: {leg_state.get('day_high')}, Price: {leg_state.get('price')}). Triggering autonomous recovery...")
                                        self.live_manager.autonomous_heal_strike(leg_type, leg_strike, now)
                                    if (leg_state.get('runaway_blocked') and not leg_state.get('runaway_hold_until')
                                            and leg_state.get('open_premium', 0.0) > 0
                                            and 0 < leg_state.get('price', 0.0) <= leg_state.get('open_premium', 0.0)):
                                        leg_state['runaway_blocked'] = False
                                        leg_state['above_entry_threshold'] = False
                                        self.live_manager.add_log(f"⚡ [Auto-Pilot Watchdog] Healed stale runaway_blocked on {leg_type} {leg_strike} (LTP ₹{leg_state.get('price'):.2f} <= open ₹{leg_state.get('open_premium'):.2f}).")
                                        record_runtime_anomaly("STALE_RUNAWAY_HEALED", {"leg": leg_type, "strike": leg_strike})
                                
                                # 2. Invariant Watchdog: Active WebSocket Tokens (skip while connecting within 10s handshake)
                                required_tokens = len(check_legs)
                                ws_age = time.time() - getattr(self.live_manager, '_ws_connecting_since', 0.0)
                                if len(self.live_manager.websocket_tokens) < required_tokens and ws_age >= 10.0:
                                    self.live_manager.add_log(f"⚡ [Auto-Pilot Watchdog] Missing WebSocket tokens ({len(self.live_manager.websocket_tokens)}/{required_tokens}). Re-resolving and arming...")
                                    self.live_manager._resolve_and_subscribe_tokens(now)

                            # 3. Heartbeat Watchdog: Silence detection (>60 seconds)
                            last_tick = self.live_manager.last_tick_time
                            if last_tick is not None and strikes_ready:
                                stale_seconds = (datetime.datetime.now(datetime.timezone.utc) - last_tick).total_seconds()
                                if stale_seconds > 60:
                                    self.live_manager.add_log(
                                        f"🔴 WATCHDOG: No successful tick in {int(stale_seconds)}s. "
                                        f"Attempting WebSocket token re-subscription to recover feed..."
                                    )
                                    try:
                                        ist_now = datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
                                        self.live_manager._resolve_and_subscribe_tokens(ist_now)
                                        self.live_manager.last_tick_time = datetime.datetime.now(datetime.timezone.utc)
                                    except Exception as w_ex:
                                        self.live_manager.add_log(f"Watchdog re-subscription failed: {w_ex}")
                    else:
                        # Outside trading hours: if running, auto-stop & ensure zero idle WebSocket leaks
                        if self.live_manager.status in ["RUNNING", "FEED_DISRUPTED", "AWAITING_TOKEN"]:
                            self.live_manager.add_log("[Auto-Pilot] Scheduled stop time reached (15:30 IST). Auto-stopping trading engine...")
                            self.live_manager.stop()
                            self.manually_stopped_today = False
                        elif getattr(self.live_manager, 'kws', None) is not None or getattr(self.live_manager, '_spawned_sockets', []):
                            with self.live_manager.lock:
                                self.live_manager._teardown_websocket()
            except Exception as e:
                print(f"Error in Auto-Pilot Scheduler loop: {e}")
            
            time.sleep(10.0)

# Instantiate the global scheduler
autopilot_scheduler = AutoPilotScheduler(live_manager)

