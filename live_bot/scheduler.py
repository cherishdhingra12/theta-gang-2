import datetime
import os
import sys
import threading
import time

import pytz

try:
    from nse_holidays import get_market_day_status, get_holiday_calendar_status
except ImportError:
    from live_bot.nse_holidays import get_market_day_status, get_holiday_calendar_status


def _lf():
    return sys.modules.get('live_feed') or sys.modules.get('live_bot.live_feed')


class AutoPilotScheduler:
    """Autonomous 09:08-15:30 scheduler, invariant Watchdog, broker-drift healer, and RAM monitor."""

    def __init__(self, manager):
        self.live_manager = manager
        self.running = False
        self.thread = None
        self.manually_stopped_today = False
        self.last_checked_date = None
        self.last_holiday_logged = None
        self.preflight_checked_date = None
        self._last_mem_check_mono = 0.0
        self._last_low_mem_alert_mono = 0.0
        self._last_broker_drift_mono = 0.0
        self._last_holiday_cov_warn_date = None

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._scheduler_loop, daemon=True)
            self.thread.start()
            print("Auto-Pilot Scheduler thread started.")

    def stop(self):
        self.running = False

    def _check_memory_pressure(self):
        now_m = time.monotonic()
        if (now_m - self._last_mem_check_mono) < 300.0:
            return
        self._last_mem_check_mono = now_m
        meminfo_path = "/proc/meminfo"
        if not os.path.exists(meminfo_path):
            return
        try:
            avail_kb = None
            with open(meminfo_path, 'r') as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        avail_kb = int(line.split()[1])
                        break
            if avail_kb is not None and avail_kb < 120 * 1024:
                avail_mb = round(avail_kb / 1024.0, 1)
                if (now_m - self._last_low_mem_alert_mono) >= 3600.0:
                    self._last_low_mem_alert_mono = now_m
                    lf = _lf()
                    self.live_manager.add_log(f"⚠️ [MEMORY WATCHDOG] Low system available RAM: {avail_mb:.1f} MiB (<120 MiB threshold).")
                    if lf is not None and hasattr(lf, 'record_runtime_anomaly'):
                        lf.record_runtime_anomaly("LOW_MEMORY_WARNING", {"mem_available_mb": avail_mb})
                    if lf is not None and hasattr(lf, 'send_telegram_alert'):
                        lf.send_telegram_alert(f"⚠️ <b>LOW VPS MEMORY WARNING</b>\nAvailable RAM: <b>{avail_mb:.1f} MiB</b>. Consider freeing memory before unattended live sessions.")
        except Exception:
            pass

    def _scheduler_loop(self):
        ist = pytz.timezone('Asia/Kolkata')
        while self.running:
            try:
                lf = _lf()
                config = lf.load_strategy_config() if (lf and hasattr(lf, 'load_strategy_config')) else {}
                is_auto_pilot = config.get("auto_pilot", False)

                now = datetime.datetime.now(ist)
                current_date = now.date()
                current_time = now.time()

                if self.last_checked_date != current_date:
                    self.manually_stopped_today = False
                    self.last_checked_date = current_date
                    if self._last_holiday_cov_warn_date is None or (current_date - self._last_holiday_cov_warn_date).days >= 7:
                        cov = get_holiday_calendar_status(now)
                        if cov.get("warnings"):
                            self._last_holiday_cov_warn_date = current_date
                            iso_y, iso_w, _ = current_date.isocalendar()
                            iso_week_tag = f"{iso_y}-W{iso_w:02d}"
                            target_years = cov.get("target_years", [])
                            already_recorded_week = False
                            if lf and hasattr(lf, 'load_symbol_knowledge'):
                                try:
                                    anoms = (lf.load_symbol_knowledge() or {}).get("anomalies", [])
                                    for a in anoms:
                                        if a.get("category") != "HOLIDAY_CALENDAR_UNVERIFIED":
                                            continue
                                        ts_str = str(a.get("timestamp", ""))[:10]
                                        same_week = (a.get("iso_week") == iso_week_tag)
                                        if not same_week and len(ts_str) == 10:
                                            try:
                                                ay, aw, _ = datetime.date.fromisoformat(ts_str).isocalendar()
                                                same_week = f"{ay}-W{aw:02d}" == iso_week_tag
                                            except Exception:
                                                same_week = False
                                        if same_week and a.get("years") == target_years:
                                            already_recorded_week = True
                                            break
                                except Exception:
                                    pass
                            warn_txt = " | ".join(cov["warnings"])
                            self.live_manager.add_log(f"⚠️ [HOLIDAY CALENDAR CHECK] {warn_txt}")
                            if not already_recorded_week:
                                if lf and hasattr(lf, 'record_runtime_anomaly'):
                                    lf.record_runtime_anomaly("HOLIDAY_CALENDAR_UNVERIFIED", {"years": target_years, "iso_week": iso_week_tag, "warnings": cov["warnings"]})
                                if lf and hasattr(lf, 'send_telegram_alert'):
                                    lf.send_telegram_alert(f"⚠️ <b>HOLIDAY CALENDAR ACTION NEEDED</b>\n{warn_txt}")

                self._check_memory_pressure()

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
                                r=config.get("r", 7.0),
                            )

                        elif self.live_manager.status in ["RUNNING", "FEED_DISRUPTED"]:
                            strikes_ready = (
                                self.live_manager.strategy_state.get('PE', {}).get('strike') is not None
                                or self.live_manager.strategy_state.get('CE', {}).get('strike') is not None
                            )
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
                                        if lf and hasattr(lf, 'record_runtime_anomaly'):
                                            lf.record_runtime_anomaly("STALE_RUNAWAY_HEALED", {"leg": leg_type, "strike": leg_strike})

                                required_tokens = len(check_legs)
                                ws_age = time.time() - getattr(self.live_manager, '_ws_connecting_since', 0.0)
                                if len(self.live_manager.websocket_tokens) < required_tokens and ws_age >= 10.0:
                                    self.live_manager.add_log(f"⚡ [Auto-Pilot Watchdog] Missing WebSocket tokens ({len(self.live_manager.websocket_tokens)}/{required_tokens}). Re-resolving and arming...")
                                    self.live_manager._resolve_and_subscribe_tokens(now)

                                now_m = time.monotonic()
                                if (self.live_manager.mode == "LIVE_REAL"
                                        and datetime.time(9, 31) <= current_time < datetime.time(15, 24)
                                        and (now_m - self._last_broker_drift_mono) >= 60.0
                                        and hasattr(self.live_manager, 'reconcile_live_broker_drift')):
                                    self._last_broker_drift_mono = now_m
                                    self.live_manager.reconcile_live_broker_drift(now)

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
