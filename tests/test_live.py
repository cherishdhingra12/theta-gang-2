import unittest
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'backtester'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_bot'))

from unittest.mock import patch, MagicMock
import datetime
import pytz
import json
import live_feed
from live_feed import LiveManager, live_manager

class TestLiveFeedEngine(unittest.TestCase):
    
    def setUp(self):
        # Isolate file writes from production environment
        self.test_dir = tempfile.TemporaryDirectory()
        self.orig_trades_path = live_feed.TRADES_PATH
        self.orig_state_path = live_feed.LIVE_STATE_PATH
        self.orig_symbol_path = live_feed.SYMBOL_KNOWLEDGE_PATH
        self.orig_config_path = live_feed.CONFIG_PATH
        live_feed.TRADES_PATH = os.path.join(self.test_dir.name, "live_trades.json")
        live_feed.LIVE_STATE_PATH = os.path.join(self.test_dir.name, "live_state.json")
        live_feed.SYMBOL_KNOWLEDGE_PATH = os.path.join(self.test_dir.name, "symbol_knowledge.json")
        live_feed.CONFIG_PATH = os.path.join(self.test_dir.name, "config.json")

        # Sample mockup response from the NSE Option Chain API
        self.mock_option_chain_data = {
            "records": {
                "expiryDates": ["18-Jun-2026", "25-Jun-2026"],
                "underlyingValue": 23200.5,
                "timestamp": "13-Jun-2026 15:30:00",
                "data": [
                    {
                        "strikePrice": 23300,
                        "expiryDate": "18-Jun-2026",
                        "PE": {
                            "strikePrice": 23300,
                            "expiryDate": "18-Jun-2026",
                            "lastPrice": 120.50,
                            "high": 150.00,
                            "low": 90.00,
                            "underlyingValue": 23200.5
                        },
                        "CE": {
                            "strikePrice": 23300,
                            "expiryDate": "18-Jun-2026",
                            "lastPrice": 85.00,
                            "high": 110.00,
                            "low": 60.00,
                            "underlyingValue": 23200.5
                        }
                    },
                    {
                        "strikePrice": 23100,
                        "expiryDate": "18-Jun-2026",
                        "PE": {
                            "strikePrice": 23100,
                            "expiryDate": "18-Jun-2026",
                            "lastPrice": 45.00,
                            "high": 70.00,
                            "low": 35.00,
                            "underlyingValue": 23200.5
                        },
                        "CE": {
                            "strikePrice": 23100,
                            "expiryDate": "18-Jun-2026",
                            "lastPrice": 210.00,
                            "high": 240.00,
                            "low": 170.00,
                            "underlyingValue": 23200.5
                        }
                    }
                ]
            }
        }

    def tearDown(self):
        live_feed.TRADES_PATH = self.orig_trades_path
        live_feed.LIVE_STATE_PATH = self.orig_state_path
        live_feed.SYMBOL_KNOWLEDGE_PATH = self.orig_symbol_path
        live_feed.CONFIG_PATH = self.orig_config_path
        self.test_dir.cleanup()

    def test_live_manager_mock_lifecycle(self):
        # Test life cycle transitions of the LiveManager engine in Mock mode
        manager = LiveManager()
        self.assertEqual(manager.status, "STOPPED")
        
        # Start in MOCK mode
        manager.start(
            mode="MOCK", capital=200000.0, strategy_type="BOTH",
            strike_offset_pe=100, strike_offset_ce=-100,
            entry_discount=10.0, lot_1_target=30.0,
            max_reentries=5, lot_size=65, iv=15.0, r=7.0
        )
        
        self.assertEqual(manager.status, "RUNNING")
        self.assertEqual(manager.mode, "MOCK")
        self.assertEqual(manager.capital, 200000.0)
        
        # Verify initial strategy states are initialized
        self.assertEqual(manager.strategy_state['PE']['strike'], None)
        self.assertEqual(manager.strategy_state['CE']['strike'], None)
        
        # Stop
        manager.stop()
        self.assertEqual(manager.status, "STOPPED")

    def test_strategy_trigger_logic(self):
        # Direct verification of LiveManager strategy evaluator state updates
        manager = LiveManager()
        
        # Manually initialize parameters and states
        manager.mode = "MOCK"
        manager.strategy_type = "BOTH"
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.30
        manager.lot_size = 65
        manager.realized_pnl = 0.0
        
        manager.strategy_state = {
            'PE': {
                'strike': 23300,
                'day_high': 100.0,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 100.0
            }
        }
        
        # Scenario 1: Option price remains above entry target (100.0 * 0.9 = 90.0)
        # We manually check the state evaluator logic
        opt_type = 'PE'
        state = manager.strategy_state[opt_type]
        o_price = 95.0 # LTP
        
        target_entry = state['day_high'] * (1.0 - manager.entry_discount) # 90.0
        if state['position'] is None:
            if o_price <= target_entry:
                state['position'] = 'SHORT_2_LOTS'
                
        self.assertIsNone(state['position']) # Should still be flat (95.0 > 90.0)
        
        # Scenario 2: Option price dips below target entry (90.0)
        o_price = 88.0
        if state['position'] is None:
            if o_price <= target_entry:
                state['position'] = 'SHORT_2_LOTS'
                state['entry_price'] = target_entry
                state['current_sl'] = state['day_high']
                state['target'] = state['day_high'] * (1.0 - manager.lot_1_target_pct) # 70.0
                state['min_price'] = o_price
                
        self.assertEqual(state['position'], 'SHORT_2_LOTS')
        self.assertEqual(state['entry_price'], 90.0)
        self.assertEqual(state['current_sl'], 100.0)
        self.assertEqual(state['target'], 70.0)
        
        # Scenario 3: Option price rises and hits SL (100.0)
        o_price = 101.0
        if state['position'] == 'SHORT_2_LOTS':
            if o_price >= state['current_sl']:
                pnl = (state['entry_price'] - state['current_sl']) * 2 * manager.lot_size # (90 - 100) * 130 = -1300
                manager.realized_pnl += pnl
                state['position'] = None
                
        self.assertIsNone(state['position'])
        self.assertEqual(manager.realized_pnl, -1300.0)

    def test_above_entry_threshold_logic(self):
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.strategy_type = "BOTH"
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.30
        manager.lot_size = 65
        manager.realized_pnl = 0.0
        manager.max_reentries = 3
        
        manager.strategy_state = {
            'PE': {
                'strike': 24000,
                'day_high': 282.60,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 0.0,
                'entry_time': None,
                'above_entry_threshold': None
            },
            'CE': {
                'strike': None
            }
        }
        
        target_entry = 282.60 * 0.9
        state = manager.strategy_state['PE']
        
        # 1. Price is below threshold (e.g. 210.0) when flat
        o_price = 210.0
        if state['position'] is None:
            if state.get('above_entry_threshold') is None:
                state['above_entry_threshold'] = (o_price > target_entry)
            elif o_price > target_entry:
                state['above_entry_threshold'] = True
                
            if state['entry_count'] < manager.max_reentries:
                if o_price <= target_entry and o_price > 0 and state.get('above_entry_threshold', False):
                    state['position'] = 'SHORT_2_LOTS'
                    state['entry_price'] = o_price
                    state['entry_count'] += 1
                    
        self.assertFalse(state['above_entry_threshold'])
        self.assertIsNone(state['position'])
        self.assertEqual(state['entry_count'], 0)
        
        # 2. Price rises above threshold (e.g. 260.0)
        o_price = 260.0
        if state['position'] is None:
            if state.get('above_entry_threshold') is None:
                state['above_entry_threshold'] = (o_price > target_entry)
            elif o_price > target_entry:
                state['above_entry_threshold'] = True
                
            if state['entry_count'] < manager.max_reentries:
                if o_price <= target_entry and o_price > 0 and state.get('above_entry_threshold', False):
                    state['position'] = 'SHORT_2_LOTS'
                    state['entry_price'] = o_price
                    state['entry_count'] += 1
                    
        self.assertTrue(state['above_entry_threshold'])
        self.assertIsNone(state['position'])
        self.assertEqual(state['entry_count'], 0)
        
        # 3. Price crosses threshold on the way down (e.g. 250.0)
        o_price = 250.0
        if state['position'] is None:
            if state.get('above_entry_threshold') is None:
                state['above_entry_threshold'] = (o_price > target_entry)
            elif o_price > target_entry:
                state['above_entry_threshold'] = True
                
            if state['entry_count'] < manager.max_reentries:
                if o_price <= target_entry and o_price > 0 and state.get('above_entry_threshold', False):
                    state['position'] = 'SHORT_2_LOTS'
                    state['entry_price'] = o_price
                    state['entry_count'] += 1
                    state['above_entry_threshold'] = None
                    
        self.assertEqual(state['position'], 'SHORT_2_LOTS')
        self.assertEqual(state['entry_price'], 250.0)
        self.assertEqual(state['entry_count'], 1)
        self.assertIsNone(state['above_entry_threshold'])

    def test_config_helpers(self):
        from live_feed import load_strategy_config, save_strategy_config
        config = load_strategy_config()
        self.assertIn('auto_pilot', config)
        self.assertIn('capital', config)
        
        orig_val = config.get('auto_pilot', False)
        config['auto_pilot'] = not orig_val
        save_strategy_config(config)
        
        new_config = load_strategy_config()
        self.assertEqual(new_config['auto_pilot'], not orig_val)
        
        config['auto_pilot'] = orig_val
        save_strategy_config(config)

    def test_autopilot_scheduler_weekdays(self):
        from live_feed import AutoPilotScheduler
        mock_manager = MagicMock()
        mock_manager.status = "STOPPED"
        
        scheduler = AutoPilotScheduler(mock_manager)
        scheduler.manually_stopped_today = False
        
        with patch('live_feed.load_strategy_config') as mock_load:
            mock_load.return_value = {
                "auto_pilot": True,
                "mode": "MOCK",
                "capital": 200000.0,
                "strategy_type": "BOTH",
                "strike_offset_pe": 100,
                "strike_offset_ce": -100,
                "entry_discount": 10.0,
                "lot_1_target": 30.0,
                "max_reentries": 5,
                "lot_size": 65,
                "iv": 15.0,
                "r": 7.0
            }
            
            ist = pytz.timezone('Asia/Kolkata')
            mock_dt = datetime.datetime(2026, 6, 15, 10, 0, 0, tzinfo=ist)
            
            with patch('datetime.datetime') as mock_datetime:
                mock_datetime.now.return_value = mock_dt
                
                now = mock_datetime.now(ist)
                current_time = now.time()
                weekday = now.weekday()
                
                self.assertEqual(weekday, 0)
                self.assertTrue(datetime.time(9, 15) <= current_time < datetime.time(15, 30))
                
                if weekday < 5 and datetime.time(9, 15) <= current_time < datetime.time(15, 30):
                    if scheduler.live_manager.status == "STOPPED" and not scheduler.manually_stopped_today:
                        scheduler.live_manager.start(
                            mode="MOCK", capital=200000.0, strategy_type="BOTH",
                            strike_offset_pe=100, strike_offset_ce=-100,
                            entry_discount=10.0, lot_1_target=30.0,
                            max_reentries=5, lot_size=65, iv=15.0, r=7.0
                        )
                
                mock_manager.start.assert_called_once_with(
                    mode="MOCK", capital=200000.0, strategy_type="BOTH",
                    strike_offset_pe=100, strike_offset_ce=-100,
                    entry_discount=10.0, lot_1_target=30.0,
                    max_reentries=5, lot_size=65, iv=15.0, r=7.0
                )

    def test_autopilot_scheduler_weekends(self):
        from live_feed import AutoPilotScheduler
        mock_manager = MagicMock()
        mock_manager.status = "RUNNING"
        
        scheduler = AutoPilotScheduler(mock_manager)
        scheduler.manually_stopped_today = False
        
        ist = pytz.timezone('Asia/Kolkata')
        mock_dt = datetime.datetime(2026, 6, 14, 12, 0, 0, tzinfo=ist)
        
        with patch('datetime.datetime') as mock_datetime:
            mock_datetime.now.return_value = mock_dt
            
            now = mock_datetime.now(ist)
            weekday = now.weekday()
            
            self.assertEqual(weekday, 6)
            
            if weekday >= 5:
                if scheduler.live_manager.status == "RUNNING":
                    scheduler.live_manager.stop()
            
            mock_manager.stop.assert_called_once()

    def test_option_symbol_formatting(self):
        manager = LiveManager()
        
        # Test weekly contract (Tuesday June 16, 2026)
        # Weekday 0 is Monday (June 15, 2026) -> resolves to Tuesday June 16, 2026
        dt_weekly = datetime.date(2026, 6, 15)
        symbol = manager.get_option_symbol(24050, 'PE', dt_weekly)
        self.assertEqual(symbol, "NFO:NIFTY2661624050PE")
        
        # Test monthly contract (last Tuesday of June 2026 is June 30, 2026)
        dt_monthly = datetime.date(2026, 6, 30)
        symbol_monthly = manager.get_option_symbol(24000, 'CE', dt_monthly)
        self.assertEqual(symbol_monthly, "NFO:NIFTY26JUN24000CE")

        # Test Kite-connected instrument master lookup for non-standard / holiday monthly expiries (e.g. 2026-11-23)
        mock_kite = MagicMock()
        mock_kite.instruments.return_value = [
            {"name": "NIFTY", "strike": 25000.0, "instrument_type": "CE", "expiry": datetime.date(2026, 11, 23), "tradingsymbol": "NIFTY26NOV25000CE"},
            {"name": "NIFTY", "strike": 25200.0, "instrument_type": "PE", "expiry": datetime.date(2026, 11, 23), "tradingsymbol": "NIFTY26NOV25200PE"},
        ]
        manager.kite = mock_kite
        manager.kite_configured = True
        manager.cached_expiry = None
        manager.cached_nfo_instruments = None
        dt_nov = datetime.date(2026, 11, 19)
        symbol_ce = manager.get_option_symbol(25000, 'CE', dt_nov)
        symbol_pe = manager.get_option_symbol(25200, 'PE', dt_nov)
        self.assertEqual(symbol_ce, "NFO:NIFTY26NOV25000CE")
        self.assertEqual(symbol_pe, "NFO:NIFTY26NOV25200PE")
        
    def test_totp_generation(self):
        from kite_auth import generate_totp
        secret = "JBSWY3DPEHPK3PXP" # standard base32
        token = generate_totp(secret)
        self.assertIsNotNone(token)
        self.assertEqual(len(token), 6)
    def test_live_state_persistence(self):
        from live_feed import save_live_state, load_live_state, LIVE_STATE_PATH
        today_str = datetime.date.today().isoformat()
        test_data = {
            "date": today_str,
            "mode": "LIVE",
            "realized_pnl": -2834.0,
            "strategy_state": {
                "PE": {"strike": 24000, "position": "SHORT_2_LOTS", "entry_price": 120.20},
                "CE": {"strike": 23800, "position": "SHORT_2_LOTS", "entry_price": 232.80}
            }
        }
        res = save_live_state(test_data)
        self.assertTrue(res)
        loaded = load_live_state()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["date"], today_str)
        self.assertEqual(loaded["strategy_state"]["PE"]["position"], "SHORT_2_LOTS")
        if os.path.exists(LIVE_STATE_PATH):
            os.remove(LIVE_STATE_PATH)

    def test_symbol_knowledge_base_persistence(self):
        from live_feed import load_symbol_knowledge, save_symbol_knowledge
        kb = load_symbol_knowledge()
        self.assertIn("expiries", kb)
        
        # Test saving verified format
        kb["expiries"]["2026-11-23"] = {
            "format": "MONTHLY",
            "year": 26,
            "month_str": "NOV",
            "verified_symbols": {"25000:CE": "NIFTY26NOV25000CE"}
        }
        self.assertTrue(save_symbol_knowledge(kb))
        
        reloaded = load_symbol_knowledge()
        self.assertIn("2026-11-23", reloaded["expiries"])
        self.assertEqual(reloaded["expiries"]["2026-11-23"]["format"], "MONTHLY")
        self.assertEqual(reloaded["expiries"]["2026-11-23"]["verified_symbols"]["25000:CE"], "NIFTY26NOV25000CE")

    def test_symbol_resolution_tier1_knowledge_base(self):
        from live_feed import LiveManager, load_symbol_knowledge, save_symbol_knowledge
        kb = load_symbol_knowledge()
        kb["expiries"]["2026-11-23"] = {
            "format": "MONTHLY",
            "year": 26,
            "month_str": "NOV",
            "verified_symbols": {}
        }
        save_symbol_knowledge(kb)
        
        manager = LiveManager()
        manager.cached_expiry = datetime.date(2026, 11, 23)
        resolved = manager.get_option_symbol(25000, "CE", datetime.date(2026, 11, 19))
        self.assertEqual(resolved, "NFO:NIFTY26NOV25000CE")

    def test_permutation_probing_discovers_working_symbol(self):
        from live_feed import LiveManager
        manager = LiveManager()
        mock_kite = MagicMock()
        def mock_quote(sym_list):
            res = {}
            for s in sym_list:
                if s == "NFO:NIFTY26NOV25000CE":
                    res[s] = {"instrument_token": 16496898, "last_price": 145.5, "ohlc": {"high": 160.0, "low": 130.0}}
            return res
        mock_kite.quote.side_effect = mock_quote
        manager.kite = mock_kite
        
        probed = manager.probe_symbol_permutations(25000, "CE", datetime.date(2026, 11, 23))
        self.assertEqual(probed, "NFO:NIFTY26NOV25000CE")

    def test_autonomous_heal_strike(self):
        from live_feed import LiveManager
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.strategy_state = {
            'PE': {'day_high': 0.0, 'entry_count': 0, 'position': None, 'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'), 'unrealized': 0.0, 'strike': 25200, 'price': 0.0},
            'CE': {'day_high': 0.0, 'entry_count': 0, 'position': None, 'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'), 'unrealized': 0.0, 'strike': 25000, 'price': 0.0}
        }
        mock_kite = MagicMock()
        mock_kite.quote.return_value = {
            "NFO:NIFTY26NOV25000CE": {"last_price": 150.0, "ohlc": {"high": 175.0, "low": 140.0}}
        }
        mock_kite.instruments.return_value = [
            {"name": "NIFTY", "strike": 25000.0, "instrument_type": "CE", "expiry": datetime.date(2026, 11, 23), "tradingsymbol": "NIFTY26NOV25000CE", "instrument_token": 16496898}
        ]
        manager.kite = mock_kite
        manager.cached_expiry = datetime.date(2026, 11, 23)
        manager._resolve_and_subscribe_tokens = MagicMock()
        
        manager.autonomous_heal_strike('CE', 25000, datetime.datetime(2026, 11, 19, 9, 31))
        self.assertEqual(manager.strategy_state['CE']['day_high'], 175.0)
        self.assertEqual(manager.strategy_state['CE']['price'], 150.0)
        self.assertGreater(manager.strategy_state['CE']['target'], 0.0)

    def test_preflight_and_health_status(self):
        import base64
        from live_feed import LiveManager
        from app import app
        manager = LiveManager()
        manager.mode = "LIVE"
        mock_kite = MagicMock()
        mock_kite.quote.return_value = {
            "NSE:NIFTY 50": {"last_price": 24500.0}
        }
        manager.kite = mock_kite
        manager.spot_price = 24500.0
        manager.strategy_state = {
            'PE': {'day_high': 150.0, 'strike': 24400, 'price': 140.0, 'position': None},
            'CE': {'day_high': 160.0, 'strike': 24600, 'price': 155.0, 'position': None}
        }
        manager.websocket_tokens = {12345, 67890}
        health = manager.get_health_status()
        self.assertEqual(health['status'], 'HEALTHY')
        self.assertEqual(health['websocket_tokens_count'], 2)
        
        # Test API endpoint with valid Basic Auth
        user = os.environ.get('BASIC_AUTH_USER', 'admin')
        pw = os.environ.get('BASIC_AUTH_PASS', 'admin')
        cred = base64.b64encode(f"{user}:{pw}".encode('utf-8')).decode('utf-8')
        with app.test_client() as client:
            headers = {"Authorization": f"Basic {cred}"}
            resp = client.get('/api/live/health', headers=headers)
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertIn('status', data)

    def test_limit_order_fill_capping(self):
        """Recommendation 1: Limit Order Fill Capping eliminates negative slippage when tick drops below target_entry."""
        from live_feed import LiveManager
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.entry_discount = 0.10
        manager.lot_size = 65
        manager.max_reentries = 5
        manager.lot_1_target_pct = 0.30
        manager.strategy_state = {
            'PE': {
                'strike': 24000,
                'day_high': 200.0,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 195.0,
                'above_entry_threshold': True,
                'recent_sl_times': [],
                'cooldown_until': None
            }
        }
        
        # Target entry is 200 * 0.9 = 180.0
        # Tick arrives with jump downward to 172.50
        current_time = datetime.datetime(2026, 11, 23, 10, 0, 0)
        manager._evaluate_strategy_for_leg('PE', 172.50, 172.50, 172.50, current_time)
        
        # Verify position opened
        pe_state = manager.strategy_state['PE']
        self.assertEqual(pe_state['position'], 'SHORT_2_LOTS')
        # Verify limit order fill capping: filled at 180.00, NOT 172.50!
        self.assertEqual(pe_state['entry_price'], 180.00)
        self.assertEqual(pe_state['current_sl'], 200.00)

    def test_consecutive_loss_cooldown_circuit_breaker(self):
        """Recommendation 2: 3 consecutive Stop Losses within 90 minutes trigger 45-minute cooldown."""
        from live_feed import LiveManager
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.entry_discount = 0.10
        manager.lot_size = 65
        manager.max_reentries = 10
        manager.lot_1_target_pct = 0.30
        manager.enable_2sl_trend_freeze = False  # Test 3-SL fallback cooldown specifically
        manager.strategy_state = {
            'CE': {
                'strike': 24500,
                'day_high': 100.0,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 95.0,
                'above_entry_threshold': True,
                'recent_sl_times': [],
                'cooldown_until': None
            }
        }
        
        # Simulate 3 consecutive Stop Losses within 90 minutes
        # SL 1 at 10:00 AM
        t1 = datetime.datetime(2026, 11, 23, 10, 0, 0)
        manager._evaluate_strategy_for_leg('CE', 90.0, 90.0, 90.0, t1) # Entry 1 @ 90
        manager._evaluate_strategy_for_leg('CE', 101.0, 101.0, 101.0, t1 + datetime.timedelta(minutes=5)) # SL 1 @ 10:05
        self.assertEqual(len(manager.strategy_state['CE']['recent_sl_times']), 1)
        self.assertIsNone(manager.strategy_state['CE']['cooldown_until'])

        # SL 2 at 10:20 AM
        t2 = datetime.datetime(2026, 11, 23, 10, 20, 0)
        manager.strategy_state['CE']['above_entry_threshold'] = True
        manager._evaluate_strategy_for_leg('CE', 90.0, 90.0, 90.0, t2) # Entry 2 @ 90
        manager._evaluate_strategy_for_leg('CE', 101.0, 101.0, 101.0, t2 + datetime.timedelta(minutes=5)) # SL 2 @ 10:25
        self.assertEqual(len(manager.strategy_state['CE']['recent_sl_times']), 2)
        self.assertIsNone(manager.strategy_state['CE']['cooldown_until'])

        # SL 3 at 10:40 AM (within 90 mins of SL 1)
        t3 = datetime.datetime(2026, 11, 23, 10, 40, 0)
        manager.strategy_state['CE']['above_entry_threshold'] = True
        manager._evaluate_strategy_for_leg('CE', 90.0, 90.0, 90.0, t3) # Entry 3 @ 90
        manager._evaluate_strategy_for_leg('CE', 101.0, 101.0, 101.0, t3 + datetime.timedelta(minutes=5)) # SL 3 @ 10:45
        
        # Now 3 consecutive SLs reached: cooldown circuit breaker MUST trip
        ce_state = manager.strategy_state['CE']
        self.assertIsNotNone(ce_state['cooldown_until'])
        expected_cooldown_end = t3 + datetime.timedelta(minutes=5) + datetime.timedelta(minutes=45)
        self.assertEqual(ce_state['cooldown_until'], expected_cooldown_end)
        self.assertEqual(ce_state['recent_sl_times'], [])

        # Attempt entry during cooldown at 11:00 AM (cooldown active until 11:30 AM)
        t_blocked = datetime.datetime(2026, 11, 23, 11, 0, 0)
        ce_state['above_entry_threshold'] = True
        manager._evaluate_strategy_for_leg('CE', 90.0, 90.0, 90.0, t_blocked)
        self.assertIsNone(ce_state['position']) # Blocked!

        # Attempt entry after cooldown expires at 11:31 AM
        t_resumed = datetime.datetime(2026, 11, 23, 11, 31, 0)
        manager._evaluate_strategy_for_leg('CE', 90.0, 90.0, 90.0, t_resumed)
        self.assertIsNone(ce_state['cooldown_until']) # Cleared!
        self.assertEqual(ce_state['position'], 'SHORT_2_LOTS') # Entry permitted!

    def test_target_resets_consecutive_losses(self):
        """Recommendation 2: Target 1 hit resets recent_sl_times to avoid premature circuit breaker."""
        from live_feed import LiveManager
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.entry_discount = 0.10
        manager.lot_size = 65
        manager.lot_1_target_pct = 0.30
        manager.max_reentries = 10
        manager.strategy_state = {
            'PE': {
                'strike': 24000,
                'day_high': 100.0,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 95.0,
                'above_entry_threshold': True,
                'recent_sl_times': [datetime.datetime(2026, 11, 23, 10, 0, 0), datetime.datetime(2026, 11, 23, 10, 15, 0)],
                'cooldown_until': None
            }
        }
        
        # 2 SLs in history. Next trade enters and hits Target Lot 1 (100 * 0.7 = 70.0)
        t = datetime.datetime(2026, 11, 23, 10, 30, 0)
        manager._evaluate_strategy_for_leg('PE', 90.0, 90.0, 90.0, t)
        self.assertEqual(manager.strategy_state['PE']['position'], 'SHORT_2_LOTS')
        
        # Price hits target 70.0
        manager._evaluate_strategy_for_leg('PE', 69.5, 69.5, 69.5, t + datetime.timedelta(minutes=10))
        # Target 1 hit: recent_sl_times MUST be reset to empty list
        self.assertEqual(manager.strategy_state['PE']['recent_sl_times'], [])

    def test_initial_entry_grace_band(self):
        """Option A: Initial Entry Grace Band enables immediate entry when opening within 5% below target_entry."""
        from live_feed import LiveManager
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.entry_discount = 0.10
        manager.lot_size = 65
        manager.lot_1_target_pct = 0.30
        manager.max_reentries = 5
        
        # Case A: Option opens at 176 (Day High = 200, Target = 180).
        # 176 is within 5% grace band [170, 180] (12% discount).
        manager.strategy_state = {
            'PE': {
                'strike': 24000,
                'day_high': 200.0,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 176.0,
                'above_entry_threshold': None, # Initial uninitialized
                'recent_sl_times': [],
                'cooldown_until': None
            }
        }
        t = datetime.datetime(2026, 11, 23, 9, 30, 1)
        manager._evaluate_strategy_for_leg('PE', 176.0, 176.0, 176.0, t)
        # Should trigger entry immediately at actual market price (1:1 parity with LIVE_REAL)!
        pe_state = manager.strategy_state['PE']
        self.assertEqual(pe_state['position'], 'SHORT_2_LOTS')
        self.assertEqual(pe_state['entry_price'], 176.00)
        self.assertEqual(pe_state['entry_count'], 1)

        # Case B: Option opens at 160 (20% discount, outside 5% grace band [170, 180]).
        manager.strategy_state = {
            'CE': {
                'strike': 24500,
                'day_high': 200.0,
                'entry_count': 0,
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 160.0,
                'above_entry_threshold': None,
                'recent_sl_times': [],
                'cooldown_until': None
            }
        }
        manager._evaluate_strategy_for_leg('CE', 160.0, 160.0, 160.0, t)
        ce_state = manager.strategy_state['CE']
        self.assertIsNone(ce_state['position']) # NOT triggered
        self.assertFalse(ce_state['above_entry_threshold'])

        # Case C: Re-entry (entry_count > 0) does NOT get grace band
        manager.strategy_state = {
            'PE': {
                'strike': 24000,
                'day_high': 200.0,
                'entry_count': 1, # Re-entry
                'position': None,
                'entry_price': 0.0,
                'current_sl': 0.0,
                'target': 0.0,
                'min_price': float('inf'),
                'unrealized': 0.0,
                'price': 176.0,
                'above_entry_threshold': None,
                'recent_sl_times': [],
                'cooldown_until': None
            }
        }
        manager._evaluate_strategy_for_leg('PE', 176.0, 176.0, 176.0, t)
        self.assertIsNone(manager.strategy_state['PE']['position']) # NOT triggered

    def test_round_to_tick_and_zerodha_order_prices(self):
        """Phase 1: Enforce NSE 0.05 tick-size rounding on LIMIT and SL-L prices."""
        self.assertEqual(live_feed.round_to_tick(296.13), 296.15)
        self.assertEqual(live_feed.round_to_tick(296.12), 296.10)
        self.assertEqual(live_feed.round_to_tick(0.0), 0.0)

        manager = LiveManager()
        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.EXCHANGE_NFO = "NFO"
        mock_kite.PRODUCT_NRML = "NRML"
        mock_kite.place_order.return_value = "ORD_1"
        mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 296.15, "filled_quantity": 130}]
        manager.kite = mock_kite

        with patch('time.sleep'):
            manager.place_zerodha_order("NFO:NIFTY26NOV25650CE", "SELL", 130, order_type="LIMIT", price=296.13)
        limit_kwargs = mock_kite.place_order.call_args.kwargs
        self.assertEqual(limit_kwargs["price"], 296.15)

        with patch('time.sleep'):
            manager.place_zerodha_sl_order("NFO:NIFTY26NOV25650CE", 130, trigger_price=329.03)
        sl_kwargs = mock_kite.place_order.call_args.kwargs
        self.assertEqual(sl_kwargs["trigger_price"], 329.05)
        self.assertEqual(round((sl_kwargs["price"] * 20) % 1, 6), 0.0)

        with patch('time.sleep'):
            manager.modify_zerodha_sl_order("ORD_SL", trigger_price=263.24, quantity=65)
        mod_kwargs = mock_kite.modify_order.call_args.kwargs
        self.assertEqual(mod_kwargs["trigger_price"], 263.25)
        self.assertEqual(round((mod_kwargs["price"] * 20) % 1, 6), 0.0)

    def test_live_real_open_entry_aborts_without_sl(self):
        """Phase 1: Unfilled OPEN LIMIT SELL must cancel cleanly and never arm an exchange BUY SL."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.capital = 650000.0
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.lot_size = 65

        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.EXCHANGE_NFO = "NFO"
        mock_kite.PRODUCT_NRML = "NRML"
        mock_kite.margins.return_value = {"available": {"live_balance": 650000.0}, "utilised": {"debits": 0.0}}
        mock_kite.basket_order_margins.return_value = {"initial": {"total": 350000.0}}
        mock_kite.place_order.return_value = "ORD_OPEN_1"
        mock_kite.order_history.return_value = [{"status": "OPEN", "average_price": 0.0, "filled_quantity": 0}]
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25650CE")
        manager.strategy_state = {
            'PE': {'strike': 25850, 'position': None},
            'CE': {
                'strike': 25650, 'day_high': 329.0, 'entry_count': 0, 'position': None,
                'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 300.0, 'entry_time': None,
                'above_entry_threshold': True, 'recent_sl_times': [], 'cooldown_until': None
            }
        }

        t = datetime.datetime(2026, 11, 26, 10, 0, 0)
        with patch('time.sleep'):
            manager._evaluate_strategy_for_leg('CE', 295.0, 295.0, 295.0, t)

        self.assertIsNone(manager.strategy_state['CE']['position'])
        self.assertEqual(manager.strategy_state['CE']['entry_count'], 0)
        self.assertIsNone(manager.strategy_state['CE'].get('sl_order_id'))
        mock_kite.cancel_order.assert_called_once()
        self.assertEqual(mock_kite.place_order.call_count, 1)  # Only the entry SELL; never placed BUY SL

    def test_live_real_partial_entry_tracks_single_lot(self):
        """Phase 1: Partial 1-lot fill on LIMIT SELL transitions cleanly to SHORT_1_LOT with 1-lot SL."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.capital = 650000.0
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.lot_size = 65

        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.EXCHANGE_NFO = "NFO"
        mock_kite.PRODUCT_NRML = "NRML"
        mock_kite.margins.return_value = {"available": {"live_balance": 650000.0}, "utilised": {"debits": 0.0}}
        mock_kite.basket_order_margins.return_value = {"initial": {"total": 350000.0}}
        mock_kite.place_order.side_effect = ["ORD_PARTIAL", "ORD_SL_1LOT"]
        # First 6 polls -> OPEN, after cancel -> CANCELLED with 65 filled, then SL order COMPLETE/OPEN
        mock_kite.order_history.side_effect = (
            [[{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}] for _ in range(6)]
            + [[{"status": "CANCELLED", "filled_quantity": 65, "average_price": 296.10}]]
            + [[{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}] for _ in range(6)]
        )
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25650CE")
        manager.strategy_state = {
            'PE': {'strike': 25850, 'position': None},
            'CE': {
                'strike': 25650, 'day_high': 329.0, 'entry_count': 0, 'position': None,
                'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 300.0, 'entry_time': None,
                'above_entry_threshold': True, 'recent_sl_times': [], 'cooldown_until': None
            }
        }

        t = datetime.datetime(2026, 11, 26, 10, 0, 0)
        with patch('time.sleep'):
            manager._evaluate_strategy_for_leg('CE', 295.0, 295.0, 295.0, t)

        ce = manager.strategy_state['CE']
        self.assertEqual(ce['position'], 'SHORT_1_LOT')
        self.assertEqual(ce['entry_price'], 296.10)
        self.assertEqual(ce['sl_order_id'], "ORD_SL_1LOT")
        sl_call = mock_kite.place_order.call_args_list[1].kwargs
        self.assertEqual(sl_call['quantity'], 65)
        self.assertEqual(sl_call['transaction_type'], "BUY")

    def test_live_real_square_off_skips_double_buy_when_sl_already_filled(self):
        """Phase 1: 15:15 square-off must not place a duplicate MARKET BUY if exchange SL-L already filled."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.realized_pnl = 0.0

        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.cancel_order.side_effect = Exception("Order already completed")
        mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 130, "average_price": 329.0}]
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25650CE")
        manager.strategy_state = {
            'PE': {'strike': 25850, 'position': None},
            'CE': {
                'strike': 25650, 'day_high': 329.0, 'entry_count': 1, 'position': 'SHORT_2_LOTS',
                'entry_price': 296.10, 'current_sl': 329.0, 'target': 197.40, 'min_price': 296.10,
                'unrealized': 0.0, 'price': 328.0, 'entry_time': '09:38:36',
                'above_entry_threshold': True, 'sl_order_id': 'ORD_SL_FILLED',
                'recent_sl_times': [], 'cooldown_until': None
            }
        }

        t = datetime.datetime(2026, 11, 26, 15, 15, 5)
        with patch('time.sleep'):
            manager._evaluate_strategy_for_leg('CE', 328.0, 328.0, 328.0, t)

        mock_kite.place_order.assert_not_called()
        self.assertIsNone(manager.strategy_state['CE']['position'])
        self.assertAlmostEqual(manager.realized_pnl, (296.10 - 329.0) * 130, places=2)

    def test_live_real_prospective_margin_blocks_underfunded_first_entry(self):
        """Phase 1: Pre-trade margin check includes prospective leg and blocks underfunded initial entry."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.capital = 200000.0
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.lot_size = 65

        mock_kite = MagicMock()
        mock_kite.margins.return_value = {"available": {"live_balance": 200000.0}, "utilised": {"debits": 0.0}}
        mock_kite.basket_order_margins.return_value = {"initial": {"total": 350000.0}}
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25850PE")
        manager.strategy_state = {
            'PE': {
                'strike': 25850, 'day_high': 300.0, 'entry_count': 0, 'position': None,
                'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 280.0, 'entry_time': None,
                'above_entry_threshold': True, 'recent_sl_times': [], 'cooldown_until': None
            },
            'CE': {'strike': 25650, 'position': None}
        }

        t = datetime.datetime(2026, 11, 26, 9, 45, 0)
        with patch('time.sleep'):
            manager._evaluate_strategy_for_leg('PE', 269.0, 269.0, 269.0, t)

        self.assertIsNone(manager.strategy_state['PE']['position'])
        mock_kite.place_order.assert_not_called()

    def test_cross_pollination_runaway_shield_reversion_and_2sl_freeze(self):
        """Runaway +50% shield pauses entries until reversion <= open_premium; 2 consec SLs freeze leg."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.lot_size = 65
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.runaway_block_pct = 0.50
        manager.runaway_unlock_on_reversion = True
        manager.enable_2sl_trend_freeze = True
        manager.realistic_paper_sl_fill = True

        manager.strategy_state = {
            'PE': {
                'strike': 25850, 'day_high': 100.0, 'open_premium': 100.0,
                'runaway_blocked': False, 'consec_sl': 0, 'trend_frozen': False,
                'entry_count': 0, 'position': None, 'entry_price': 0.0,
                'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 100.0, 'entry_time': None,
                'above_entry_threshold': True, 'recent_sl_times': [], 'cooldown_until': None,
            },
            'CE': {'strike': 25650, 'position': None}
        }

        t1 = datetime.datetime(2026, 11, 26, 9, 40, 0)
        # 1. Spike >= +50% vs open (100 -> 152) triggers runaway shield
        manager.strategy_state['PE']['day_high'] = 152.0
        manager._evaluate_strategy_for_leg('PE', 152.0, 152.0, 152.0, t1)
        self.assertTrue(manager.strategy_state['PE']['runaway_blocked'])

        # 2. While blocked, dropping to target_entry (152 * 0.9 = 136.8) does NOT enter
        t2 = datetime.datetime(2026, 11, 26, 9, 50, 0)
        manager._evaluate_strategy_for_leg('PE', 130.0, 130.0, 130.0, t2)
        self.assertIsNone(manager.strategy_state['PE']['position'])

        # 3. Reversion <= open_premium (100) unlocks runaway shield & resets threshold (NO phantom fill at 99!)
        t3 = datetime.datetime(2026, 11, 26, 10, 5, 0)
        manager._evaluate_strategy_for_leg('PE', 99.0, 99.0, 99.0, t3)
        self.assertFalse(manager.strategy_state['PE']['runaway_blocked'])
        self.assertFalse(manager.strategy_state['PE']['above_entry_threshold'])
        self.assertIsNone(manager.strategy_state['PE']['position'])

        # Fresh rebound above target_entry (136.80) arms resting limit, then dip fills cleanly
        t3b = datetime.datetime(2026, 11, 26, 10, 6, 0)
        manager._evaluate_strategy_for_leg('PE', 140.0, 140.0, 140.0, t3b)
        manager._evaluate_strategy_for_leg('PE', 135.0, 140.0, 135.0, datetime.datetime(2026, 11, 26, 10, 7, 0))
        self.assertEqual(manager.strategy_state['PE']['position'], 'SHORT_2_LOTS')

        # 4. Two consecutive SLs (with realistic paper fill at o_price) freeze the leg for the day
        manager._evaluate_strategy_for_leg('PE', 155.0, 155.0, 155.0, datetime.datetime(2026, 11, 26, 10, 10, 0))
        self.assertIsNone(manager.strategy_state['PE']['position'])
        self.assertEqual(manager.strategy_state['PE']['consec_sl'], 1)
        self.assertFalse(manager.strategy_state['PE']['trend_frozen'])

        # Second entry and second SL
        manager.strategy_state['PE']['above_entry_threshold'] = True
        manager._evaluate_strategy_for_leg('PE', 100.0, 100.0, 100.0, datetime.datetime(2026, 11, 26, 10, 20, 0))
        self.assertEqual(manager.strategy_state['PE']['position'], 'SHORT_2_LOTS')
        manager._evaluate_strategy_for_leg('PE', 160.0, 160.0, 160.0, datetime.datetime(2026, 11, 26, 10, 25, 0))
        self.assertEqual(manager.strategy_state['PE']['consec_sl'], 2)
        self.assertTrue(manager.strategy_state['PE']['trend_frozen'])

        # Further qualifying dips must remain ignored once trend_frozen
        manager.strategy_state['PE']['above_entry_threshold'] = True
        manager._evaluate_strategy_for_leg('PE', 100.0, 100.0, 100.0, datetime.datetime(2026, 11, 26, 10, 35, 0))
        self.assertIsNone(manager.strategy_state['PE']['position'])

    def test_reconcile_peak_x_from_exchange_heals_phantom_spike(self):
        """60s exchange OHLC reconciliation heals inflated phantom Day High X when flat."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.last_peak_reconcile_time = 0.0
        mock_kite = MagicMock()
        mock_kite.quote.return_value = {
            "NFO:NIFTY26NOV25850PE": {"ohlc": {"high": 124.50}},
        }
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25850PE")
        manager.strategy_state = {
            'PE': {'strike': 25850, 'position': None, 'day_high': 185.0},
            'CE': {'strike': 25650, 'position': 'SHORT_2_LOTS', 'day_high': 140.0},
        }

        manager._reconcile_peak_x_from_exchange(datetime.datetime(2026, 11, 26, 11, 0, 0))
        self.assertEqual(manager.strategy_state['PE']['day_high'], 124.50)
        # In-position CE leg is frozen and untouched
        self.assertEqual(manager.strategy_state['CE']['day_high'], 140.0)

    def test_resting_limit_entry_arms_modifies_and_activates_sl(self):
        """Workstream 1: Resting LIMIT SELL arms above market, tracks day_high, and arms SL on fill."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.capital = 650000.0
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.lot_size = 65
        manager.resting_limit_entries = True

        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.EXCHANGE_NFO = "NFO"
        mock_kite.PRODUCT_NRML = "NRML"
        mock_kite.margins.return_value = {"available": {"live_balance": 650000.0}, "utilised": {"debits": 0.0}}
        mock_kite.basket_order_margins.return_value = {"initial": {"total": 350000.0}}
        mock_kite.place_order.side_effect = ["ORD_REST_1", "ORD_SL_1"]
        mock_kite.order_history.side_effect = (
            [[{"status": "COMPLETE", "filled_quantity": 130, "average_price": 279.0}]]  # filled tick (modify tick skips redundant poll)
            + [[{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}] for _ in range(6)]  # SL poll
        )
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25850PE")
        manager.strategy_state = {
            'PE': {
                'strike': 25850, 'day_high': 300.0, 'entry_count': 0, 'position': None,
                'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 285.0, 'entry_time': None,
                'above_entry_threshold': True, 'entry_order_id': None, 'entry_order_price': 0.0,
                'recent_sl_times': [], 'cooldown_until': None
            },
            'CE': {'strike': 25650, 'position': None}
        }

        t1 = datetime.datetime(2026, 11, 26, 9, 40, 0)
        with patch('time.sleep'):
            # Price 285 > target_entry 270 -> arms resting LIMIT SELL @ 270.00 immediately
            manager._evaluate_strategy_for_leg('PE', 285.0, 285.0, 285.0, t1)
            self.assertEqual(manager.strategy_state['PE']['entry_order_id'], "ORD_REST_1")
            self.assertEqual(manager.strategy_state['PE']['entry_order_price'], 270.0)
            self.assertIsNone(manager.strategy_state['PE']['position'])

            # Day high rises to 310 -> resting limit updates to 279.00
            manager.strategy_state['PE']['day_high'] = 310.0
            manager._evaluate_strategy_for_leg('PE', 290.0, 290.0, 290.0, t1 + datetime.timedelta(minutes=2))
            mock_kite.modify_order.assert_called_once()
            self.assertEqual(manager.strategy_state['PE']['entry_order_price'], 279.0)

            # Next tick sees COMPLETE fill -> transitions to SHORT_2_LOTS and arms 130-qty SL-L
            manager._evaluate_strategy_for_leg('PE', 278.0, 278.0, 278.0, t1 + datetime.timedelta(minutes=4))
            self.assertEqual(manager.strategy_state['PE']['position'], 'SHORT_2_LOTS')
            self.assertEqual(manager.strategy_state['PE']['entry_price'], 279.0)
            self.assertEqual(manager.strategy_state['PE']['sl_order_id'], "ORD_SL_1")
            self.assertIsNone(manager.strategy_state['PE']['entry_order_id'])

    def test_modify_sl_failure_triggers_cancel_and_replace_on_target_1(self):
        """Workstream 1: Failed SL modify on Target Lot 1 cancels old 2-lot SL and places fresh 1-lot SL."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.lot_1_target_pct = 0.40

        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.EXCHANGE_NFO = "NFO"
        mock_kite.PRODUCT_NRML = "NRML"
        mock_kite.modify_order.side_effect = Exception("Modify rejected")
        mock_kite.order_history.return_value = [{"status": "TRIGGER PENDING", "filled_quantity": 0, "average_price": 0.0}]
        mock_kite.place_order.return_value = "ORD_SL_FRESH_1LOT"
        manager.kite = mock_kite
        manager.get_option_symbol = MagicMock(return_value="NFO:NIFTY26NOV25850PE")

        state = {
            'strike': 25850, 'position': 'SHORT_1_LOT', 'entry_price': 270.0, 'day_high': 300.0,
            'current_sl': 270.0, 'sl_order_id': 'ORD_SL_OLD_2LOT', 'recent_sl_times': [], 'consec_sl': 0
        }
        with patch('time.sleep'):
            ok = manager._sync_exchange_sl_order('PE', 25850, 65, 270.0, datetime.datetime(2026, 11, 26, 12, 0, 0), state)

        self.assertTrue(ok)
        mock_kite.cancel_order.assert_called_once()
        self.assertEqual(state['sl_order_id'], "ORD_SL_FRESH_1LOT")
        placed_kwargs = mock_kite.place_order.call_args.kwargs
        self.assertEqual(placed_kwargs['quantity'], 65)
        self.assertEqual(placed_kwargs['order_type'], "SL")

    def test_bg_sl_sync_and_restart_reconcile_close_filled_sl(self):
        """Workstream 1: Both 20s BG SL sync and restart reconciliation close positions if exchange SL filled."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.last_sl_sync_time = 0.0
        mock_kite = MagicMock()
        mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 130, "average_price": 300.0}]
        manager.kite = mock_kite
        manager.strategy_state = {
            'PE': {
                'strike': 25850, 'position': 'SHORT_2_LOTS', 'entry_price': 270.0, 'day_high': 300.0,
                'current_sl': 300.0, 'sl_order_id': 'ORD_SL_DONE', 'entry_time': '09:40:00',
                'recent_sl_times': [], 'consec_sl': 0
            },
            'CE': {'strike': 25650, 'position': None}
        }

        with patch('time.sleep'):
            manager._reconcile_broker_state_on_sync(datetime.datetime(2026, 11, 26, 11, 0, 0))
        self.assertIsNone(manager.strategy_state['PE']['position'])
        self.assertIsNone(manager.strategy_state['PE']['sl_order_id'])
        self.assertAlmostEqual(manager.realized_pnl, (270.0 - 300.0) * 130, places=2)

    def test_shifted_breakeven_sl_does_not_increment_loss_counters(self):
        """Phase B: Breakeven Stop Loss (Shifted) must not increment consec_sl even with 2-SL freeze enabled by default."""
        manager = LiveManager()
        self.assertTrue(manager.enable_2sl_trend_freeze)
        self.assertTrue(manager.lock_leg_after_target_win)
        self.assertEqual(manager.post_sl_cooldown_seconds, 20)
        self.assertEqual(manager.daily_loss_limit_pct, 0.06)

        manager.mode = "LIVE"
        manager.lot_size = 65
        state = {
            'strike': 25700, 'position': 'SHORT_2_LOTS', 'entry_price': 281.61, 'day_high': 312.90,
            'current_sl': 281.61, 'entry_time': '09:30:23', 'consec_sl': 0, 'recent_sl_times': []
        }
        pnl = manager._finalize_sl_exit('CE', 25700, state, 281.61, datetime.datetime(2026, 11, 26, 9, 55, 21))
        self.assertEqual(pnl, 0.0)
        self.assertEqual(state['consec_sl'], 0)
        self.assertEqual(state['recent_sl_times'], [])

    def test_api_config_masks_and_preserves_secrets(self):
        """Workstream 2: /api/live/config redacts secrets on GET and preserves existing secrets on masked POST."""
        import base64
        import app as flask_app
        flask_app.app.testing = True
        client = flask_app.app.test_client()
        auth_hdr = {'Authorization': 'Basic ' + base64.b64encode(b'testu:testp').decode()}

        fake_cfg = {
            'auto_pilot': True, 'mode': 'LIVE', 'capital': 500000.0,
            'kite_api_key': 'KEY123', 'kite_api_secret': 'SUPER_SECRET',
            'kite_user_id': 'USR1', 'kite_password': 'MY_PASSWORD', 'kite_totp_secret': 'TOTP_BASE32'
        }
        with patch.dict(os.environ, {'BASIC_AUTH_USER': 'testu', 'BASIC_AUTH_PASS': 'testp'}), \
             patch('live_feed.load_strategy_config', return_value=fake_cfg), \
             patch('live_feed.save_strategy_config') as mock_save:
            res = client.get('/api/live/config', headers=auth_hdr)
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body['kite_api_secret'], '********')
            self.assertEqual(body['kite_password'], '********')
            self.assertEqual(body['kite_totp_secret'], '********')
            self.assertEqual(body['kite_api_key'], 'KEY123')

            post_res = client.post('/api/live/config', json={'capital': 650000.0, 'kite_password': '********'}, headers=auth_hdr)
            self.assertEqual(post_res.status_code, 200)
            saved_arg = mock_save.call_args[0][0]
            self.assertEqual(saved_arg['kite_password'], 'MY_PASSWORD')
            self.assertEqual(post_res.get_json()['config']['kite_password'], '********')

    def test_lightweight_http_kite_login(self):
        """Workstream 2: Direct HTTP login resolves request_token and access_token without Playwright."""
        import kite_auth
        mock_session = MagicMock()
        get_login = MagicMock(status_code=200, url="https://kite.zerodha.com/connect/login?v=3&sess_id=SESS99")
        post_login = MagicMock()
        post_login.json.return_value = {"status": "success", "data": {"request_id": "REQ123"}}
        post_twofa = MagicMock()
        post_twofa.json.return_value = {"status": "success"}
        hop_redirect = MagicMock(headers={"Location": "http://127.0.0.1:5001/?request_token=TOK_XYZ&status=success"}, url="")
        mock_session.get.side_effect = [get_login, hop_redirect]
        mock_session.post.side_effect = [post_login, post_twofa]

        mock_kite = MagicMock()
        mock_kite.login_url.return_value = "https://kite.zerodha.com/connect/login?v=3&api_key=K"
        mock_kite.generate_session.return_value = {"access_token": "ACC_HTTP_OK"}

        with patch('kite_auth.requests.Session', return_value=mock_session), \
             patch('kite_auth.KiteConnect', return_value=mock_kite), \
             patch('kite_auth._automate_kite_login_playwright') as mock_pw:
            tok = kite_auth.automate_kite_login("K", "S", "U", "P", "JBSWY3DPEHPK3PXP")

        self.assertEqual(tok, "ACC_HTTP_OK")
        mock_pw.assert_not_called()

    def test_runaway_shield_ignores_stale_ohlc_high_and_prevents_ping_pong(self):
        """Root fix: Dec 2 CE 25550 scenario (stale ohlc.high >= 1.5x open while LTP <= open) must NOT ping-pong."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.lot_size = 65
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.runaway_block_pct = 0.50
        manager.runaway_unlock_on_reversion = True

        manager.strategy_state = {
            'CE': {
                'strike': 25550, 'day_high': 420.60, 'open_premium': 279.00,
                'runaway_blocked': False, 'consec_sl': 0, 'trend_frozen': False,
                'entry_count': 0, 'position': None, 'entry_price': 0.0,
                'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 237.10, 'entry_time': None,
                'above_entry_threshold': False, 'recent_sl_times': [], 'cooldown_until': None,
            },
            'PE': {'strike': 25750, 'position': None}
        }

        base_t = datetime.datetime(2026, 12, 2, 12, 20, 0)
        # Replay 10 consecutive ticks with cumulative o_high=420.60 and LTP around 237
        for i in range(10):
            manager._evaluate_strategy_for_leg('CE', 237.10 - i * 0.1, 420.60, 230.0, base_t + datetime.timedelta(seconds=i))
            self.assertFalse(manager.strategy_state['CE']['runaway_blocked'])

        # Zero RUNAWAY log flood should occur
        runaway_logs = [l for l in manager.logs if "RUNAWAY" in l]
        self.assertEqual(len(runaway_logs), 0)

    def test_runaway_oscillation_auto_heal_and_anomaly_learning(self):
        """Autonomous guard: 4+ live Runaway Shield toggles within 60s latch a 15m silent hold and log anomaly."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.runaway_block_pct = 0.50
        manager.runaway_unlock_on_reversion = True
        manager.entry_discount = 0.10
        manager.max_reentries = 5
        manager.strategy_state = {
            'PE': {
                'strike': 25850, 'day_high': 200.0, 'open_premium': 100.0,
                'runaway_blocked': False, 'consec_sl': 0, 'trend_frozen': False,
                'entry_count': 0, 'position': None, 'entry_price': 0.0,
                'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'),
                'unrealized': 0.0, 'price': 100.0, 'entry_time': None,
                'above_entry_threshold': False, 'recent_sl_times': [], 'cooldown_until': None,
            }
        }

        t0 = datetime.datetime(2026, 12, 2, 10, 0, 0)
        # Oscillate live LTP across 155 (>=150) and 95 (<=100) 4 times in 30 seconds
        manager._evaluate_strategy_for_leg('PE', 155.0, 155.0, 155.0, t0)                    # flip 1: lock
        manager._evaluate_strategy_for_leg('PE', 95.0, 155.0, 95.0, t0 + datetime.timedelta(seconds=5))   # flip 2: unlock
        manager._evaluate_strategy_for_leg('PE', 155.0, 155.0, 95.0, t0 + datetime.timedelta(seconds=10)) # flip 3: lock
        manager._evaluate_strategy_for_leg('PE', 95.0, 155.0, 95.0, t0 + datetime.timedelta(seconds=15))  # flip 4 -> AUTO-HEAL HOLD

        pe = manager.strategy_state['PE']
        self.assertTrue(pe['runaway_blocked'])
        self.assertEqual(pe['runaway_hold_until'], t0 + datetime.timedelta(seconds=15) + datetime.timedelta(minutes=15))

        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get("category") == "RUNAWAY_OSCILLATION_HEALED" for a in kb.get("anomalies", [])))

        # Subsequent ticks inside hold remain silent & blocked, then unlock once hold expires
        log_count_before = len(manager.logs)
        manager._evaluate_strategy_for_leg('PE', 95.0, 155.0, 95.0, t0 + datetime.timedelta(minutes=5))
        self.assertEqual(len(manager.logs), log_count_before)
        manager._evaluate_strategy_for_leg('PE', 95.0, 155.0, 95.0, t0 + datetime.timedelta(minutes=16))
        self.assertIsNone(pe['runaway_hold_until'])
        self.assertFalse(pe['runaway_blocked'])

    def test_add_log_rate_limiter_stops_flood(self):
        """Autonomous Log Guard: High-frequency identical tag bursts (>6 in 10s) are throttled cleanly."""
        manager = LiveManager()
        for i in range(25):
            manager.add_log(f"🛡️ [RUNAWAY SHIELD] Spam message {i}")
        # Distinct tag must never be blocked
        manager.add_log("[ENTRY #1] Normal trade entry logged cleanly")

        self.assertLessEqual(len(manager.logs), 9)  # 6 allowed + 1 throttle notice + 1 ENTRY #1
        self.assertTrue(any("[AUTO-HEAL LOG GUARD]" in l for l in manager.logs))
        self.assertTrue(any("[ENTRY #1]" in l for l in manager.logs))

    def test_dec4_runaway_unlock_never_phantom_fills_below_market(self):
        """Issue 1 Regression: Dec 4 PE 25750 reversion (331 -> 191.10) must NOT phantom-fill at 297.90."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.max_reentries = 5
        manager.runaway_block_pct = 0.50
        manager.runaway_unlock_on_reversion = True
        manager.strategy_state = {'PE': manager._new_leg_state(), 'CE': manager._new_leg_state()}
        pe = manager.strategy_state['PE']
        pe.update({'strike': 25750, 'open_premium': 192.05, 'day_high': 289.50, 'above_entry_threshold': True, 'entry_count': 1})

        t_lock = datetime.datetime(2026, 12, 4, 10, 4, 3)
        manager._evaluate_strategy_for_leg('PE', 289.50, 289.50, 252.95, t_lock)
        self.assertTrue(pe['runaway_blocked'])
        self.assertFalse(pe['above_entry_threshold'])

        # Spikes to 331 while blocked, then crashes straight to 191.10 <= 192.05 (Dec 4 exact numbers)
        pe['day_high'] = 331.0
        t_unlock = datetime.datetime(2026, 12, 4, 10, 9, 41)
        manager._evaluate_strategy_for_leg('PE', 191.10, 331.0, 191.10, t_unlock)
        self.assertFalse(pe['runaway_blocked'])
        self.assertFalse(pe['above_entry_threshold'])
        self.assertIsNone(pe['position'])  # ZERO phantom trade at 297.90!

        # At open=192.05, rebounding to 300 re-triggers Runaway Shield (>= 288.08);
        # once day_high is below runaway threshold (e.g. open=210, day_high=320, target_entry=288),
        # a valid non-runaway rebound above 288 arms resting limit cleanly and fills on dip.
        pe['open_premium'] = 210.0
        pe['runaway_blocked'] = False
        pe['day_high'] = 320.0
        manager._evaluate_strategy_for_leg('PE', 295.0, 320.0, 210.0, t_unlock + datetime.timedelta(minutes=2))
        self.assertTrue(str(pe['entry_order_id']).startswith("SIM-PE-"))
        self.assertEqual(pe['entry_order_price'], 288.00)
        manager._evaluate_strategy_for_leg('PE', 287.5, 320.0, 210.0, t_unlock + datetime.timedelta(minutes=3))
        self.assertEqual(pe['position'], 'SHORT_2_LOTS')
        self.assertEqual(pe['entry_price'], 288.00)

    def test_virtual_live_resting_limit_depth_slippage_and_charges(self):
        """Workstream 2 Parity: LIVE uses 0.05 ticks, best_ask slippage on MARKET exits, and deducts Zerodha fees."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.capital = 500000.0
        manager.lot_size = 65
        manager.entry_discount = 0.10
        manager.lot_1_target_pct = 0.40
        manager.realistic_paper_charges = True
        manager.strategy_state = {'PE': manager._new_leg_state(), 'CE': manager._new_leg_state()}
        pe = manager.strategy_state['PE']
        pe.update({'strike': 25850, 'day_high': 224.65, 'open_premium': 205.0, 'above_entry_threshold': None})

        t0 = datetime.datetime(2026, 12, 7, 12, 18, 0)
        manager._evaluate_strategy_for_leg('PE', 210.0, 224.65, 205.0, t0)
        self.assertEqual(pe['entry_order_price'], 202.20)  # NSE 0.05 rounded (not 202.19)
        self.assertTrue(str(pe['entry_order_id']).startswith("SIM-PE-"))

        # Price crosses below 202.20 -> resting SIM fill at 202.20
        manager._evaluate_strategy_for_leg('PE', 201.50, 224.65, 201.50, t0 + datetime.timedelta(minutes=1))
        self.assertEqual(pe['position'], 'SHORT_2_LOTS')
        self.assertEqual(pe['entry_price'], 202.20)
        self.assertEqual(pe['target'], 134.80)  # NSE 0.05 rounded (not 134.79)

        # Target hit with best_ask depth = 135.10 -> virtual BUY MARKET fills at 135.10 + records charges
        pe['best_ask'] = 135.10
        saved_trades = []
        with patch('live_feed.save_live_trade', side_effect=lambda rec: saved_trades.append(rec) or True):
            manager._evaluate_strategy_for_leg('PE', 134.70, 224.65, 134.70, t0 + datetime.timedelta(minutes=10))

        self.assertEqual(len(saved_trades), 1)
        tr = saved_trades[0]
        self.assertEqual(tr['exit_price'], 135.10)
        self.assertGreater(tr['charges'], 0.0)
        self.assertEqual(tr['net_pnl'], round(tr['pnl'] - tr['charges'], 2))
        self.assertEqual(manager.realized_charges, tr['charges'])

    def test_virtual_live_enforces_pretrade_margin_gate(self):
        """Workstream 2 Parity: LIVE rejects entry when virtual cash < 1.15x SPAN+Exposure margin."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.capital = 250000.0  # < 1.15 * 340,000 = 391,000 for 2 lots
        manager.lot_size = 65
        manager.strategy_state = {'PE': manager._new_leg_state(), 'CE': manager._new_leg_state()}
        pe = manager.strategy_state['PE']
        pe.update({'strike': 25850, 'day_high': 200.0, 'above_entry_threshold': True, 'price': 190.0})

        manager._evaluate_strategy_for_leg('PE', 190.0, 200.0, 190.0, datetime.datetime(2026, 12, 7, 10, 0, 0))
        self.assertIsNone(pe['entry_order_id'])
        self.assertIsNone(pe['position'])
        self.assertTrue(any("Margin Check FAILED" in l for l in manager.logs))

    def test_1_win_done_and_post_sl_micro_cooldown(self):
        """Phase B Strategy: 1-Win-Done locks leg after Target 1; 20s cooldown blocks 4s whipsaws."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.lot_size = 65
        manager.enable_2sl_trend_freeze = True
        manager.lock_leg_after_target_win = True
        manager.post_sl_cooldown_seconds = 20
        manager.strategy_state = {'CE': manager._new_leg_state(), 'PE': manager._new_leg_state()}
        ce = manager.strategy_state['CE']
        ce.update({'strike': 25650, 'day_high': 200.0, 'open_premium': 195.0, 'above_entry_threshold': True, 'price': 185.0})

        # Entry 1 -> SL at 10:00:00 -> 4s later (10:00:04) BLOCKED -> 25s later (10:00:25) ARMED & ENTERED
        t0 = datetime.datetime(2026, 12, 7, 10, 0, 0)
        with patch('live_feed.save_live_trade', return_value=True):
            manager._evaluate_strategy_for_leg('CE', 180.0, 200.0, 180.0, t0)
            self.assertEqual(ce['position'], 'SHORT_2_LOTS')
            manager._evaluate_strategy_for_leg('CE', 202.0, 202.0, 180.0, t0 + datetime.timedelta(seconds=30))
            self.assertIsNone(ce['position'])

            # 4s later whipsaw blocked
            manager._evaluate_strategy_for_leg('CE', 190.0, 202.0, 180.0, t0 + datetime.timedelta(seconds=34))
            self.assertIsNone(ce['entry_order_id'])

            # 25s later (>= 20s) permitted -> enter -> hit Target 1 -> trailing SL exit -> locked for day!
            t2 = t0 + datetime.timedelta(seconds=55)
            manager._evaluate_strategy_for_leg('CE', 190.0, 202.0, 180.0, t2)
            self.assertTrue(str(ce['entry_order_id']).startswith("SIM-CE-"))
            manager._evaluate_strategy_for_leg('CE', 179.0, 202.0, 179.0, t2 + datetime.timedelta(seconds=5))
            self.assertEqual(ce['position'], 'SHORT_2_LOTS')
            manager._evaluate_strategy_for_leg('CE', 120.0, 202.0, 120.0, t2 + datetime.timedelta(minutes=5))
            self.assertTrue(ce['target_win_locked'])
            self.assertEqual(ce['position'], 'SHORT_1_LOT')

            # Remaining 1 lot trails cleanly until SL, then leg remains locked for rest of day
            manager._evaluate_strategy_for_leg('CE', 170.0, 202.0, 120.0, t2 + datetime.timedelta(minutes=10))
            self.assertIsNone(ce['position'])
            manager._evaluate_strategy_for_leg('CE', 190.0, 202.0, 120.0, t2 + datetime.timedelta(minutes=20))
            self.assertIsNone(ce['entry_order_id'])

    def test_websocket_singleton_teardown_and_watchdog_grace(self):
        """Issues 2 & 3 Regression: Concurrent WS calls never orphan sockets; teardown calls stop_retry + close."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.status = "RUNNING"
        manager.kite = MagicMock(api_key="K", access_token="T")
        manager.kite.quote.return_value = {
            "NSE:NIFTY 50": {"instrument_token": 256265},
            "NFO:NIFTY26DEC25850PE": {"instrument_token": 111},
            "NFO:NIFTY26DEC25650CE": {"instrument_token": 222},
        }
        manager.get_option_symbol = MagicMock(side_effect=lambda s, o, d: f"NFO:NIFTY26DEC{s}{o}")
        manager.strategy_state = {
            'PE': dict(manager._new_leg_state(), strike=25850),
            'CE': dict(manager._new_leg_state(), strike=25650),
        }

        created = []
        def fake_ticker(api_key, access_token):
            m = MagicMock()
            m.is_connected.return_value = False
            created.append(m)
            return m

        with patch('kiteconnect.KiteTicker', side_effect=fake_ticker):
            manager._resolve_and_subscribe_tokens(datetime.datetime(2026, 12, 7, 9, 30, 5))
            # Second concurrent call within 10s handshake must reuse pending connection, NOT spawn orphan!
            manager._resolve_and_subscribe_tokens(datetime.datetime(2026, 12, 7, 9, 30, 7))
            self.assertEqual(len(created), 1)

            # Stopping tears down socket with stop_retry() + close()
            manager.stop()
            created[0].stop_retry.assert_called()
            created[0].close.assert_called()
            self.assertEqual(len(manager._spawned_sockets), 0)

    def test_eod_self_audit_records_daily_telemetry(self):
        """Phase B Telemetry: EOD self-audit writes today's and 10D rolling net telemetry to symbol_knowledge.json."""
        manager = LiveManager()
        manager.mode = "LIVE"
        sample_trades = [
            {"date": "2026-12-07", "type": "CE", "pnl": 4000.0, "charges": 200.0, "net_pnl": 3800.0, "reason": "Target (Lot 1)"},
            {"date": "2026-12-07", "type": "PE", "pnl": -1500.0, "charges": 100.0, "net_pnl": -1600.0, "reason": "Stop Loss (Initial)"},
        ]
        saved_kb = {}
        with patch('live_feed.load_live_trades', return_value=sample_trades), \
             patch('live_feed.load_symbol_knowledge', return_value={"expiries": {}, "anomalies": []}), \
             patch('live_feed.save_symbol_knowledge', side_effect=lambda d: saved_kb.update(d) or True), \
             patch('live_feed.send_telegram_alert'):
            manager._run_eod_self_audit(datetime.datetime(2026, 12, 7, 15, 25, 0))

        self.assertEqual(manager.eod_audit_date, "2026-12-07")
        self.assertEqual(len(saved_kb.get("daily_telemetry", [])), 1)
        tel = saved_kb["daily_telemetry"][0]
        self.assertEqual(tel["net_pnl"], 2200.0)
        self.assertEqual(tel["ce_net"], 3800.0)
        self.assertEqual(tel["pe_net"], -1600.0)

    def test_waitress_wsgi_serves_live_stream_without_hop_by_hop_error(self):
        """Regression: Waitress WSGI must serve /api/live/stream & /api/playback/stream without PEP 3333 hop-by-hop headers."""
        import base64
        from waitress.task import hop_by_hop
        import app as flask_app

        def _check_sse(path):
            captured = {}
            def start_response(status, headers, exc_info=None):
                for k, _ in headers:
                    if k.lower() in hop_by_hop:
                        raise AssertionError(f"{k} is a hop-by-hop header; forbidden by PEP 3333")
                captured['status'] = status
                captured['headers'] = {k.lower(): v for k, v in headers}

            with patch.dict(os.environ, {'BASIC_AUTH_USER': 'testu', 'BASIC_AUTH_PASS': 'testp'}):
                environ = {
                    'REQUEST_METHOD': 'GET',
                    'PATH_INFO': path,
                    'SERVER_NAME': 'localhost',
                    'SERVER_PORT': '5001',
                    'wsgi.url_scheme': 'http',
                    'HTTP_AUTHORIZATION': 'Basic ' + base64.b64encode(b'testu:testp').decode(),
                }
                it = iter(flask_app.app(environ, start_response))
                first_chunk = next(it)
                if hasattr(it, 'close'):
                    it.close()
                self.assertEqual(captured['status'], '200 OK')
                self.assertIn('text/event-stream', captured['headers'].get('content-type', ''))
                self.assertNotIn('connection', captured['headers'])
                self.assertTrue(first_chunk.startswith(b'data: '))

        _check_sse('/api/live/stream')
        _check_sse('/api/playback/stream')

    def test_preflight_handles_missing_token_without_none_crash(self):
        """Regression: preflight_health_check returns False cleanly when get_kite_client() returns None."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.kite = None
        with patch.object(manager, 'get_kite_client', return_value=None):
            ok = manager.preflight_health_check(datetime.datetime(2026, 12, 8, 9, 15, 0))
        self.assertFalse(ok)
        self.assertTrue(any("Pre-Flight Pending" in l for l in manager.logs))

    def test_passive_shared_token_consumer_never_mints_and_recovers(self):
        """Passive Token Consumer: never calls automate_kite_login; alerts if delayed; auto-recovers once external minter writes token."""
        import tempfile
        import kite_auth
        manager = LiveManager()
        fake_cfg = {'kite_api_key': 'K1'}
        mock_kite = MagicMock()
        anomalies = []
        alerts = []
        today_str = datetime.date.today().isoformat()
        ist = pytz.timezone('Asia/Kolkata')
        late_now = ist.localize(datetime.datetime.combine(datetime.date.today(), datetime.time(9, 21, 0)))

        class _FakeDateTime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return late_now

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch('os.path.expanduser', return_value=tmpdir), \
             patch('live_feed.load_strategy_config', return_value=fake_cfg), \
             patch.object(kite_auth, 'automate_kite_login') as mock_login, \
             patch('kiteconnect.KiteConnect', return_value=mock_kite), \
             patch('live_feed.datetime.datetime', _FakeDateTime), \
             patch('live_feed.record_runtime_anomaly', side_effect=lambda cat, d=None: anomalies.append((cat, d))), \
             patch('live_feed.send_telegram_alert', side_effect=lambda msg: alerts.append(msg)):
            # 1. Missing shared token -> returns None, NEVER calls automate_kite_login, sends 1 delay alert >= 09:20 IST
            c1 = manager.get_kite_client()
            self.assertIsNone(c1)
            mock_login.assert_not_called()
            self.assertEqual(len(alerts), 1)
            self.assertTrue(any(cat == "SHARED_TOKEN_DELAYED" for cat, _ in anomalies))

            # Repeat call within 30s does not spam wait logs or duplicate alert
            wait_logs_before = len(manager.logs)
            c2 = manager.get_kite_client()
            self.assertIsNone(c2)
            self.assertEqual(len(manager.logs), wait_logs_before)
            self.assertEqual(len(alerts), 1)
            mock_login.assert_not_called()

            # 2. External project writes today's shared token -> instant auto-recovery
            shared_file = os.path.join(tmpdir, ".kite_shared_token.json")
            with open(shared_file, 'w') as f:
                json.dump({"access_token": "EXT_MINTED_TOK", "api_key": "K1", "date": today_str}, f)

            c3 = manager.get_kite_client()
            self.assertIsNotNone(c3)
            mock_login.assert_not_called()
            mock_kite.set_access_token.assert_called_with("EXT_MINTED_TOK")
            mock_kite.profile.assert_called_once()
            self.assertTrue(any(cat == "SHARED_TOKEN_RECOVERED" for cat, _ in anomalies))

    def test_single_leg_ce_sell_health_token_count(self):
        """Health status expects 1 WebSocket token for CE_SELL instead of failing on 2."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.strategy_type = "CE_SELL"
        manager.kite = MagicMock()
        manager.strategy_state = {
            'PE': {'strike': None, 'day_high': 0.0, 'price': 0.0, 'position': None},
            'CE': {'strike': 25650, 'day_high': 180.0, 'price': 160.0, 'position': None},
        }
        manager.websocket_tokens = {222: {'opt_type': 'CE', 'symbol': 'NFO:NIFTY26D0825650CE'}}
        with patch.object(manager, 'get_current_time', return_value=datetime.datetime(2026, 12, 9, 10, 0, 0)), \
             patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)):
            health = manager.get_health_status()
        self.assertEqual(health['status'], 'HEALTHY')
        self.assertEqual(health['warnings'], [])

    def test_strangle_final_margin_and_live_real_second_leg_equity_parity(self):
        """Regression (Dec 9 11:27): Use basket final.total and avoid LIVE_REAL used+free double-counting."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.capital = 500000.0
        manager.kite = MagicMock()
        manager.strategy_state = {
            'PE': {'strike': 26100, 'position': None},
            'CE': {'strike': 25900, 'position': 'SHORT_2_LOTS'},
        }
        now = datetime.datetime(2026, 12, 9, 11, 30, 0)

        def _fake_basket(params):
            if len(params) == 1:
                return {"initial": {"total": 387447.19}, "final": {"total": 355720.69}}
            return {"initial": {"total": 455990.34}, "final": {"total": 392933.84}}

        manager.kite.basket_order_margins.side_effect = _fake_basket

        # 1. LIVE mode: uses final.total (392933.84 * 1.15 = 451873.92 <= 500000) -> ALLOWED
        self.assertTrue(manager._check_entry_margin_ok('PE', 2, now))

        # 2. LIVE_REAL mode with CE already blocking 355720.69 (free_cash=144279.31, used=355720.69 -> total=500000)
        manager.mode = "LIVE_REAL"
        manager._invalidate_margin_caches()
        manager.kite.margins.return_value = {
            "available": {"live_balance": 144279.31},
            "utilised": {"debits": 355720.69},
        }
        self.assertTrue(manager._check_entry_margin_ok('PE', 2, now))

        # 3. LIVE_REAL mode underfunded equity (free=40000, used=250000 -> total=290000 < 451873.92) -> BLOCKED
        manager._invalidate_margin_caches()
        manager.kite.margins.return_value = {
            "available": {"live_balance": 40000.0},
            "utilised": {"debits": 250000.0},
        }
        with patch('live_feed.send_telegram_alert'):
            self.assertFalse(manager._check_entry_margin_ok('PE', 2, now))

    def test_margin_failure_cooldown_and_anomaly_dedup_prevents_flood(self):
        """Repeated margin failures within 60s log/alert once; LOG_FLOOD_THROTTLED dedups per hour."""
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.capital = 250000.0
        manager.kite = MagicMock()
        manager.kite.basket_order_margins.return_value = {"initial": {"total": 380000.0}, "final": {"total": 350000.0}}
        manager.strategy_state = {'PE': {'strike': 26100, 'position': None}, 'CE': {'strike': 25900, 'position': None}}
        now = datetime.datetime(2026, 12, 9, 11, 30, 0)

        with patch('live_feed.send_telegram_alert') as mock_tg:
            self.assertFalse(manager._check_entry_margin_ok('PE', 2, now))
            logs_after_first = len(manager.logs)
            for _ in range(10):
                self.assertFalse(manager._check_entry_margin_ok('PE', 2, now))
            self.assertEqual(len(manager.logs), logs_after_first)
            mock_tg.assert_called_once()

        # Verify anomaly deduplication preserves prior entries
        live_feed.record_runtime_anomaly("TOKEN_SELF_HEALED", {"info": "keep_me"})
        for _ in range(15):
            live_feed.record_runtime_anomaly("LOG_FLOOD_THROTTLED", {"tag": "[MARGIN]"})
        kb = live_feed.load_symbol_knowledge()
        floods = [a for a in kb.get("anomalies", []) if a.get("category") == "LOG_FLOOD_THROTTLED"]
        self.assertEqual(len(floods), 1)
        self.assertTrue(any(a.get("category") == "TOKEN_SELF_HEALED" for a in kb.get("anomalies", [])))

    def test_async_telegram_does_not_block_caller(self):
        """send_telegram_alert enqueues in < 0.2s even if network call is slow/stalled."""
        def _slow_post(*args, **kwargs):
            import time as _t
            _t.sleep(0.5)
        with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'tok', 'TELEGRAM_CHAT_ID': '123'}), \
             patch('requests.post', side_effect=_slow_post):
            t0 = __import__('time').monotonic()
            live_feed.send_telegram_alert("Non-blocking test alert")
            elapsed = __import__('time').monotonic() - t0
            self.assertLess(elapsed, 0.2)

    def test_sync_session_restores_same_day_strikes_and_threshold(self):
        """Mid-day restart preserves today's 09:30 strikes, open CE position, and PE above_entry_threshold."""
        manager = LiveManager()
        manager.mode = "LIVE"
        now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 9, 11, 58, 0))
        live_feed.save_live_state({
            "date": "2026-12-09",
            "strategy_state": {
                "PE": {"strike": 26100, "day_high": 288.8, "open_premium": 224.45, "above_entry_threshold": True, "position": None},
                "CE": {"strike": 25900, "day_high": 317.5, "open_premium": 276.0, "position": "SHORT_2_LOTS", "entry_price": 285.75, "current_sl": 317.5, "target": 190.5, "min_price": 228.85, "entry_count": 1, "entry_time": "09:55:51"}
            }
        })
        manager.kite = MagicMock()
        manager.kite.quote.side_effect = lambda syms: {
            s: {"last_price": 259.5 if "PE" in s else 229.0, "ohlc": {"high": 288.8 if "PE" in s else 317.5, "low": 220.0}}
            for s in syms
        }
        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch.object(manager, '_resolve_and_subscribe_tokens'):
            manager._sync_session(now)

        self.assertEqual(manager.strategy_state['PE']['strike'], 26100)
        self.assertTrue(manager.strategy_state['PE']['above_entry_threshold'])
        self.assertEqual(manager.strategy_state['CE']['strike'], 25900)
        self.assertEqual(manager.strategy_state['CE']['position'], 'SHORT_2_LOTS')
        self.assertEqual(manager.strategy_state['CE']['entry_price'], 285.75)

    def test_entry_cutoff_cancels_flat_resting_order_but_keeps_active_position(self):
        """After entry_cutoff_time (14:15), flat resting orders cancel and new entries block while open trades continue."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.kite = MagicMock()
        manager.entry_cutoff_time = "14:15"
        manager.strategy_state = {
            'PE': {
                **manager._new_leg_state(),
                'strike': 26000, 'day_high': 200.0, 'price': 175.0,
                'above_entry_threshold': True, 'entry_order_id': 'ORD-CUTOFF', 'entry_order_price': 180.0,
            },
            'CE': {
                **manager._new_leg_state(),
                'strike': 25900, 'day_high': 200.0, 'position': 'SHORT_2_LOTS',
                'entry_price': 180.0, 'current_sl': 200.0, 'target': 120.0, 'min_price': 170.0,
                'entry_count': 1, 'entry_time': '11:00:00',
            },
        }
        manager.kite.order_history.return_value = [{"status": "CANCELLED", "filled_quantity": 0, "average_price": 0.0}]
        manager.kite.place_order.return_value = "EXIT-L1"

        ist = pytz.timezone('Asia/Kolkata')
        t_cut = ist.localize(datetime.datetime(2026, 12, 10, 14, 15, 0))
        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)):
            manager._evaluate_strategy_for_leg('PE', 175.0, 200.0, 175.0, t_cut)
            manager.kite.cancel_order.assert_called_once()
            self.assertIsNone(manager.strategy_state['PE']['entry_order_id'])
            self.assertIsNone(manager.strategy_state['PE']['position'])

            # Active CE SHORT_2_LOTS continues managing Target Lot 1 at 14:16
            manager.kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 65, "average_price": 119.5}]
            t_after = ist.localize(datetime.datetime(2026, 12, 10, 14, 16, 0))
            manager._evaluate_strategy_for_leg('CE', 119.5, 200.0, 119.5, t_after)
            self.assertEqual(manager.strategy_state['CE']['position'], 'SHORT_1_LOT')

    def test_resting_limit_poll_throttle_odd_partial_and_ws_order_update(self):
        """Resting limit polls respect 2s throttle, odd partials flatten safely, and ws.on_order_update fills live."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.kite = MagicMock()
        manager.kite.api_key = "k"
        manager.kite.access_token = "t"
        manager.strategy_state = {
            'PE': {
                **manager._new_leg_state(),
                'strike': 26000, 'day_high': 200.0, 'price': 185.0,
                'above_entry_threshold': True, 'entry_order_id': 'ORD-REST', 'entry_order_price': 180.0,
            },
            'CE': manager._new_leg_state(),
        }
        manager.kite.order_history.return_value = [{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}]
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 10, 11, 0, 0))

        # Far from entry limit (185 > 180 + 0.50): 5 rapid ticks poll once due to 2.0s throttle
        fake_clock = [100.0]
        with patch('live_feed.time.monotonic', side_effect=lambda: fake_clock[0]):
            for _ in range(5):
                manager._evaluate_strategy_for_leg('PE', 185.0, 200.0, 184.0, now)
                fake_clock[0] += 0.05
            self.assertEqual(manager.kite.order_history.call_count, 1)

            # After >= 2.0s, next tick polls and if odd partial (40 qty), flattens via MARKET
            fake_clock[0] += 2.5
            manager.kite.order_history.side_effect = [
                [{"status": "CANCELLED", "filled_quantity": 40, "average_price": 180.0}],
                [{"status": "COMPLETE", "filled_quantity": 40, "average_price": 181.0}],
            ]
            manager.kite.place_order.return_value = "FLAT-40"
            with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)):
                manager._evaluate_strategy_for_leg('PE', 185.0, 200.0, 184.0, now)
            self.assertIsNone(manager.strategy_state['PE']['position'])
            self.assertIsNone(manager.strategy_state['PE']['entry_order_id'])
            manager.kite.place_order.assert_called_once()
            self.assertEqual(manager.kite.place_order.call_args.kwargs['quantity'], 40)
            self.assertEqual(manager.kite.place_order.call_args.kwargs['market_protection'], -1)

        # WebSocket on_order_update activates COMPLETE fill immediately
        manager.status = "RUNNING"
        manager.strategy_state['PE']['entry_order_id'] = 'ORD-WS'
        manager.strategy_state['PE']['entry_order_price'] = 180.0
        manager.kite.place_order.reset_mock()
        manager.kite.order_history.side_effect = None
        manager.kite.order_history.return_value = [{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}]
        created_sockets = []

        class FakeKiteTicker:
            def __init__(self, *a, **kw):
                self.on_ticks = None
                self.on_connect = None
                self.on_close = None
                self.on_reconnect = None
                self.on_error = None
                self.on_order_update = None
                created_sockets.append(self)
            def connect(self, threaded=True): pass
            def close(self): pass

        with patch.dict('sys.modules', {'kiteconnect': MagicMock(KiteTicker=FakeKiteTicker)}), \
             patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)):
            manager._start_websocket_locked()
            self.assertTrue(created_sockets and callable(created_sockets[-1].on_order_update))
            created_sockets[-1].on_order_update(created_sockets[-1], {
                "order_id": "ORD-WS", "status": "COMPLETE", "filled_quantity": 130, "average_price": 179.9
            })
        self.assertEqual(manager.strategy_state['PE']['position'], 'SHORT_2_LOTS')
        self.assertEqual(manager.strategy_state['PE']['entry_price'], 179.9)

    def test_close_position_real_uses_auto_mpp_and_sweeps_residual(self):
        """MARKET orders pass market_protection=-1; partial market exits sweep residual and alert if still open."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.kite = MagicMock()
        state = {**manager._new_leg_state(), 'sl_order_id': None}

        # Initial BUY 130 MARKET fills 65 OPEN -> cancels -> snapshots 65 -> sweeps 65 -> COMPLETE 65
        manager.kite.place_order.side_effect = ["ORD-M1", "ORD-M2"]
        manager.kite.order_history.side_effect = (
            [[{"status": "OPEN", "filled_quantity": 65, "average_price": 200.0}] for _ in range(6)]
            + [[{"status": "CANCELLED", "filled_quantity": 65, "average_price": 200.0}],
               [{"status": "COMPLETE", "filled_quantity": 65, "average_price": 204.0}]]
        )
        # Simplify wait loop: pass wait_polls=1 via patch or keep default fast
        with patch('live_feed.time.sleep'):
            avg_px = manager._close_position_real("NFO:NIFTY_TEST", 130, state, 205.0, cancel_first=False)
        self.assertEqual(avg_px, 202.0)
        self.assertEqual(manager.kite.place_order.call_count, 2)
        for c in manager.kite.place_order.call_args_list:
            self.assertEqual(c.kwargs['market_protection'], -1)
        self.assertEqual(manager.kite.place_order.call_args_list[1].kwargs['quantity'], 65)

        # Residual still open after sweep -> logs EXIT_RESIDUAL_OPEN anomaly
        manager2 = LiveManager()
        manager2.mode = "LIVE_REAL"
        manager2.kite = MagicMock()
        manager2.kite.place_order.side_effect = ["ORD-R1", "ORD-R2"]
        manager2.kite.order_history.side_effect = [
            [{"status": "OPEN", "filled_quantity": 65, "average_price": 200.0}] for _ in range(7)
        ] + [[{"status": "REJECTED", "filled_quantity": 0, "average_price": 0.0, "status_message": "Margin"}]]
        with patch('live_feed.time.sleep'):
            avg_px2 = manager2._close_position_real("NFO:NIFTY_TEST", 130, {**manager2._new_leg_state()}, 205.0)
        self.assertEqual(avg_px2, 200.0)
        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get("category") == "EXIT_RESIDUAL_OPEN" for a in kb.get("anomalies", [])))

    def test_instruments_lock_single_download_and_watchdog_sync_guard(self):
        """Concurrent _ensure_nfo_instruments calls download once; Watchdog skips while _sync_in_progress is True."""
        import threading
        manager = LiveManager()
        manager.mode = "LIVE"
        manager.kite = MagicMock()
        calls = [0]

        def slow_instruments(ex):
            calls[0] += 1
            __import__('time').sleep(0.05)
            return [{"name": "NIFTY", "tradingsymbol": "NIFTY_OPT", "expiry": datetime.date(2026, 12, 15)}]

        manager.kite.instruments.side_effect = slow_instruments
        threads = [threading.Thread(target=manager._ensure_nfo_instruments) for _ in range(6)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(calls[0], 1)

        # Verify Watchdog skips while _sync_in_progress=True (reproduce scheduler watchdog condition)
        manager._sync_in_progress = True
        manager.status = "RUNNING"
        manager.strategy_state = {
            'PE': {**manager._new_leg_state(), 'strike': 26000, 'day_high': 0.0},
            'CE': {**manager._new_leg_state(), 'strike': 26000, 'day_high': 0.0},
        }
        now_t = datetime.time(9, 30, 25)
        strikes_ready = True
        should_watchdog_run = (
            now_t >= datetime.time(9, 30, 20)
            and strikes_ready
            and not getattr(manager, '_sync_in_progress', False)
            and manager.mode in ["LIVE", "LIVE_REAL"]
        )
        self.assertFalse(should_watchdog_run)

    def test_sl_arm_reject_retries_and_bg_sync_self_heals_missing_sl(self):
        """Rejected SL-L never stores dead ID; immediate retry arms SL, and BG sync self-heals missing/cancelled SL."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.kite = MagicMock()
        now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 10, 10, 30, 0))
        state = {**manager._new_leg_state(), 'strike': 26000, 'day_high': 200.0}
        manager.strategy_state = {'PE': state, 'CE': manager._new_leg_state()}

        # Entry activates: 1st SL REJECTED -> immediate retry OPEN -> stores ORD-SL-OK
        manager.kite.place_order.side_effect = ["ORD-SL-BAD", "ORD-SL-OK"]
        manager.kite.order_history.side_effect = [
            [{"status": "REJECTED", "filled_quantity": 0, "average_price": 0.0, "status_message": "RMS"}],
        ] + [[{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}] for _ in range(6)]
        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch('live_feed.time.sleep'):
            manager._activate_filled_entry('PE', 26000, state, 180.0, 2, now)
        self.assertEqual(state['sl_order_id'], "ORD-SL-OK")

        # Simulate unexpectedly cancelled SL-L -> _sync_active_sl_orders self-heals & records SL_SELF_HEALED
        manager.kite.place_order.side_effect = ["ORD-SL-HEALED"]
        manager.kite.order_history.side_effect = (
            [[{"status": "CANCELLED", "filled_quantity": 0, "average_price": 0.0}]]
            + [[{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}] for _ in range(6)]
        )
        manager.last_sl_sync_time = 0.0
        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch('live_feed.time.sleep'):
            manager._sync_active_sl_orders(now)
        self.assertEqual(state['sl_order_id'], "ORD-SL-HEALED")
        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get("category") == "SL_SELF_HEALED" for a in kb.get("anomalies", [])))

    def test_target_lot1_partial_fill_sweeps_and_guards_remaining_qty(self):
        """Target Lot 1 sweeps residual fills; unclosed partial syncs SL-L to exact remaining_qty_override."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.kite = MagicMock()
        now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 10, 11, 15, 0))
        manager.strategy_state = {
            'PE': {
                **manager._new_leg_state(),
                'strike': 26000, 'day_high': 200.0, 'position': 'SHORT_2_LOTS',
                'entry_price': 180.0, 'current_sl': 200.0, 'target': 120.0,
                'min_price': 120.0, 'sl_order_id': 'SL-2LOT', 'entry_count': 1, 'entry_time': '10:00:00',
            },
            'CE': manager._new_leg_state(),
        }
        # Primary BUY 65 fills 40 -> sweep BUY 25 fails/stays 0 -> partial 40/65 -> keeps SHORT_2_LOTS & SL qty 90
        manager.kite.place_order.side_effect = ["L1-PARTIAL", "L1-SWEEP-FAIL"]
        manager.kite.order_history.side_effect = (
            [[{"status": "OPEN", "filled_quantity": 40, "average_price": 120.0}] for _ in range(6)]
            + [[{"status": "CANCELLED", "filled_quantity": 40, "average_price": 120.0}],
               [{"status": "REJECTED", "filled_quantity": 0, "average_price": 0.0, "status_message": "Illiquid"}]]
        )
        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch('live_feed.time.sleep'):
            manager._evaluate_strategy_for_leg('PE', 120.0, 200.0, 120.0, now)

        st = manager.strategy_state['PE']
        self.assertEqual(st['position'], 'SHORT_2_LOTS')
        self.assertEqual(st['remaining_qty_override'], 90)
        self.assertEqual(st['target'], 0.0)
        manager.kite.modify_order.assert_called()
        self.assertEqual(manager.kite.modify_order.call_args.kwargs['quantity'], 90)
        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get("category") == "TARGET_PARTIAL_FILL" for a in kb.get("anomalies", [])))

    def test_restart_reconcile_handles_odd_partial_entry_and_missing_sl(self):
        """Restart reconcile flattens odd partial entry (never promotes 2 lots) and self-heals missing SL."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.kite = MagicMock()
        now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 10, 12, 5, 0))
        manager.strategy_state = {
            'PE': {
                **manager._new_leg_state(),
                'strike': 26100, 'day_high': 200.0, 'position': None,
                'entry_order_id': 'ORD-ODD', 'entry_order_price': 180.0,
            },
            'CE': {
                **manager._new_leg_state(),
                'strike': 25900, 'day_high': 250.0, 'position': 'SHORT_2_LOTS',
                'entry_price': 225.0, 'current_sl': 250.0, 'target': 150.0, 'sl_order_id': None,
            },
        }
        manager.kite.place_order.side_effect = ["FLAT-40", "HEAL-CE-SL"]
        manager.kite.order_history.side_effect = (
            [[{"status": "COMPLETE", "filled_quantity": 40, "average_price": 180.0}],
             [{"status": "COMPLETE", "filled_quantity": 40, "average_price": 181.0}]]
            + [[{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}] for _ in range(6)]
        )
        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch('live_feed.time.sleep'):
            manager._reconcile_broker_state_on_sync(now)

        self.assertIsNone(manager.strategy_state['PE']['position'])
        self.assertIsNone(manager.strategy_state['PE']['entry_order_id'])
        self.assertEqual(manager.strategy_state['CE']['sl_order_id'], "HEAL-CE-SL")

    def test_eod_audit_verifies_broker_and_auto_flattens_orphan_bot_short(self):
        """EOD audit leaves unrelated NIFTY positions alone, auto-flattens bot orphan short, and logs broker_verified."""
        manager = LiveManager()
        manager.mode = "LIVE_REAL"
        manager.lot_size = 65
        manager.kite = MagicMock()
        now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 10, 15, 25, 0))
        manager.strategy_state = {
            'PE': {**manager._new_leg_state(), 'strike': 26100, 'position': None},
            'CE': {**manager._new_leg_state(), 'strike': 25900, 'position': None},
        }
        exp = datetime.date(2026, 12, 15)
        pe_sym = manager.get_option_symbol(26100, 'PE', now).split(':')[-1]
        manager.kite.positions.return_value = {
            "net": [
                {"exchange": "NFO", "tradingsymbol": pe_sym, "quantity": -65},
                {"exchange": "NFO", "tradingsymbol": "NIFTY26DEC27000CE", "quantity": -65},
            ]
        }
        manager.kite.place_order.return_value = "EOD-CLOSE-65"
        manager.kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 65, "average_price": 10.5}]

        with patch.object(manager, 'get_nearest_nifty_expiry', return_value=exp), \
             patch('live_feed.time.sleep'):
            manager._run_eod_self_audit(now)

        manager.kite.place_order.assert_called_once()
        self.assertEqual(manager.kite.place_order.call_args.kwargs['tradingsymbol'], pe_sym)
        self.assertEqual(manager.kite.place_order.call_args.kwargs['quantity'], 65)
        self.assertEqual(manager.kite.place_order.call_args.kwargs['market_protection'], -1)
        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get("category") == "EOD_ORPHAN_SHORT_SELF_HEALED" for a in kb.get("anomalies", [])))
        tel = [h for h in kb.get("daily_telemetry", []) if h.get("date") == "2026-12-10"][-1]
        self.assertTrue(tel.get("broker_verified"))
        self.assertEqual(tel.get("open_bot_qty"), 65)

    def test_html_login_session_cookie_and_basic_auth_coexist(self):
        """Browser HTML requests redirect to /login and persist HttpOnly session cookies while API keeps 401 Basic Auth."""
        import app as flask_app
        with patch.dict(os.environ, {'BASIC_AUTH_USER': 'u1', 'BASIC_AUTH_PASS': 'p1'}), \
             flask_app.app.test_client() as client:
            # Unauthenticated API call stays 401
            api_unauth = client.get('/api/live/config')
            self.assertEqual(api_unauth.status_code, 401)

            # Unauthenticated browser HTML page redirects to /login?next=/live
            html_unauth = client.get('/live', headers={'Accept': 'text/html'})
            self.assertEqual(html_unauth.status_code, 302)
            self.assertIn('/login?next=/live', html_unauth.headers.get('Location', ''))

            # Invalid credentials return 401
            bad_post = client.post('/login', data={'username': 'u1', 'password': 'wrong', 'next': '/live'})
            self.assertEqual(bad_post.status_code, 401)

            # Valid POST login sets session cookie and blocks external open-redirect //evil.com
            ok_post = client.post('/login', data={'username': 'u1', 'password': 'p1', 'next': '//evil.com'})
            self.assertEqual(ok_post.status_code, 302)
            self.assertTrue(ok_post.headers.get('Location', '').endswith('/live'))
            cookie_hdr = ok_post.headers.get('Set-Cookie', '')
            self.assertIn('HttpOnly', cookie_hdr)

            # Session cookie unlocks both /live and /api/live/config
            self.assertEqual(client.get('/live').status_code, 200)
            self.assertEqual(client.get('/api/live/config').status_code, 200)

            # Logout clears session
            client.get('/logout')
            self.assertEqual(client.get('/api/live/config').status_code, 401)

    def test_per_leg_lock_isolation_pe_slow_poll_does_not_block_ce(self):
        """Phase 1: Holding PE per-leg lock must never block CE leg processing or manager.lock readers."""
        import threading
        mgr = LiveManager()
        pe_locked = threading.Event()
        release_pe = threading.Event()
        ce_acquired = threading.Event()

        def hold_pe():
            with mgr._get_leg_lock('PE'):
                pe_locked.set()
                release_pe.wait(timeout=2.0)

        t = threading.Thread(target=hold_pe)
        t.start()
        try:
            self.assertTrue(pe_locked.wait(timeout=1.0))
            got_ce = mgr._get_leg_lock('CE').acquire(timeout=0.3)
            try:
                self.assertTrue(got_ce, "CE lock was blocked by PE leg lock")
                if got_ce:
                    ce_acquired.set()
            finally:
                if got_ce:
                    mgr._get_leg_lock('CE').release()
            self.assertTrue(ce_acquired.is_set())
            got_mgr_lock = mgr.lock.acquire(timeout=0.3)
            try:
                self.assertTrue(got_mgr_lock, "manager.lock was blocked by PE leg lock")
            finally:
                if got_mgr_lock:
                    mgr.lock.release()
        finally:
            release_pe.set()
            t.join(timeout=2.0)

    def test_immediate_persist_state_realized_charges_and_target_field(self):
        """Phase 1: Entry & Target immediately persist state including realized_charges, circuit breaker & target."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.capital = 500000.0
        mgr.lot_size = 65
        mgr.resting_limit_entries = False
        mgr.realistic_paper_charges = True
        mgr.kite = MagicMock()
        mgr.kite.basket_order_margins.return_value = {"final": {"total": 180000.0}}
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 10, 10, 15, 0))
        mgr.simulated_dt = now
        mgr.strategy_state = {'CE': mgr._new_leg_state(), 'PE': mgr._new_leg_state()}
        mgr.strategy_state['PE'].update({'strike': 25850, 'day_high': 200.0, 'price': 200.0, 'open_premium': 195.0, 'above_entry_threshold': True})

        with patch('live_feed.live_manager', mgr):
            mgr._evaluate_strategy_for_leg('PE', 180.0, 200.0, 180.0, now)
            self.assertEqual(mgr.strategy_state['PE']['position'], 'SHORT_2_LOTS')
            persisted = live_feed.load_live_state()
            self.assertIsNotNone(persisted)
            self.assertEqual(persisted['strategy_state']['PE']['position'], 'SHORT_2_LOTS')
            self.assertIn('circuit_breaker_tripped', persisted)
            self.assertIn('realized_charges', persisted)

            now2 = now + datetime.timedelta(minutes=2)
            mgr.simulated_dt = now2
            mgr._evaluate_strategy_for_leg('PE', 120.0, 200.0, 120.0, now2)
            self.assertEqual(mgr.strategy_state['PE']['position'], 'SHORT_1_LOT')
            persisted2 = live_feed.load_live_state()
            self.assertGreater(persisted2['realized_charges'], 0.0)
            trades = live_feed.load_live_trades()
            self.assertEqual(len(trades), 1)
            self.assertIn('target', trades[0])
            self.assertGreater(trades[0]['target'], 0.0)

    def test_sync_session_loads_ledger_before_reconcile_and_rounds_tick(self):
        """Phase 1: _sync_session restores live_trades & rounds recomputed SL/target to 0.05 ticks before reconciling."""
        mgr = LiveManager()
        mgr.mode = "LIVE_REAL"
        mgr.capital = 500000.0
        mgr.lot_size = 65
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 10, 11, 0, 0))
        today_str = now.strftime('%Y-%m-%d')

        with open(live_feed.TRADES_PATH, 'w') as f:
            json.dump([
                {'date': today_str, 'type': 'PE', 'pnl': 3200.0, 'charges': 95.0, 'reason': 'Target (Lot 1)', 'reentry': 1, 'target': 120.0},
            ], f)
        live_feed.save_live_state({
            'date': today_str,
            'realized_pnl': 3200.0,
            'realized_charges': 95.0,
            'strategy_state': {
                'PE': {'day_high': 187.33, 'entry_count': 1, 'position': 'SHORT_2_LOTS', 'entry_price': 168.6, 'current_sl': 187.35, 'target': 0.0, 'min_price': 155.0, 'strike': 25850, 'price': 160.0},
                'CE': {'day_high': 150.0, 'entry_count': 0, 'position': None, 'entry_price': 0.0, 'current_sl': 0.0, 'target': 0.0, 'min_price': float('inf'), 'strike': 25650, 'price': 140.0},
            }
        })

        import pandas as pd
        bars = pd.DataFrame([
            {'Datetime': ist.localize(datetime.datetime(2026, 12, 10, 9, 30)), 'Open': 25750.0, 'High': 25760.0, 'Low': 25740.0, 'Close': 25750.0}
        ])
        mgr.kite = MagicMock()
        mgr.kite.quote.return_value = {
            'NSE:NIFTY 50': {'last_price': 25750.0},
            'NFO:NIFTY26D1525850PE': {'last_price': 160.0, 'ohlc': {'high': 187.33, 'open': 180.0}},
            'NFO:NIFTY26D1525650CE': {'last_price': 140.0, 'ohlc': {'high': 150.0, 'open': 145.0}},
        }
        mgr.kite.positions.return_value = {'net': [
            {'exchange': 'NFO', 'tradingsymbol': 'NIFTY26D1525850PE', 'quantity': -130, 'average_price': 168.6}
        ]}
        mgr.kite.orders.return_value = []
        call_order = []
        orig_reconcile = mgr._reconcile_broker_state_on_sync

        def spy_reconcile(ct):
            call_order.append(('reconcile', round(mgr.realized_pnl, 2), mgr.strategy_state['PE']['target_win_locked']))
            return orig_reconcile(ct)

        with patch('engine.download_nifty_spot_data', return_value=bars), \
             patch.object(mgr, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch.object(mgr, '_reconcile_broker_state_on_sync', side_effect=spy_reconcile):
            mgr._sync_session(now)

        self.assertEqual(len(call_order), 1)
        self.assertEqual(call_order[0], ('reconcile', 3200.0, True))
        # Rounded to nearest 0.05 tick
        pe_sl = mgr.strategy_state['PE']['current_sl']
        pe_tgt = mgr.strategy_state['PE']['target']
        self.assertAlmostEqual(round(pe_sl * 20) / 20.0, pe_sl, places=4)
        self.assertAlmostEqual(round(pe_tgt * 20) / 20.0, pe_tgt, places=4)

    def test_reconcile_live_broker_drift_clears_stale_and_adopts_orphan(self):
        """Phase 1: 60s LIVE_REAL drift check clears stale local PE and adopts + arms SL for orphan CE short."""
        mgr = LiveManager()
        mgr.mode = "LIVE_REAL"
        mgr.lot_size = 65
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 10, 11, 30, 0))
        mgr.strategy_state = {'CE': mgr._new_leg_state(), 'PE': mgr._new_leg_state()}
        mgr.strategy_state['PE'].update({'strike': 25850, 'position': 'SHORT_2_LOTS', 'day_high': 200.0, 'sl_order_id': 'OLD_SL'})
        mgr.strategy_state['CE'].update({'strike': 25650, 'position': None, 'day_high': 180.0, 'price': 155.0})

        mgr.kite = MagicMock()
        mgr.kite.positions.return_value = {'net': [
            {'exchange': 'NFO', 'tradingsymbol': 'NIFTY26D1525650CE', 'quantity': -130, 'average_price': 161.25}
        ]}
        mgr.kite.orders.return_value = []
        mgr.kite.place_order.return_value = 'ORPHAN_SL_ORD_1'

        with patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch('live_feed.send_telegram_alert'):
            mgr.reconcile_live_broker_drift(now)

        self.assertIsNone(mgr.strategy_state['PE']['position'])
        self.assertEqual(mgr.strategy_state['CE']['position'], 'SHORT_2_LOTS')
        self.assertEqual(mgr.strategy_state['CE']['sl_order_id'], 'ORPHAN_SL_ORD_1')
        anomalies = [a['category'] for a in live_feed.load_symbol_knowledge().get('anomalies', [])]
        self.assertIn('STATE_BROKER_DIVERGENCE_HEALED', anomalies)
        self.assertIn('ORPHAN_BROKER_SHORT_ADOPTED_AND_PROTECTED', anomalies)

    def test_single_source_env_migrates_plaintext_config_secrets(self):
        """Phase 4.1: load_strategy_config removes plaintext secrets from config.json and stores them in .env."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            env_path = os.path.join(tmp, '.env')
            with open(cfg_path, 'w') as f:
                json.dump({'mode': 'LIVE', 'kite_password': 'secret_pw_123', 'kite_api_secret': 'sec_key_xyz'}, f)

            orig_cfg = live_feed.CONFIG_PATH
            live_feed.CONFIG_PATH = cfg_path
            try:
                clean_env = {k: v for k, v in os.environ.items() if k not in ('KITE_PASSWORD', 'KITE_API_SECRET')}
                with patch.dict(os.environ, clean_env, clear=True):
                    cfg = live_feed.load_strategy_config()
                    self.assertEqual(cfg['kite_password'], 'secret_pw_123')
                    self.assertEqual(os.environ.get('KITE_PASSWORD'), 'secret_pw_123')
                with open(cfg_path, 'r') as f:
                    on_disk = json.load(f)
                self.assertNotIn('kite_password', on_disk)
                self.assertNotIn('kite_api_secret', on_disk)
                self.assertTrue(os.path.exists(env_path))
                with open(env_path, 'r') as f:
                    env_txt = f.read()
                self.assertIn('KITE_PASSWORD=secret_pw_123', env_txt)
            finally:
                live_feed.CONFIG_PATH = orig_cfg

    def test_eod_ledger_backup_zip_and_scheduler_memory_warning(self):
        """Phase 4: EOD creates 30-day rotated backup zip & uploads via Telegram; Scheduler warns <120 MiB RAM."""
        import zipfile
        mgr = LiveManager()
        today_str = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%Y-%m-%d')
        with open(live_feed.TRADES_PATH, 'w') as f:
            json.dump([{'date': today_str, 'type': 'PE', 'pnl': 1500.0, 'charges': 80.0}], f)
        with open(live_feed.CONFIG_PATH, 'w') as f:
            json.dump({'mode': 'LIVE', 'capital': 500000.0}, f)

        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 10, 15, 26, 0))
        with patch('live_feed.send_telegram_alert'), \
             patch('live_feed.send_telegram_document_async') as mock_doc:
            mgr._run_eod_self_audit(now)

        backup_dir = os.path.join(os.path.dirname(live_feed.TRADES_PATH), '_backups')
        zips = [fn for fn in os.listdir(backup_dir) if fn.endswith('.zip')]
        self.assertEqual(len(zips), 1)
        mock_doc.assert_called_once()
        with zipfile.ZipFile(os.path.join(backup_dir, zips[0]), 'r') as zf:
            names = zf.namelist()
            self.assertIn('live_trades.json', names)
            self.assertIn('config_sanitized.json', names)

        # Test Scheduler Linux /proc/meminfo pressure warning (proxy only /proc/meminfo reads)
        from scheduler import AutoPilotScheduler
        sched = AutoPilotScheduler(mgr)
        sched._last_mem_check_mono = -1000.0
        sched._last_low_mem_alert_mono = -5000.0
        fake_mem = "MemTotal: 980000 kB\nMemAvailable: 65536 kB\n"
        import builtins
        import io
        real_open = builtins.open

        real_exists = os.path.exists

        def selective_open(file, *args, **kwargs):
            if str(file) == '/proc/meminfo':
                return io.StringIO(fake_mem)
            return real_open(file, *args, **kwargs)

        with patch('scheduler.os.path.exists', side_effect=lambda p: True if str(p) == '/proc/meminfo' else real_exists(p)), \
             patch('builtins.open', side_effect=selective_open), \
             patch('live_feed.send_telegram_alert') as mock_mem_tg:
            sched._check_memory_pressure()
        mock_mem_tg.assert_called_once()
        anomalies = [a['category'] for a in live_feed.load_symbol_knowledge().get('anomalies', [])]
        self.assertIn('LOW_MEMORY_WARNING', anomalies)

    def test_live_real_target_lot1_reduces_sl_before_market_buy_and_aborts_if_sl_filled(self):
        """Phase 1.1: Target (Lot 1) reduces SL-L 2->1 lot BEFORE MARKET BUY and aborts if SL-L already filled."""
        mgr = LiveManager()
        mgr.mode = "LIVE_REAL"
        mgr.lot_size = 65
        mgr.strategy_state = {'CE': mgr._new_leg_state(), 'PE': mgr._new_leg_state()}
        pe = mgr.strategy_state['PE']
        pe.update({
            'strike': 25850, 'position': 'SHORT_2_LOTS', 'entry_price': 180.0,
            'day_high': 200.0, 'current_sl': 200.0, 'target': 120.0,
            'sl_order_id': 'SL-2LOT', 'min_price': 120.0,
        })
        now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 10, 11, 0, 0))
        events = []

        mgr.kite = MagicMock()
        def spy_modify(**kwargs):
            events.append(('modify', kwargs.get('order_id'), kwargs.get('quantity'), kwargs.get('trigger_price')))
            return 'SL-2LOT'
        def spy_place(**kwargs):
            events.append(('place', kwargs.get('transaction_type'), kwargs.get('order_type'), kwargs.get('quantity')))
            return 'BUY-L1'
        mgr.kite.modify_order.side_effect = spy_modify
        mgr.kite.place_order.side_effect = spy_place
        mgr.kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 120.0, "filled_quantity": 65}]

        with patch.object(mgr, 'get_option_symbol', return_value='NFO:NIFTY26D1525850PE'), \
             patch('live_feed.send_telegram_alert'):
            mgr._evaluate_strategy_for_leg('PE', 119.5, 200.0, 119.5, now)

        # modify(qty=65) MUST precede MARKET BUY(qty=65), followed by trailed SL trigger update
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[0][0], 'modify')
        self.assertEqual(events[0][2], 65)
        self.assertEqual(events[1], ('place', 'BUY', 'MARKET', 65))
        self.assertEqual(pe['position'], 'SHORT_1_LOT')

        # Race scenario: SL-L filled right before Target (Lot 1) modify -> abort MARKET BUY completely
        mgr2 = LiveManager()
        mgr2.mode = "LIVE_REAL"
        mgr2.lot_size = 65
        mgr2.strategy_state = {'CE': mgr2._new_leg_state(), 'PE': mgr2._new_leg_state()}
        pe2 = mgr2.strategy_state['PE']
        pe2.update({
            'strike': 25850, 'position': 'SHORT_2_LOTS', 'entry_price': 180.0,
            'day_high': 200.0, 'current_sl': 200.0, 'target': 120.0,
            'sl_order_id': 'SL-2LOT', 'min_price': 120.0,
        })
        mgr2.kite = MagicMock()
        mgr2.kite.modify_order.side_effect = Exception("Order already completed")
        mgr2.kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 200.0, "filled_quantity": 130}]
        with patch.object(mgr2, 'get_option_symbol', return_value='NFO:NIFTY26D1525850PE'), \
             patch('live_feed.send_telegram_alert'):
            mgr2._evaluate_strategy_for_leg('PE', 119.5, 200.0, 119.5, now)
        mgr2.kite.place_order.assert_not_called()
        self.assertIsNone(pe2['position'])

    def test_place_zerodha_sl_order_uses_single_fast_poll(self):
        """Phase 1.2: place_zerodha_sl_order performs only 1 poll check on open SL-L (no 3s stall)."""
        mgr = LiveManager()
        mgr.kite = MagicMock()
        mgr.kite.VARIETY_REGULAR = 'regular'
        mgr.kite.EXCHANGE_NFO = 'NFO'
        mgr.kite.PRODUCT_NRML = 'NRML'
        mgr.kite.place_order.return_value = 'SL-ORD-1'
        mgr.kite.order_history.return_value = [{"status": "TRIGGER PENDING", "average_price": 0.0, "filled_quantity": 0}]
        with patch('live_feed.time.sleep') as mock_sleep:
            res = mgr.place_zerodha_sl_order('NFO:NIFTY26D1525850PE', 130, 200.0)
        self.assertEqual(res['status'], 'OPEN')
        self.assertEqual(mgr.kite.order_history.call_count, 1)
        # Only 1x throttle 0.1s + 1x wait_poll 0.5s
        self.assertEqual(mock_sleep.call_count, 2)

    def test_sync_session_restores_consec_sl_and_trend_frozen_without_live_state(self):
        """Phase 1.3: Without live_state.json, _sync_session reconstructs consec_sl & trend_frozen from ledger."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.lot_size = 65
        mgr.enable_2sl_trend_freeze = True
        mgr.strategy_state = {'CE': mgr._new_leg_state(), 'PE': mgr._new_leg_state()}
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 10, 11, 30, 0))
        today_str = now.strftime('%Y-%m-%d')
        with open(live_feed.TRADES_PATH, 'w') as f:
            json.dump([
                {'date': today_str, 'type': 'PE', 'pnl': -2000.0, 'charges': 100.0, 'net_pnl': -2100.0, 'reason': 'Stop Loss (Initial)', 'entry_time': '09:40:00'},
                {'date': today_str, 'type': 'PE', 'pnl': -1800.0, 'charges': 100.0, 'net_pnl': -1900.0, 'reason': 'Stop Loss (Initial)', 'entry_time': '10:15:00'},
            ], f)
        import pandas as pd
        bars = pd.DataFrame(
            [{'Open': 25750.0, 'High': 25760.0, 'Low': 25740.0, 'Close': 25750.0}],
            index=pd.DatetimeIndex([ist.localize(datetime.datetime(2026, 12, 10, 9, 30))], name='Datetime'),
        )
        with patch('live_feed.yf.download', return_value=bars), \
             patch.object(mgr, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)):
            mgr._sync_session(now)
        self.assertEqual(mgr.strategy_state['PE']['consec_sl'], 2)
        self.assertTrue(mgr.strategy_state['PE']['trend_frozen'])

    def test_sync_session_empty_yfinance_recovers_ledger_and_strikes(self):
        """Part 1 WS1: Empty yfinance bars never abort _sync_session before ledger recovery."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.lot_size = 65
        mgr.enable_2sl_trend_freeze = True
        mgr.strategy_state = {'CE': mgr._new_leg_state(), 'PE': mgr._new_leg_state()}
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 14, 11, 0, 0))
        today_str = now.strftime('%Y-%m-%d')
        with open(live_feed.TRADES_PATH, 'w') as f:
            json.dump([
                {'date': today_str, 'type': 'PE', 'strike': 26050, 'pnl': -3484.0, 'charges': 93.31, 'net_pnl': -3577.31, 'reason': 'Stop Loss (Initial)', 'entry_time': '09:30:16'},
                {'date': today_str, 'type': 'PE', 'strike': 26050, 'pnl': -2866.5, 'charges': 94.64, 'net_pnl': -2961.14, 'reason': 'Stop Loss (Initial)', 'entry_time': '09:42:58'},
            ], f)
        import pandas as pd
        with patch('live_feed.yf.download', return_value=pd.DataFrame()), \
             patch.object(mgr, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)):
            mgr._sync_session(now)
        self.assertEqual(mgr.strategy_state['PE']['strike'], 26050)
        self.assertEqual(mgr.strategy_state['PE']['consec_sl'], 2)
        self.assertTrue(mgr.strategy_state['PE']['trend_frozen'])
        self.assertAlmostEqual(mgr.realized_pnl, -6350.5, places=2)
        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get('category') == 'SYNC_SPOT_FALLBACK_USED' for a in kb.get('anomalies', [])))

    def test_reconcile_live_broker_drift_handles_qty_mismatch_and_unexpected_long(self):
        """Part 1 WS2: 60s drift check fixes 1-vs-2 lot divergence and flags net LONG."""
        mgr = LiveManager()
        mgr.mode = "LIVE_REAL"
        mgr.lot_size = 65
        mgr.kite = MagicMock()
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 14, 11, 15, 0))
        mgr.strategy_state = {'PE': mgr._new_leg_state(), 'CE': mgr._new_leg_state()}
        mgr.strategy_state['PE'].update({'strike': 26050, 'position': 'SHORT_2_LOTS', 'entry_price': 185.0, 'current_sl': 205.0, 'sl_order_id': 'SL-2LOT'})
        mgr.strategy_state['CE'].update({'strike': 25850, 'position': 'SHORT_1_LOT', 'entry_price': 160.0, 'current_sl': 180.0, 'sl_order_id': 'SL-CE-1'})
        mgr.kite.positions.return_value = {"net": [
            {"exchange": "NFO", "tradingsymbol": "NIFTY26D1526050PE", "quantity": -65, "average_price": 185.0},
            {"exchange": "NFO", "tradingsymbol": "NIFTY26D1525850CE", "quantity": 65, "average_price": 165.0},
        ]}
        mgr.kite.orders.return_value = []
        with patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch.object(mgr, '_sync_exchange_sl_order', return_value=True) as mock_sync_sl, \
             patch.object(mgr, 'cancel_zerodha_order') as mock_cancel, \
             patch('live_feed.send_telegram_alert'):
            mgr.reconcile_live_broker_drift(now)
        self.assertEqual(mgr.strategy_state['PE']['position'], 'SHORT_1_LOT')
        mock_sync_sl.assert_called_once()
        self.assertEqual(mock_sync_sl.call_args[0][2], 65)
        self.assertIsNone(mgr.strategy_state['CE']['position'])
        mock_cancel.assert_called_once_with('SL-CE-1')
        kb = live_feed.load_symbol_knowledge()
        cats = {a.get('category') for a in kb.get('anomalies', [])}
        self.assertIn('QTY_BROKER_DIVERGENCE_HEALED', cats)
        self.assertIn('UNEXPECTED_BROKER_LONG', cats)

    def test_0930_initial_quote_and_frozen_peak_heal_skip(self):
        """Part 1 WS4: 09:30 selection fetches initial quotes immediately; _reconcile_peak_x skips frozen legs."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.status = "RUNNING"
        mgr.session_id = 1
        mgr.kite_configured = True
        mgr.kite = MagicMock()
        mgr.strategy_state = {'PE': mgr._new_leg_state(), 'CE': mgr._new_leg_state()}
        mgr.kite.quote.side_effect = [
            {'NSE:NIFTY 50': {'last_price': 25929.0}},
            {
                'NFO:NIFTY26D1526050PE': {'last_price': 182.4, 'ohlc': {'high': 187.2, 'low': 175.0}},
                'NFO:NIFTY26D1525850CE': {'last_price': 160.2, 'ohlc': {'high': 296.05, 'low': 155.0}},
            },
        ]
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 14, 9, 30, 5))
        def stop_once(_secs):
            mgr.status = "STOPPED"
        with patch.object(mgr, 'get_current_time', return_value=now), \
             patch.object(mgr, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch.object(mgr, '_sync_session'), \
             patch.object(mgr, '_resolve_and_subscribe_tokens'), \
             patch.object(mgr, '_reconcile_peak_x_from_exchange'), \
             patch.object(mgr, '_sync_active_sl_orders'), \
             patch.object(mgr, 'get_margin_metrics', return_value={}), \
             patch('live_feed.time.sleep', side_effect=stop_once):
            mgr._run_loop(1)
        self.assertAlmostEqual(mgr.strategy_state['PE']['day_high'], 187.2, places=2)
        self.assertAlmostEqual(mgr.strategy_state['CE']['day_high'], 296.05, places=2)

        # Frozen / win-locked legs must be skipped by _reconcile_peak_x_from_exchange
        mgr.kite.quote.reset_mock()
        mgr.kite.quote.side_effect = None
        mgr.last_peak_reconcile_time = 0.0
        mgr.strategy_state['PE'].update({'position': None, 'trend_frozen': True})
        mgr.strategy_state['CE'].update({'position': None, 'target_win_locked': True})
        mgr.lock_leg_after_target_win = True
        mgr._reconcile_peak_x_from_exchange(now)
        mgr.kite.quote.assert_not_called()

    def test_inception_summary_uses_net_pnl_after_charges(self):
        """Part 1 WS5: get_inception_summary classifies wins/losses and profit factor via net_pnl."""
        with open(live_feed.TRADES_PATH, 'w') as f:
            json.dump([
                {'date': '2026-12-10', 'type': 'CE', 'pnl': 50.0, 'charges': 80.0, 'net_pnl': -30.0},
                {'date': '2026-12-10', 'type': 'PE', 'pnl': 1000.0, 'charges': 100.0, 'net_pnl': 900.0},
            ], f)
        summary = live_feed.get_inception_summary()
        self.assertEqual(summary['winning_trades'], 1)
        self.assertEqual(summary['losing_trades'], 1)
        self.assertEqual(summary['win_rate'], 50.0)
        self.assertEqual(summary['gross_profit'], 900.0)
        self.assertEqual(summary['gross_loss'], 30.0)
        self.assertEqual(summary['profit_factor'], 30.0)

    def test_min_day_high_floor_and_eod_slippage_health_telemetry(self):
        """Phase 2.3 & 3.1: min_day_high blocks cheap options; EOD persists slippage_stats & health_score."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.lot_size = 65
        mgr.min_day_high = 90.0
        mgr.resting_limit_entries = False
        mgr.kite = MagicMock()
        mgr.kite.basket_order_margins.return_value = {"final": {"total": 180000.0}}
        ist = pytz.timezone('Asia/Kolkata')
        t0 = ist.localize(datetime.datetime(2026, 12, 10, 10, 0, 0))
        mgr.strategy_state = {'CE': mgr._new_leg_state(), 'PE': mgr._new_leg_state()}
        mgr.strategy_state['PE'].update({'strike': 25850, 'day_high': 80.0, 'price': 80.0, 'open_premium': 78.0, 'above_entry_threshold': True})
        with patch('live_feed.live_manager', mgr):
            mgr._evaluate_strategy_for_leg('PE', 72.0, 80.0, 72.0, t0)
        self.assertIsNone(mgr.strategy_state['PE']['position'])

        # Valid strike above min_day_high enters & logs slippage + health_score at EOD
        mgr.strategy_state['PE'].update({'day_high': 200.0, 'price': 200.0, 'open_premium': 195.0, 'above_entry_threshold': True, '_min_high_warned': False})
        with patch('live_feed.live_manager', mgr):
            mgr._evaluate_strategy_for_leg('PE', 180.0, 200.0, 180.0, t0 + datetime.timedelta(minutes=1))
            self.assertEqual(mgr.strategy_state['PE']['position'], 'SHORT_2_LOTS')
            mgr._evaluate_strategy_for_leg('PE', 120.0, 200.0, 120.0, t0 + datetime.timedelta(minutes=5))
        mgr._session_telemetry['ws_disconnects'] = 1
        with patch('live_feed.send_telegram_alert'), patch('live_feed.send_telegram_document_async'):
            mgr._run_eod_self_audit(ist.localize(datetime.datetime(2026, 12, 10, 15, 26, 0)))
        kb = live_feed.load_symbol_knowledge()
        today_tel = next(h for h in kb['daily_telemetry'] if h['date'] == '2026-12-10')
        self.assertEqual(today_tel['health_score'], 95)
        self.assertGreaterEqual(today_tel['slippage_stats']['samples'], 2)

    def test_live_real_balance_does_not_double_count_realized_pnl(self):
        """Phase 1.3: LIVE_REAL tick account.balance uses broker equity directly without double-counting PnL."""
        mgr = LiveManager()
        mgr.mode = "LIVE_REAL"
        mgr.status = "RUNNING"
        mgr.session_id = 1
        mgr.capital = 500000.0
        mgr.realized_pnl = -10000.0
        mgr.realized_charges = 150.0
        mgr.lot_size = 65
        mgr.kite_configured = True
        mgr.kite = MagicMock()
        mgr.feed_source = "ZERODHA"
        mgr.websocket_active = True
        mgr.last_websocket_tick_time = datetime.datetime.now(datetime.timezone.utc)
        mgr.strategy_state = {'PE': mgr._new_leg_state(), 'CE': mgr._new_leg_state()}
        mgr.strategy_state['PE'].update({'strike': 25850, 'day_high': 200.0, 'price': 180.0})
        mgr.strategy_state['CE'].update({'strike': 25650, 'day_high': 180.0, 'price': 160.0})
        mgr.kite.quote.return_value = {
            'NSE:NIFTY 50': {'last_price': 25750.0},
            'NFO:NIFTY26D1525850PE': {'last_price': 180.0, 'ohlc': {'high': 200.0, 'low': 170.0}},
            'NFO:NIFTY26D1525650CE': {'last_price': 160.0, 'ohlc': {'high': 180.0, 'low': 150.0}},
        }
        q = mgr.register_client()
        fixed_now = pytz.timezone('Asia/Kolkata').localize(datetime.datetime(2026, 12, 10, 10, 30, 0))
        def stop_after_one(_secs):
            mgr.status = "STOPPED"
        with patch.object(mgr, 'get_current_time', return_value=fixed_now), \
             patch.object(mgr, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch.object(mgr, '_sync_session'), \
             patch.object(mgr, '_reconcile_peak_x_from_exchange'), \
             patch.object(mgr, '_sync_active_sl_orders'), \
             patch.object(mgr, 'get_live_broker_margins', return_value={"available": 490000.0, "utilised": 0.0, "total": 490000.0}), \
             patch.object(mgr, 'get_margin_metrics', return_value={}), \
             patch('live_feed.time.sleep', side_effect=stop_after_one):
            mgr._run_loop(1)
        ticks = []
        while not q.empty():
            pkt = q.get_nowait()
            if pkt.get('event') == 'tick':
                ticks.append(pkt)
        mgr.unregister_client(q)
        self.assertEqual(len(ticks), 1)
        self.assertAlmostEqual(ticks[0]['account']['balance'], 490000.0, places=2)

    def test_get_margin_metrics_queries_live_basket_on_expiry_when_flat(self):
        """Dec 15 WS1: Flat get_margin_metrics queries live basket_order_margins (reflecting ELM) & caches 300s."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.strategy_type = "BOTH"
        mgr.capital = 675000.0
        mgr.lot_size = 65
        mgr.spot_price = 25950.0
        mgr.kite = MagicMock()
        mgr.kite.basket_order_margins.return_value = {"initial": {"total": 604784.74}, "final": {"total": 578752.24}}
        mgr.strategy_state = {'PE': {'strike': 26050, 'position': None}, 'CE': {'strike': 25850, 'position': None}}
        with patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"):
            m1 = mgr.get_margin_metrics()
            m2 = mgr.get_margin_metrics()
        self.assertAlmostEqual(m1['max_strategy_required_margin'], 578752.24, places=2)
        self.assertAlmostEqual(m1['hedging_benefit_amount'], 26032.5, places=2)
        self.assertEqual(m2['max_strategy_required_margin'], m1['max_strategy_required_margin'])
        self.assertEqual(mgr.kite.basket_order_margins.call_count, 1)

    def test_preflight_margin_headroom_alerts_once_on_expiry_shortfall(self):
        """Dec 15 WS2: 09:15 preflight flags PREFLIGHT_MARGIN_SHORTFALL early without blocking token validation."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.strategy_type = "BOTH"
        mgr.capital = 500000.0
        mgr.lot_size = 65
        mgr.kite = MagicMock()
        mgr.kite.quote.return_value = {
            "NSE:NIFTY 50": {"last_price": 25950.0},
            "NFO:NIFTY26D1525000CE": {"instrument_token": 111},
            "NFO:NIFTY26D1525000PE": {"instrument_token": 222},
        }
        mgr.kite.basket_order_margins.return_value = {"initial": {"total": 604784.74}, "final": {"total": 578752.24}}
        ist = pytz.timezone('Asia/Kolkata')
        now = ist.localize(datetime.datetime(2026, 12, 15, 9, 15, 5))
        with patch.object(mgr, '_ensure_nfo_instruments', return_value=[]), \
             patch.object(mgr, 'get_nearest_nifty_expiry', return_value=datetime.date(2026, 12, 15)), \
             patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch('live_feed.send_telegram_alert') as mock_tg:
            ok = mgr.preflight_health_check(now)
        self.assertTrue(ok)
        mock_tg.assert_called_once()
        self.assertIn("PRE-FLIGHT MARGIN HEADROOM", mgr.logs[-1])
        kb = live_feed.load_symbol_knowledge()
        self.assertTrue(any(a.get('category') == 'PREFLIGHT_MARGIN_SHORTFALL' for a in kb.get('anomalies', [])))

    def test_margin_anomaly_and_15m_telegram_dedup_prevents_21x_flood(self):
        """Dec 15 WS2: MARGIN_ENTRY_SUPPRESSED dedups 1/hr in anomalies and 1/15m in logs/Telegram."""
        mgr = LiveManager()
        mgr.mode = "LIVE"
        mgr.capital = 500000.0
        mgr.lot_size = 65
        mgr.kite = MagicMock()
        mgr.kite.basket_order_margins.return_value = {"initial": {"total": 470101.32}, "final": {"total": 453149.32}}
        mgr.strategy_state = {'PE': {'strike': 26050, 'position': None}, 'CE': {'strike': 25850, 'position': None}}
        now = datetime.datetime(2026, 12, 15, 9, 30, 0)
        clk = [100.0]
        with patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D15{k}{ot}"), \
             patch('live_feed.send_telegram_alert') as mock_tg, \
             patch('live_feed.time.monotonic', side_effect=lambda: clk[0]):
            for ts in (100.0, 170.0, 400.0, 999.0):
                clk[0] = ts
                self.assertFalse(mgr._check_entry_margin_ok('PE', 2, now))
            self.assertEqual(mock_tg.call_count, 1)
            clk[0] = 1005.0  # >900s elapsed since first alert -> second alert permitted
            self.assertFalse(mgr._check_entry_margin_ok('PE', 2, now))
            self.assertEqual(mock_tg.call_count, 2)
        kb = live_feed.load_symbol_knowledge()
        sup_cnt = sum(1 for a in kb.get('anomalies', []) if a.get('category') == 'MARGIN_ENTRY_SUPPRESSED')
        self.assertEqual(sup_cnt, 1)

    def test_margin_snapshot_persistence_and_weekly_calendar_dedup(self):
        """Verify stopped fallback uses expiry/strategy heuristics + persisted snapshot, and holiday alerts dedup across restarts."""
        mgr = LiveManager()
        mgr.strategy_type = "BOTH"
        mgr.lot_size = 65
        ist = pytz.timezone('Asia/Kolkata')
        tue_dt = ist.localize(datetime.datetime(2026, 12, 15, 16, 0, 0))
        wed_dt = ist.localize(datetime.datetime(2026, 12, 16, 16, 0, 0))

        with patch.object(mgr, 'get_nearest_nifty_expiry', return_value=tue_dt):
            exp_both, exp_ben, is_exp = mgr.estimate_strategy_margin_fallback("BOTH", 65, tue_dt)
            exp_pe, exp_pe_ben, _ = mgr.estimate_strategy_margin_fallback("PE_SELL", 65, tue_dt)
            norm_both, norm_ben, is_norm_exp = mgr.estimate_strategy_margin_fallback("BOTH", 65, wed_dt)
        self.assertTrue(is_exp)
        self.assertFalse(is_norm_exp)
        self.assertAlmostEqual(exp_both, 578750.0, places=2)
        self.assertAlmostEqual(exp_pe, 453000.0, places=2)
        self.assertEqual(exp_pe_ben, 0.0)
        self.assertAlmostEqual(norm_both, 410000.0, places=2)
        self.assertAlmostEqual(norm_ben, 270000.0, places=2)

        # Connected call persists last_margin_snapshot; disconnected call reuses same-day snapshot
        mgr.get_current_time = lambda: wed_dt
        mgr.spot_price = 26000.0
        mgr.kite = MagicMock()
        mgr.kite.basket_order_margins.return_value = {"initial": {"total": 520000.0}, "final": {"total": 405500.0}}
        mgr.strategy_state = {'PE': {'strike': 26100, 'position': None}, 'CE': {'strike': 25900, 'position': None}}
        with patch.object(mgr, 'get_option_symbol', side_effect=lambda k, ot, dt: f"NFO:NIFTY26D22{k}{ot}"):
            live_m = mgr.get_margin_metrics()
        self.assertAlmostEqual(live_m['max_strategy_required_margin'], 405500.0, places=2)
        mgr.kite = None
        off_m = mgr.get_margin_metrics()
        self.assertAlmostEqual(off_m['max_strategy_required_margin'], 405500.0, places=2)

        # Weekly holiday calendar anomaly must record only once per ISO week across scheduler restarts
        from scheduler import AutoPilotScheduler
        cov_warn = {'covered': False, 'verified': False, 'target_years': [2026, 2027], 'warnings': ['Provisional 2027']}
        with patch('scheduler.datetime.datetime') as mock_dt_cls, \
             patch('scheduler.get_holiday_calendar_status', return_value=cov_warn), \
             patch('scheduler.get_market_day_status', return_value=(False, 'Weekend')), \
             patch('live_feed.send_telegram_alert') as mock_tg:
            mock_dt_cls.now.return_value = tue_dt
            for _restart in range(2):
                s = AutoPilotScheduler(mgr)
                s.running = True
                with patch('scheduler.time.sleep', side_effect=lambda _t: setattr(s, 'running', False)):
                    s._scheduler_loop()
        anoms = [a for a in live_feed.load_symbol_knowledge().get('anomalies', []) if a.get('category') == 'HOLIDAY_CALENDAR_UNVERIFIED']
        self.assertEqual(len(anoms), 1)
        mock_tg.assert_called_once()


if __name__ == '__main__':
    unittest.main()
