import base64
import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'backtester'))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'live_bot'))

import app as app_module
import live_feed


class TestAppRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_paths = (
            live_feed.CONFIG_PATH,
            live_feed.TRADES_PATH,
            live_feed.LIVE_STATE_PATH,
            live_feed.SYMBOL_KNOWLEDGE_PATH,
        )
        live_feed.CONFIG_PATH = os.path.join(self.tmpdir.name, 'config.json')
        live_feed.TRADES_PATH = os.path.join(self.tmpdir.name, 'live_trades.json')
        live_feed.LIVE_STATE_PATH = os.path.join(self.tmpdir.name, 'live_state.json')
        live_feed.SYMBOL_KNOWLEDGE_PATH = os.path.join(self.tmpdir.name, 'symbol_knowledge.json')

        self.orig_status = live_feed.live_manager.status
        self.orig_mode = live_feed.live_manager.mode
        live_feed.live_manager.status = 'STOPPED'
        live_feed.live_manager.mode = 'MOCK'
        live_feed.autopilot_scheduler.manually_stopped_today = False

        app_module.app.config['TESTING'] = True
        self.client = app_module.app.test_client()
        token = base64.b64encode(b'admin:admin').decode('ascii')
        self.auth_hdr = {'Authorization': f'Basic {token}'}

    def tearDown(self):
        try:
            if live_feed.live_manager.status != 'STOPPED':
                live_feed.live_manager.stop()
        finally:
            live_feed.live_manager.status = self.orig_status
            live_feed.live_manager.mode = self.orig_mode
            (
                live_feed.CONFIG_PATH,
                live_feed.TRADES_PATH,
                live_feed.LIVE_STATE_PATH,
                live_feed.SYMBOL_KNOWLEDGE_PATH,
            ) = self.orig_paths
            self.tmpdir.cleanup()

    def test_csrf_enforced_on_cookie_post_and_allows_matching_origin(self):
        with patch.dict(os.environ, {'BASIC_AUTH_USER': 'admin', 'BASIC_AUTH_PASS': 'admin'}, clear=False):
            login_res = self.client.post('/login', data={'username': 'admin', 'password': 'admin'})
            self.assertEqual(login_res.status_code, 302)

            # Missing Origin / Referer on cookie POST must return 403
            r_missing = self.client.post('/api/live/config', json={'capital': 600000})
            self.assertEqual(r_missing.status_code, 403)

            # Cross-origin POST must return 403
            r_evil = self.client.post(
                '/api/live/config',
                json={'capital': 600000},
                headers={'Origin': 'https://evil.example'},
            )
            self.assertEqual(r_evil.status_code, 403)

            # Sec-Fetch-Site: cross-site must return 403 even with matching host
            r_fetch_site = self.client.post(
                '/api/live/config',
                json={'capital': 600000},
                headers={'Origin': 'http://localhost', 'Sec-Fetch-Site': 'cross-site'},
            )
            self.assertEqual(r_fetch_site.status_code, 403)

            # Same-origin cookie POST succeeds and hot-reloads runaway parameters when running
            live_feed.live_manager.status = 'RUNNING'
            r_ok = self.client.post(
                '/api/live/config',
                json={
                    'capital': 600000,
                    'runaway_block_pct': 35.0,
                    'runaway_unlock_on_reversion': False,
                    'entry_cutoff_time': '14:05',
                    'min_day_high': 115.0,
                },
                headers={'Origin': 'http://localhost'},
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertAlmostEqual(live_feed.live_manager.runaway_block_pct, 0.35, places=4)
            self.assertFalse(live_feed.live_manager.runaway_unlock_on_reversion)
            self.assertEqual(live_feed.live_manager.entry_cutoff_time, '14:05')
            self.assertAlmostEqual(live_feed.live_manager.min_day_high, 115.0, places=2)

    def test_after_hours_stopped_hydration_across_health_margin_and_stream(self):
        today_str = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%Y-%m-%d')
        with open(live_feed.CONFIG_PATH, 'w') as f:
            json.dump({'mode': 'LIVE', 'capital': 500000.0, 'lot_size': 65}, f)
        with open(live_feed.TRADES_PATH, 'w') as f:
            json.dump([
                {'date': '2026-12-09', 'type': 'CE', 'pnl': 1000.0, 'charges': 100.0},
                {'date': today_str, 'type': 'PE', 'pnl': 8500.0, 'charges': 134.82},
            ], f)

        with patch.dict(os.environ, {'BASIC_AUTH_USER': 'admin', 'BASIC_AUTH_PASS': 'admin'}, clear=False):
            h_res = self.client.get('/api/live/health', headers=self.auth_hdr)
            self.assertEqual(h_res.status_code, 200)
            health = h_res.get_json()
            self.assertEqual(health['mode'], 'LIVE')
            self.assertAlmostEqual(health['realized_net_pnl'], 8365.18, places=2)
            self.assertTrue(health['nearest_expiry'])

            m_res = self.client.get('/api/live/margin-info', headers=self.auth_hdr)
            self.assertEqual(m_res.status_code, 200)
            margin = m_res.get_json()
            self.assertEqual(margin['mode'], 'LIVE')
            self.assertAlmostEqual(margin['total_account_balance'], 508365.18, places=2)

            s_res = self.client.get('/api/live/stream', headers=self.auth_hdr, buffered=False)
            self.assertEqual(s_res.status_code, 200)
            try:
                first_chunk = next(iter(s_res.response)).decode('utf-8')
            finally:
                s_res.close()
            payload = json.loads(first_chunk.split('data: ', 1)[1].strip())
            self.assertEqual(payload['event'], 'status')
            self.assertEqual(payload['mode'], 'LIVE')
            self.assertTrue(payload['expiry'])
            self.assertAlmostEqual(payload['account']['net_realized_pnl'], 8365.18, places=2)

            # Check /api/live/trades ?date, ?offset, and ?limit filtering
            t_filtered = self.client.get(f'/api/live/trades?date={today_str}&limit=1', headers=self.auth_hdr)
            self.assertEqual(t_filtered.status_code, 200)
            rows = t_filtered.get_json()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['date'], today_str)

            t_offset = self.client.get('/api/live/trades?offset=1&limit=1', headers=self.auth_hdr)
            self.assertEqual(t_offset.status_code, 200)
            self.assertEqual(len(t_offset.get_json()), 1)

            t_bad = self.client.get('/api/live/trades?limit=abc', headers=self.auth_hdr)
            self.assertEqual(t_bad.status_code, 400)

    def test_live_control_and_backtest_parity(self):
        with patch.dict(os.environ, {'BASIC_AUTH_USER': 'admin', 'BASIC_AUTH_PASS': 'admin'}, clear=False):
            start_res = self.client.post(
                '/api/live/control',
                json={'action': 'start', 'mode': 'MOCK', 'capital': 500000, 'lot_size': 65},
                headers=self.auth_hdr,
            )
            self.assertEqual(start_res.status_code, 200)
            self.assertEqual(start_res.get_json()['manager_status'], 'RUNNING')

            stop_res = self.client.post(
                '/api/live/control',
                json={'action': 'stop'},
                headers=self.auth_hdr,
            )
            self.assertEqual(stop_res.status_code, 200)
            self.assertEqual(stop_res.get_json()['manager_status'], 'STOPPED')

            # Playback API accepts Phase B guardrails cleanly
            with patch.object(app_module.playback_manager, 'start') as mock_pb_start:
                pb_res = self.client.post(
                    '/api/playback/control',
                    json={'action': 'start', 'date': '2026-12-10', 'entry_cutoff_time': '13:45', 'min_day_high': 110},
                    headers=self.auth_hdr,
                )
            self.assertEqual(pb_res.status_code, 200)
            mock_pb_start.assert_called_once()
            self.assertEqual(mock_pb_start.call_args.kwargs['entry_cutoff_time'], '13:45')
            self.assertEqual(mock_pb_start.call_args.kwargs['min_day_high'], 110.0)
            self.assertEqual(mock_pb_start.call_args.kwargs['capital'], 500000.0)

            # Build synthetic dataframe for /api/backtest parity test
            import pandas as pd
            ist = pytz.timezone('Asia/Kolkata')
            base = ist.localize(datetime.datetime(2026, 12, 10, 9, 15))
            bars = []
            for m in range(376):
                dt = base + datetime.timedelta(minutes=m)
                spot = 22900.0 if m < 20 else 23300.0
                bars.append({'Datetime': dt, 'Open': spot, 'High': spot + 2, 'Low': spot - 2, 'Close': spot, 'Volume': 100})
            df = pd.DataFrame(bars)

            with patch.object(app_module, 'download_nifty_spot_data', return_value=df):
                bt_res = self.client.post(
                    '/api/backtest',
                    json={'symbol': '^NSEI', 'period': '1mo', 'strategy_type': 'PE_SELL', 'iv': 20},
                    headers=self.auth_hdr,
                )
            self.assertEqual(bt_res.status_code, 200)
            metrics = bt_res.get_json()
            self.assertGreater(metrics['total_trades'], 0)
            self.assertGreater(metrics['trade_log'][0]['Charges'], 60.0)

            with patch.object(app_module, 'download_nifty_spot_data', return_value=df):
                bt_floor = self.client.post(
                    '/api/backtest',
                    json={'symbol': '^NSEI', 'period': '1mo', 'strategy_type': 'PE_SELL', 'iv': 20, 'min_day_high': 5000},
                    headers=self.auth_hdr,
                )
            self.assertEqual(bt_floor.status_code, 200)
            self.assertEqual(bt_floor.get_json()['total_trades'], 0)

    def test_stopped_margin_info_respects_strategy_expiry_and_last_snapshot(self):
        today_str = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).strftime('%Y-%m-%d')
        with patch.dict(os.environ, {'BASIC_AUTH_USER': 'admin', 'BASIC_AUTH_PASS': 'admin'}, clear=False):
            # 1) Persisted same-day live snapshot wins over static estimate when STOPPED
            with open(live_feed.CONFIG_PATH, 'w') as f:
                json.dump({'mode': 'LIVE', 'capital': 675000.0, 'strategy_type': 'BOTH', 'lot_size': 65}, f)
            with open(live_feed.SYMBOL_KNOWLEDGE_PATH, 'w') as f:
                json.dump({
                    'expiries': {},
                    'anomalies': [],
                    'last_margin_snapshot': {
                        'date': today_str,
                        'strategy_type': 'BOTH',
                        'lot_size': 65,
                        'required_margin': 578752.24,
                        'hedging_benefit': 26032.5,
                    },
                }, f)
            m_snap = self.client.get('/api/live/margin-info', headers=self.auth_hdr).get_json()
            self.assertAlmostEqual(m_snap['max_strategy_required_margin'], 578752.24, places=2)
            self.assertAlmostEqual(m_snap['hedging_benefit_amount'], 26032.5, places=2)
            self.assertAlmostEqual(m_snap['total_account_balance'], 675000.0, places=2)

            # 2) Switching strategy_type to PE_SELL ignores BOTH snapshot and uses single-leg estimate
            with open(live_feed.CONFIG_PATH, 'w') as f:
                json.dump({'mode': 'LIVE', 'capital': 675000.0, 'strategy_type': 'PE_SELL', 'lot_size': 65}, f)
            m_pe = self.client.get('/api/live/margin-info', headers=self.auth_hdr).get_json()
            self.assertIn(m_pe['max_strategy_required_margin'], (340000.0, 453000.0))
            self.assertEqual(m_pe['hedging_benefit_amount'], 0.0)


if __name__ == '__main__':
    unittest.main()
