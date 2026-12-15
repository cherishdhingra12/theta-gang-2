import datetime
import json
import os
import sys
import threading
import time

import pytz

try:
    from storage import round_to_tick
except ImportError:
    from live_bot.storage import round_to_tick


def _lf():
    """Lookup live_feed module dynamically so existing unittest patches on live_feed.* resolve cleanly."""
    return sys.modules.get('live_feed') or sys.modules.get('live_bot.live_feed')


class KiteBrokerMixin:
    """Zerodha KiteConnect client, NFO instrument cache/symbol resolution, OMS orders, and margin math."""

    def _sleep(self, seconds):
        lf = _lf()
        if lf is not None and hasattr(lf, 'time'):
            lf.time.sleep(seconds)
        else:
            time.sleep(seconds)

    def _tg_alert(self, msg):
        lf = _lf()
        if lf is not None and hasattr(lf, 'send_telegram_alert'):
            lf.send_telegram_alert(msg)

    def _record_anomaly(self, category, details=None):
        lf = _lf()
        if lf is not None and hasattr(lf, 'record_runtime_anomaly'):
            lf.record_runtime_anomaly(category, details)

    def _load_cfg(self):
        lf = _lf()
        if lf is not None and hasattr(lf, 'load_strategy_config'):
            return lf.load_strategy_config()
        return {}

    def _load_kb(self):
        lf = _lf()
        if lf is not None and hasattr(lf, 'load_symbol_knowledge'):
            return lf.load_symbol_knowledge()
        return {"expiries": {}, "anomalies": []}

    def _save_kb(self, data):
        lf = _lf()
        if lf is not None and hasattr(lf, 'save_symbol_knowledge'):
            return lf.save_symbol_knowledge(data)
        return False

    def place_zerodha_order(self, symbol, transaction_type, quantity, order_type="MARKET", trigger_price=0.0, price=0.0, wait_polls=6):
        """
        Execute real Zerodha order placement for LIVE_REAL mode with 10 OPS throttle,
        SL-L buffer (compliance with disabled SL-M), and auto MPP (-1) on MARKET orders.
        """
        if not self.kite:
            self.add_log("🔴 Order placement failed: Zerodha client not connected.")
            return None

        try:
            tradingsymbol = symbol.split(":")[1] if ":" in symbol else symbol
            self._sleep(0.1)

            params = {
                "variety": self.kite.VARIETY_REGULAR,
                "exchange": self.kite.EXCHANGE_NFO,
                "tradingsymbol": tradingsymbol,
                "transaction_type": transaction_type,
                "quantity": int(quantity),
                "product": self.kite.PRODUCT_NRML,
                "order_type": order_type,
            }
            if order_type == "SL":
                trig = round_to_tick(trigger_price)
                params["trigger_price"] = trig
                buf_price = trig * (1.05 if transaction_type == "BUY" else 0.95) if price <= 0 else price
                params["price"] = round_to_tick(buf_price)
            elif order_type == "LIMIT":
                params["price"] = round_to_tick(price)
            elif order_type == "MARKET":
                params["market_protection"] = -1

            self.add_log(f"⚡ [REAL ORDER] Placing {transaction_type} {quantity} {tradingsymbol} ({order_type})...")
            order_id = self.kite.place_order(**params)
            self.add_log(f"✅ [REAL ORDER SUBMITTED] Order ID: {order_id}")

            last_avg_price = float(params.get("price", trigger_price) or 0.0)
            last_filled_qty = 0
            for attempt in range(int(wait_polls)):
                self._sleep(0.5)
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
                            self._tg_alert(f"🎯 <b>ORDER FILLED</b>\n{transaction_type} {quantity} {tradingsymbol}\nPrice: ₹{avg_price:.2f}\nOrder ID: {order_id}")
                            return {"order_id": order_id, "status": "COMPLETE", "filled_price": avg_price, "filled_quantity": filled_qty or int(quantity)}
                        elif status == "REJECTED":
                            reason = last_state.get("status_message", "Unknown error")
                            self.add_log(f"🔴 [ORDER REJECTED] {tradingsymbol}: {reason}")
                            self._tg_alert(f"🔴 <b>ORDER REJECTED</b>\n{tradingsymbol}: {reason}")
                            return {"order_id": order_id, "status": "REJECTED", "reason": reason, "filled_quantity": filled_qty}
                        elif status == "CANCELLED":
                            self.add_log(f"⚪ [ORDER CANCELLED] {tradingsymbol} Order ID: {order_id}")
                            return {"order_id": order_id, "status": "CANCELLED", "filled_price": avg_price, "filled_quantity": filled_qty}
                except Exception as ex:
                    print(f"Error checking order status on attempt {attempt+1}: {ex}")

            return {"order_id": order_id, "status": "OPEN", "filled_price": last_avg_price, "filled_quantity": last_filled_qty}
        except Exception as e:
            self.add_log(f"🔴 [ORDER ERROR] {e}")
            self._tg_alert(f"🚨 <b>ORDER FAILURE</b>\nSymbol: {symbol}\nError: {e}")
            return None

    def cancel_zerodha_order(self, order_id):
        """Cancel an open/pending order on Zerodha."""
        if not self.kite or not order_id:
            return False
        try:
            self._sleep(0.1)
            self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id)
            self.add_log(f"🗑️ [CANCEL ORDER] Cancelled Zerodha order ID: {order_id}")
            return True
        except Exception as e:
            self.add_log(f"⚠️ Notice cancelling order {order_id}: {e}")
            return False

    def modify_zerodha_sl_order(self, order_id, trigger_price, quantity=None, price=0.0):
        """Modify an existing exchange SL-L order trigger, limit, and optionally quantity."""
        if not self.kite or not order_id:
            return False
        try:
            self._sleep(0.1)
            trig = round_to_tick(trigger_price)
            lim = round_to_tick(price if price > 0 else (trig * 1.05))
            kwargs = {
                "variety": self.kite.VARIETY_REGULAR,
                "order_id": order_id,
                "trigger_price": trig,
                "price": lim,
            }
            if quantity is not None:
                kwargs["quantity"] = int(quantity)
            self.kite.modify_order(**kwargs)
            self.add_log(f"🔄 [MODIFY SL ORDER] Updated Order {order_id} -> Trigger: ₹{trig:.2f} (Limit: ₹{lim:.2f})")
            return True
        except Exception as e:
            self.add_log(f"⚠️ Error modifying SL order {order_id}: {e}")
            return False

    def place_zerodha_sl_order(self, symbol, quantity, trigger_price, price=0.0):
        """Place a hard Stop-Loss Limit (SL-L) order on Zerodha exchange with 1 fast rejection check."""
        return self.place_zerodha_order(symbol, "BUY", quantity, order_type="SL", trigger_price=trigger_price, price=price, wait_polls=1)

    def _get_order_snapshot(self, order_id):
        """Fetch latest status, filled quantity, and average price for a Zerodha order."""
        if not self.kite or not order_id:
            return None
        try:
            self._sleep(0.1)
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
        """Verify entry LIMIT order fill; cancel unfilled OPEN orders cleanly."""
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
        """Place BUY MARKET order and immediately sweep any unfilled residual once."""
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

    def _modify_limit_order_price(self, order_id, price):
        """Modify an open resting LIMIT entry order's price (rounded to 0.05 tick)."""
        if not self.kite or not order_id:
            return False
        try:
            self._sleep(0.1)
            lim = round_to_tick(price)
            self.kite.modify_order(
                variety=self.kite.VARIETY_REGULAR,
                order_id=order_id,
                order_type="LIMIT",
                price=lim,
            )
            self.add_log(f"🔄 [RESTING LIMIT UPDATED] Order {order_id} -> ₹{lim:.2f}")
            return True
        except Exception as e:
            self.add_log(f"⚠️ [RESTING LIMIT MODIFY NOTICE] Order {order_id}: {e}")
            return False

    def _arm_exchange_sl(self, opt_type, strike, qty, trigger_price, current_time, state):
        """Arm exchange SL-L order with 1 immediate retry; never stores a REJECTED/CANCELLED order ID."""
        if self.mode != "LIVE_REAL" or not self.kite or qty <= 0:
            return False
        symbol = self.get_option_symbol(strike, opt_type, current_time)
        trig = round_to_tick(trigger_price)
        for _ in range(2):
            sl_res = self.place_zerodha_sl_order(symbol, qty, trigger_price=trig)
            if sl_res and sl_res.get("order_id") and sl_res.get("status") not in ("REJECTED", "CANCELLED"):
                state['sl_order_id'] = sl_res["order_id"]
                self.add_log(f"🛡️ [HARD SL ARMED] {opt_type} {strike} SL-L Order {state['sl_order_id']} active on Zerodha exchange @ ₹{trig:.2f}")
                return True
        state['sl_order_id'] = None
        self.add_log(f"🚨 [SL_ARM_FAILED] Could not arm SL-L for {opt_type} {strike} ({qty} qty) @ ₹{trig:.2f}; BG sync will retry.")
        self._record_anomaly("SL_ARM_FAILED", {"leg": opt_type, "strike": strike, "qty": qty, "trigger": trig})
        self._tg_alert(f"🚨 <b>SL ARMING FAILED</b>\n{opt_type} {strike} ({qty} qty) @ ₹{trig:.2f} has no active exchange SL yet; auto-retry armed.")
        return False

    def _ensure_nfo_instruments(self):
        """Fetch and cache NIFTY derivative instruments from Zerodha NFO master (cached 4h, thread-safe)."""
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
        ref_dt = current_date
        if hasattr(current_date, 'date'):
            current_date = current_date.date()
        if self.cached_expiry and self.cached_expiry >= current_date:
            return self.cached_expiry

        if getattr(self, 'kite_configured', False) and getattr(self, 'kite', None) is not None:
            try:
                nifty_insts = self._ensure_nfo_instruments()
                if nifty_insts:
                    expiries = sorted({i['expiry'] for i in nifty_insts if i.get('expiry')})
                    valid_expiries = [e for e in expiries if (e if isinstance(e, datetime.date) else datetime.date.fromisoformat(str(e))) >= current_date]
                    if valid_expiries:
                        first_exp = valid_expiries[0]
                        self.cached_expiry = first_exp if isinstance(first_exp, datetime.date) else datetime.date.fromisoformat(str(first_exp))
                        self.add_log(f"Nearest Nifty expiry resolved from Zerodha: {self.cached_expiry}")
                        return self.cached_expiry
            except Exception as e:
                print(f"Error fetching expiry from Zerodha: {e}")

        try:
            nse_data = self.fetch_nse_option_chain()
            if nse_data:
                expiry_dates = nse_data.get('records', {}).get('expiryDates', [])
                if expiry_dates:
                    parsed = []
                    for estr in expiry_dates:
                        try:
                            parsed.append(datetime.datetime.strptime(estr, "%d-%b-%Y").date())
                        except Exception:
                            pass
                    valid = sorted([e for e in parsed if e >= current_date])
                    if valid:
                        self.cached_expiry = valid[0]
                        self.add_log(f"Nearest Nifty expiry resolved from NSE: {self.cached_expiry}")
                        return self.cached_expiry
        except Exception as e:
            print(f"Error fetching expiry from NSE: {e}")

        try:
            from nse_holidays import is_trading_holiday
        except ImportError:
            from live_bot.nse_holidays import is_trading_holiday
        days_to_tuesday = (1 - current_date.weekday()) % 7
        fallback_expiry = current_date + datetime.timedelta(days=days_to_tuesday)
        if fallback_expiry == current_date and hasattr(ref_dt, 'time') and ref_dt.time() >= datetime.time(15, 30):
            fallback_expiry += datetime.timedelta(days=7)
        while is_trading_holiday(fallback_expiry) or fallback_expiry.weekday() >= 5:
            fallback_expiry -= datetime.timedelta(days=1)
        self.cached_expiry = fallback_expiry
        self.add_log(f"Nearest Nifty expiry resolved via fallback (Tuesday cycle): {self.cached_expiry}")
        return self.cached_expiry

    def record_verified_symbol(self, expiry_str, strike, opt_type, tradingsymbol, method="DIRECT_MATCH"):
        """Save verified tradingsymbol syntax and expiry pattern into symbol_knowledge.json."""
        try:
            data = self._load_kb()
            data.setdefault("expiries", {})
            data.setdefault("anomalies", [])
            clean_sym = tradingsymbol.replace("NFO:", "")
            months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
            format_type = "MONTHLY" if any(m in clean_sym for m in months) else "WEEKLY"
            now_iso = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).isoformat()
            data["expiries"][expiry_str] = {
                "format": format_type,
                "example_symbol": clean_sym,
                "last_verified": now_iso,
                "method": method,
            }
            if method in ["PERMUTATION_PROBE", "FUZZY_MATCH"]:
                data["anomalies"].append({"timestamp": now_iso, "expiry": expiry_str, "method": method, "resolved_symbol": clean_sym})
                data["anomalies"] = data["anomalies"][-50:]
            self._save_kb(data)
        except Exception as e:
            print(f"Error recording verified symbol: {e}")

    def probe_symbol_permutations(self, strike, opt_type, expiry_date):
        """Test valid exchange candidate conventions live against Zerodha quotes."""
        if not getattr(self, 'kite', None):
            return None
        yy = str(expiry_date.year)[2:]
        months = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
        month_map = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}
        w_m_str = month_map.get(expiry_date.month, str(expiry_date.month))
        candidates = [
            f"NIFTY{yy}{months[expiry_date.month]}{int(strike)}{opt_type}",
            f"NIFTY{yy}{w_m_str}{expiry_date.day:02d}{int(strike)}{opt_type}",
        ]
        for delta in (-1, 1, -2, 2):
            alt_d = expiry_date + datetime.timedelta(days=delta)
            if alt_d.month == expiry_date.month:
                candidates.append(f"NIFTY{yy}{w_m_str}{alt_d.day:02d}{int(strike)}{opt_type}")
        tue_d = expiry_date + datetime.timedelta(days=(1 - expiry_date.weekday()) % 7)
        if tue_d != expiry_date:
            candidates.append(f"NIFTY{yy}{month_map.get(tue_d.month, str(tue_d.month))}{tue_d.day:02d}{int(strike)}{opt_type}")
        unique_candidates = list(dict.fromkeys(candidates))
        try:
            quotes = self.kite.quote([f"NFO:{c}" for c in unique_candidates])
            for c in unique_candidates:
                qkey = f"NFO:{c}"
                q_data = quotes.get(qkey)
                if q_data and (q_data.get("instrument_token") or "last_price" in q_data or "ohlc" in q_data):
                    self.record_verified_symbol(str(expiry_date), strike, opt_type, c, method="PERMUTATION_PROBE")
                    self.add_log(f"⚡ [Self-Healing] Discovered valid tradingsymbol via probe: {c}")
                    self._tg_alert(f"⚡ <b>AUTONOMOUS SELF-HEALING</b>\nDiscovered valid option symbol via probe: <code>{c}</code>\nSaved to persistent Knowledge Base.")
                    return qkey
        except Exception as e:
            self.add_log(f"⚠️ Permutation probe failed: {e}")
        return None

    def get_option_symbol(self, strike, opt_type, current_date):
        if hasattr(current_date, 'date'):
            current_date = current_date.date()
        expiry_date = self.get_nearest_nifty_expiry(current_date)
        exp_str = str(expiry_date)

        knowledge = self._load_kb()
        learned_exp = knowledge.get("expiries", {}).get(exp_str)
        if learned_exp and learned_exp.get("format"):
            yy = str(expiry_date.year)[2:]
            if learned_exp["format"] == "MONTHLY":
                months = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
                return f"NFO:NIFTY{yy}{months[expiry_date.month]}{int(strike)}{opt_type}"
            if learned_exp["format"] == "WEEKLY":
                month_map = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}
                return f"NFO:NIFTY{yy}{month_map.get(expiry_date.month, str(expiry_date.month))}{expiry_date.day:02d}{int(strike)}{opt_type}"

        if getattr(self, 'kite', None) is not None:
            insts = self._ensure_nfo_instruments()
            if insts:
                for inst in insts:
                    if inst.get("strike") == float(strike) and inst.get("instrument_type") == opt_type and str(inst.get("expiry")) == exp_str:
                        ts = inst.get("tradingsymbol")
                        if ts:
                            self.record_verified_symbol(exp_str, strike, opt_type, ts, method="DIRECT_MATCH")
                            return f"NFO:{ts}"
                fuzzy = []
                for inst in insts:
                    if inst.get("strike") == float(strike) and inst.get("instrument_type") == opt_type and inst.get("expiry"):
                        exp_v = inst["expiry"]
                        exp_dt = exp_v if isinstance(exp_v, datetime.date) else datetime.date.fromisoformat(str(exp_v))
                        delta_d = abs((exp_dt - expiry_date).days)
                        if delta_d <= 3 and exp_dt >= current_date:
                            fuzzy.append((delta_d, inst))
                if fuzzy:
                    fuzzy.sort(key=lambda x: x[0])
                    best = fuzzy[0][1]
                    ts = best.get("tradingsymbol")
                    if ts:
                        self.cached_expiry = best["expiry"] if isinstance(best["expiry"], datetime.date) else datetime.date.fromisoformat(str(best["expiry"]))
                        self.record_verified_symbol(exp_str, strike, opt_type, ts, method="FUZZY_MATCH")
                        self.add_log(f"⚡ [Self-Healing] Fuzzy matched holiday shifted expiry {self.cached_expiry} for {opt_type} {strike}: {ts}")
                        return f"NFO:{ts}"
                probed = self.probe_symbol_permutations(strike, opt_type, expiry_date)
                if probed:
                    return probed

        is_monthly = False
        cached_insts = getattr(self, 'cached_nfo_instruments', None)
        if cached_insts:
            other_exps = []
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
                    other_exps.append(exp)
            is_monthly = (len(other_exps) == 0)
        else:
            is_monthly = (expiry_date + datetime.timedelta(days=7)).month != expiry_date.month or expiry_date.day >= 23

        yy = str(expiry_date.year)[2:]
        if is_monthly:
            months = ["", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
            symbol = f"NIFTY{yy}{months[expiry_date.month]}{int(strike)}{opt_type}"
        else:
            month_map = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D"}
            symbol = f"NIFTY{yy}{month_map.get(expiry_date.month, str(expiry_date.month))}{expiry_date.day:02d}{int(strike)}{opt_type}"
        return f"NFO:{symbol}"

    def get_kite_client(self):
        config = self._load_cfg()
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

        oracle_url = os.getenv("ORACLE_SHARED_TOKEN_URL", "").strip()
        if oracle_url and not (access_token and token_date == today_str):
            try:
                import base64
                import urllib.request
                req = urllib.request.Request(oracle_url)
                creds = base64.b64encode(f"{os.getenv('BASIC_AUTH_USER', 'admin')}:{os.getenv('BASIC_AUTH_PASS', 'admin')}".encode("utf-8")).decode("utf-8")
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
                    self._record_anomaly("SHARED_TOKEN_RECOVERED", {"date": today_str, "waited_seconds": waited_s})
                    self.add_log(f"⚡ [Token Recovered] Consumed valid shared Zerodha token after {waited_s}s.")
                else:
                    self.add_log("Reusing valid Zerodha access token from Oracle VPS for today.")
                return k_client
            except Exception as e:
                if self._last_token_wait_log_mono is None or (now_mono - self._last_token_wait_log_mono) >= 30.0:
                    self._last_token_wait_log_mono = now_mono
                    self.add_log(f"Stored shared token rejected ({e}). Awaiting updated token from external refresher...")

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
            self._record_anomaly("SHARED_TOKEN_DELAYED", {"date": today_str, "time": now_ist.strftime("%H:%M:%S")})
            self._tg_alert(
                f"🚨 <b>SHARED TOKEN MISSING ({today_str})</b>\n"
                f"Theta Gang 2 is waiting at {now_ist.strftime('%H:%M:%S')} IST for ~/.kite_shared_token.json from the external token refresher."
            )
        return None

    def get_live_broker_margins(self):
        """Fetch live equity account balance & utilized margin from Zerodha Kite API (cached 30s)."""
        if self.mode != "LIVE_REAL" or not self.kite:
            return None
        now_ts = time.time()
        if getattr(self, '_cached_broker_margins', None) is not None and (now_ts - getattr(self, '_cached_broker_margins_time', 0.0)) < 30.0:
            return self._cached_broker_margins
        try:
            margins = self.kite.margins('equity')
            if margins:
                avail_d = margins.get('available', {})
                util_d = margins.get('utilised', {})
                avail = float(avail_d.get('live_balance', 0.0) or avail_d.get('cash', 0.0))
                used = float(util_d.get('debits', 0.0) or (util_d.get('span', 0.0) + util_d.get('exposure', 0.0)))
                res = {"available": avail, "utilised": used, "total": avail + used}
                self._cached_broker_margins = res
                self._cached_broker_margins_time = now_ts
                return res
        except Exception as e:
            print(f"Error fetching live margins: {e}")
        return getattr(self, '_cached_broker_margins', None)

    def calculate_margins(self, current_time=None, extra_leg=None, extra_lots=0):
        """Calculate total required SPAN + Exposure margin (cached 15s)."""
        pe_pos = self.strategy_state.get('PE', {}).get('position')
        ce_pos = self.strategy_state.get('CE', {}).get('position')
        pe_lots = 2 if pe_pos == 'SHORT_2_LOTS' else (1 if pe_pos == 'SHORT_1_LOT' else 0)
        ce_lots = 2 if ce_pos == 'SHORT_2_LOTS' else (1 if ce_pos == 'SHORT_1_LOT' else 0)
        if extra_leg == 'PE':
            pe_lots = max(pe_lots, int(extra_lots))
        elif extra_leg == 'CE':
            ce_lots = max(ce_lots, int(extra_lots))
        if pe_lots == 0 and ce_lots == 0:
            return 0.0, 0.0

        lot_size = self.lot_size
        cache_key = (pe_lots, ce_lots, lot_size, self.strategy_state.get('PE', {}).get('strike'), self.strategy_state.get('CE', {}).get('strike'))
        now_ts = time.time()
        if (getattr(self, '_cached_calculated_margins', None) is not None
                and getattr(self, '_cached_calculated_margins_key', None) == cache_key
                and (now_ts - getattr(self, '_cached_calculated_margins_time', 0.0)) < 15.0):
            return self._cached_calculated_margins

        if current_time is None:
            current_time = self.get_current_time()

        if self.kite is not None:
            try:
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
                                "trigger_price": 0,
                            })
                if params:
                    res = self.kite.basket_order_margins(params)
                    final_total = float((res.get("final") or {}).get("total", 0.0) or 0.0)
                    init_total = float((res.get("initial") or {}).get("total", 0.0) or 0.0)
                    margin_required = final_total if final_total > 0 else init_total
                    if margin_required > 0:
                        margin_res = (round(margin_required, 2), round(margin_required * 1.20, 2))
                        self._cached_calculated_margins = margin_res
                        self._cached_calculated_margins_time = now_ts
                        self._cached_calculated_margins_key = cache_key
                        self._last_basket_initial_margin = round(init_total, 2)
                        self._last_basket_initial_key = cache_key
                        return margin_res
            except Exception as e:
                print(f"Error fetching margins from Zerodha API: {e}. Using fallback calculation.")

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
        self._last_basket_initial_margin = 0.0
        self._last_basket_initial_key = cache_key
        return margin_res

    def estimate_strategy_margin_fallback(self, strategy_type=None, lot_size=None, ref_dt=None):
        """Return expiry- & strategy-aware baseline (required_margin, hedging_benefit, is_expiry_day)."""
        st_type = str(strategy_type or getattr(self, 'strategy_type', 'BOTH') or 'BOTH')
        ls = int(lot_size or getattr(self, 'lot_size', 65) or 65)
        scale = ls / 65.0
        cur_dt = ref_dt or self.get_current_time()
        nearest_exp = self.get_nearest_nifty_expiry(cur_dt) if hasattr(self, 'get_nearest_nifty_expiry') else None
        ref_d = cur_dt.date() if isinstance(cur_dt, datetime.datetime) else cur_dt
        exp_d = nearest_exp.date() if isinstance(nearest_exp, datetime.datetime) else nearest_exp
        is_expiry_day = bool(exp_d and ref_d and exp_d == ref_d)
        single_only = st_type in ('PE_SELL', 'CE_SELL')

        if is_expiry_day:
            # Calibrated against live Zerodha Expiry-Day ELM basket quotes
            single_leg_2l = 453000.0 * scale
            strangle_hedged = 578750.0 * scale
            strangle_unhedged = single_leg_2l * 2.0
        else:
            span_per_lot = 135000.0 * scale
            exp_per_lot = 35000.0 * scale
            single_leg_2l = (span_per_lot + exp_per_lot) * 2.0
            strangle_hedged = (span_per_lot * 2.0) + (exp_per_lot * 4.0)
            strangle_unhedged = single_leg_2l * 2.0

        req_margin = single_leg_2l if single_only else strangle_hedged
        hedge_benefit = 0.0 if single_only else max(0.0, strangle_unhedged - strangle_hedged)
        return round(req_margin, 2), round(hedge_benefit, 2), is_expiry_day

    def get_margin_metrics(self, config_override=None):
        """Calculate real-time Zerodha Margin metrics and Hedging benefits."""
        eff_cfg = config_override if isinstance(config_override, dict) else {}
        eff_mode = str(eff_cfg.get('mode', self.mode) or self.mode)
        eff_cap = float(eff_cfg.get('capital', self.capital) or self.capital)
        eff_st_type = str(eff_cfg.get('strategy_type', getattr(self, 'strategy_type', 'BOTH')) or 'BOTH')
        eff_lot_size = int(eff_cfg.get('lot_size', self.lot_size) or self.lot_size)

        metrics = {
            "mode": eff_mode,
            "is_real_account": (eff_mode == "LIVE_REAL" and self.kite is not None),
            "utilized_margin": 0.0,
            "available_margin": round(eff_cap, 2),
            "total_account_balance": round(eff_cap + self.realized_pnl - getattr(self, 'realized_charges', 0.0), 2),
            "max_strategy_required_margin": 0.0,
            "hedging_benefit_amount": 0.0,
            "utilization_pct": 0.0,
        }
        try:
            cur_dt = self.get_current_time()
            cur_date_str = cur_dt.strftime('%Y-%m-%d') if hasattr(cur_dt, 'strftime') else str(cur_dt)[:10]
            hedged_max, hedge_ben_est, _is_exp = self.estimate_strategy_margin_fallback(eff_st_type, eff_lot_size, cur_dt)
            metrics["max_strategy_required_margin"] = hedged_max
            metrics["hedging_benefit_amount"] = hedge_ben_est

            span_per_lot = 135000.0 * (eff_lot_size / 65.0)
            exp_per_lot = 35000.0 * (eff_lot_size / 65.0)
            single_leg_margin = span_per_lot + exp_per_lot

            if getattr(self, 'kite', None) is not None:
                try:
                    pe_k = (self.strategy_state.get('PE') or {}).get('strike')
                    ce_k = (self.strategy_state.get('CE') or {}).get('strike')
                    if not pe_k or not ce_k:
                        spot_est = float(getattr(self, 'spot_price', 0.0) or 0.0)
                        if spot_est <= 0:
                            q_spot = self.kite.quote(["NSE:NIFTY 50"])
                            spot_est = float((q_spot.get("NSE:NIFTY 50") or {}).get("last_price", 0.0) or 0.0)
                        if spot_est > 0:
                            from engine import round_to_nearest_strike
                            pe_k = pe_k or round_to_nearest_strike(spot_est + getattr(self, 'strike_offset_pe', 100))
                            ce_k = ce_k or round_to_nearest_strike(spot_est + getattr(self, 'strike_offset_ce', -100))
                    flat_key = (cur_date_str, eff_st_type, eff_lot_size, pe_k, ce_k)
                    now_ts = time.time()
                    cached_flat = getattr(self, '_cached_flat_strategy_margin', None)
                    if cached_flat and getattr(self, '_cached_flat_strategy_margin_key', None) == flat_key and (now_ts - getattr(self, '_cached_flat_strategy_margin_time', 0.0)) < 300.0:
                        metrics["max_strategy_required_margin"], metrics["hedging_benefit_amount"] = cached_flat
                    else:
                        full_legs = []
                        if eff_st_type in ('PE_SELL', 'BOTH') and pe_k:
                            full_legs.append(('PE', pe_k))
                        if eff_st_type in ('CE_SELL', 'BOTH') and ce_k:
                            full_legs.append(('CE', ce_k))
                        full_orders = []
                        for opt, k in full_legs:
                            sym = self.get_option_symbol(k, opt, cur_dt)
                            if sym:
                                full_orders.append({
                                    "exchange": "NFO", "tradingsymbol": sym.replace("NFO:", ""),
                                    "transaction_type": "SELL", "variety": "regular",
                                    "product": "NRML", "order_type": "MARKET", "quantity": 2 * eff_lot_size,
                                })
                        if full_orders:
                            bm_full = self.kite.basket_order_margins(full_orders)
                            if isinstance(bm_full, dict):
                                fin_full = float((bm_full.get('final') or {}).get('total', 0.0) or 0.0)
                                ini_full = float((bm_full.get('initial') or {}).get('total', 0.0) or 0.0)
                                req_full = round(fin_full if fin_full > 0 else ini_full, 2)
                                if req_full > 0:
                                    hedge_ben = round(max(0.0, ini_full - req_full), 2)
                                    metrics["max_strategy_required_margin"] = req_full
                                    metrics["hedging_benefit_amount"] = hedge_ben
                                    self._cached_flat_strategy_margin = (req_full, hedge_ben)
                                    self._cached_flat_strategy_margin_key = flat_key
                                    self._cached_flat_strategy_margin_time = now_ts
                                    try:
                                        lf_mod = _lf()
                                        last_p = getattr(self, '_last_persisted_margin_snap', None)
                                        if lf_mod and last_p != (cur_date_str, eff_st_type, eff_lot_size, req_full):
                                            sk = lf_mod.load_symbol_knowledge()
                                            sk['last_margin_snapshot'] = {
                                                'date': cur_date_str,
                                                'strategy_type': eff_st_type,
                                                'lot_size': eff_lot_size,
                                                'required_margin': req_full,
                                                'hedging_benefit': hedge_ben,
                                            }
                                            lf_mod.save_symbol_knowledge(sk)
                                            self._last_persisted_margin_snap = (cur_date_str, eff_st_type, eff_lot_size, req_full)
                                    except Exception:
                                        pass
                except Exception:
                    pass
            else:
                try:
                    lf_mod = _lf()
                    snap = ((lf_mod.load_symbol_knowledge() or {}) if lf_mod else {}).get('last_margin_snapshot') or {}
                    if (
                        snap.get('date') == cur_date_str
                        and snap.get('strategy_type') == eff_st_type
                        and int(snap.get('lot_size', 0) or 0) == eff_lot_size
                        and float(snap.get('required_margin', 0.0) or 0.0) > 0
                    ):
                        metrics["max_strategy_required_margin"] = round(float(snap['required_margin']), 2)
                        metrics["hedging_benefit_amount"] = round(float(snap.get('hedging_benefit', 0.0) or 0.0), 2)
                except Exception:
                    pass

            if self.mode == "LIVE_REAL" and self.kite is not None:
                try:
                    margins = self.kite.margins('equity')
                    if margins:
                        utilised = margins.get('utilised', {})
                        available = margins.get('available', {})
                        used = float(utilised.get('debits', 0.0) or (utilised.get('span', 0.0) + utilised.get('exposure', 0.0)))
                        avail_cash = float(available.get('live_balance', 0.0) or available.get('cash', 0.0))
                        metrics["utilized_margin"] = round(used, 2)
                        metrics["available_margin"] = round(avail_cash, 2)
                        metrics["total_account_balance"] = round(margins.get('net', 0.0) or (used + avail_cash), 2)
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
                    for opt, lots in (('PE', pe_lots), ('CE', ce_lots)):
                        k = self.strategy_state.get(opt, {}).get('strike')
                        if lots > 0 and k:
                            sym = self.get_option_symbol(k, opt, current_time)
                            if sym:
                                orders.append({
                                    "exchange": "NFO", "tradingsymbol": sym.replace("NFO:", ""),
                                    "transaction_type": "SELL", "variety": "regular",
                                    "product": "NRML", "order_type": "MARKET", "quantity": lots * self.lot_size,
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
                pe_span, ce_span = span_per_lot * pe_lots, span_per_lot * ce_lots
                pe_exp, ce_exp = exp_per_lot * pe_lots, exp_per_lot * ce_lots
                utilized = max(pe_span, ce_span) + pe_exp + ce_exp
                metrics["hedging_benefit_amount"] = round(((pe_span + pe_exp) + (ce_span + ce_exp)) - utilized, 2)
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
