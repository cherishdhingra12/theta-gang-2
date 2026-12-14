import os
import sys

# Add project subdirectories to sys.path so all imports resolve seamlessly
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'backtester'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'live_bot'))
import fcntl
import datetime
import hashlib
import hmac
import html
import queue
import json
import traceback
from urllib.parse import urlparse
import pytz

def load_env_file():
    env_path = os.path.join(os.path.dirname(__file__), '.env')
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

# Prevent multiple instances of the trading bot from running concurrently
lock_file = None

def acquire_lock():
    global lock_file
    try:
        lock_file = open('/tmp/nifty_bot.lock', 'w')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_file.write(str(os.getpid()))
        lock_file.flush()
    except IOError:
        print("CRITICAL: Another instance of the nifty-bot is already running. Exiting to prevent duplication.")
        sys.exit(1)

from flask import Flask, request, jsonify, render_template, Response, send_from_directory, session, redirect, url_for
from engine import download_nifty_spot_data, run_backtest, generate_performance_metrics
from playback import playback_manager
from live_feed import live_manager
import pandas as pd

app = Flask(__name__, template_folder='templates', static_folder='static')
app.secret_key = (
    os.environ.get('FLASK_SECRET_KEY')
    or hmac.new(
        b'theta_gang_2_web_session_v1',
        f"{os.environ.get('BASIC_AUTH_USER', 'admin')}:{os.environ.get('BASIC_AUTH_PASS', 'admin')}:{os.environ.get('KITE_API_SECRET', '')}".encode('utf-8'),
        hashlib.sha256,
    ).digest()
)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=7),
)

def _safe_next_url(target):
    if isinstance(target, str) and target.startswith('/') and not target.startswith('//'):
        return target
    return '/live'

def check_auth(username, password):
    expected_user = os.environ.get('BASIC_AUTH_USER', 'admin')
    expected_pass = os.environ.get('BASIC_AUTH_PASS', 'admin')
    return (
        isinstance(username, str)
        and isinstance(password, str)
        and hmac.compare_digest(username.encode('utf-8'), expected_user.encode('utf-8'))
        and hmac.compare_digest(password.encode('utf-8'), expected_pass.encode('utf-8'))
    )

def authenticate():
    return Response(
        'Could not verify your access level for that URL.\n'
        'You have to login with proper credentials', 401,
        {'WWW-Authenticate': 'Basic realm="Login Required"'}
    )

@app.route('/login', methods=['GET', 'POST'])
def login():
    next_url = _safe_next_url(request.values.get('next', '/live'))
    error_msg = ''
    status_code = 200
    if request.method == 'POST':
        username = request.form.get('username', '')
        password = request.form.get('password', '')
        if check_auth(username, password):
            session.clear()
            session.permanent = True
            session['authenticated_user'] = username
            return redirect(next_url)
        error_msg = 'Invalid username or password.'
        status_code = 401
    err_html = f'<div style="color:#F87171;background:#450A0A;border:1px solid #991B1B;padding:10px;border-radius:8px;margin-bottom:14px;font-size:13px;">{html.escape(error_msg)}</div>' if error_msg else ''
    return Response(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Theta Gang 2 — Sign In</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0B0F19;color:#F9FAFB;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}}
.card{{width:100%;max-width:360px;background:#111827;border:1px solid #1F2937;border-radius:14px;padding:28px;box-shadow:0 20px 50px rgba(0,0,0,0.5);}}
h1{{margin:0 0 6px;font-size:20px;font-weight:700;}}
p{{margin:0 0 20px;font-size:13px;color:#9CA3AF;}}
label{{display:block;font-size:12px;color:#D1D5DB;margin-bottom:6px;}}
input{{width:100%;box-sizing:border-box;padding:10px 12px;margin-bottom:14px;border-radius:8px;border:1px solid #374151;background:#0B0F19;color:#F9FAFB;font-size:14px;}}
button{{width:100%;padding:11px;border:none;border-radius:8px;background:#2563EB;color:#fff;font-weight:600;font-size:14px;cursor:pointer;}}
button:hover{{background:#1D4ED8;}}
</style></head><body><div class="card">
<h1>Theta Gang 2</h1><p>Sign in to access the Live Trading Console</p>{err_html}
<form method="POST" action="/login">
<input type="hidden" name="next" value="{html.escape(next_url, quote=True)}">
<label for="username">Username</label>
<input id="username" name="username" type="text" autocomplete="username" required autofocus>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Sign In</button>
</form></div></body></html>""", status=status_code, mimetype='text/html')

@app.route('/logout', methods=['GET', 'POST'])
def logout():
    session.clear()
    return redirect('/login')

def _csrf_origin_valid():
    if (request.headers.get('Sec-Fetch-Site') or '').lower() == 'cross-site':
        return False
    origin_or_ref = request.headers.get('Origin') or request.headers.get('Referer')
    if not origin_or_ref:
        return False
    actual_host = (urlparse(origin_or_ref).hostname or '').lower()
    allowed_hosts = {
        h.strip().split(':', 1)[0].lower()
        for h in (request.host or '', request.headers.get('X-Forwarded-Host') or '')
        if h and h.strip()
    }
    return bool(actual_host and actual_host in allowed_hosts)

def _internal_error(context, exc):
    print(f"ERROR [{context}]: {exc}")
    traceback.print_exc()
    return jsonify({'error': 'Internal server error processing request.'}), 500

def _parse_bool_arg(val, default=True):
    if val is None:
        return bool(default)
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ('1', 'true', 'yes', 'on'):
        return True
    if s in ('0', 'false', 'no', 'off', ''):
        return False
    return bool(default)


def _get_stopped_hydration(live_mgr, now_ist=None):
    from live_feed import load_strategy_config, get_today_trade_summary
    config = load_strategy_config()
    now_ist = now_ist or datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
    configured_mode = str(config.get('mode', live_mgr.mode) or live_mgr.mode)
    configured_capital = float(config.get('capital', live_mgr.capital) or live_mgr.capital)
    configured_lot_size = int(config.get('lot_size', live_mgr.lot_size) or live_mgr.lot_size)
    today = get_today_trade_summary(now_ist.strftime('%Y-%m-%d'))
    expiry_dt = live_mgr.get_nearest_nifty_expiry(now_ist)
    expiry_str = expiry_dt.strftime('%d-%b-%Y') if expiry_dt else None
    balance = round(configured_capital + today['net_realized_pnl'], 2)
    return {
        'config': config,
        'mode': configured_mode,
        'capital': configured_capital,
        'lot_size': configured_lot_size,
        'today': today,
        'expiry_str': expiry_str,
        'account': {
            'balance': balance,
            'realized_pnl': today['realized_pnl'],
            'charges': today['charges'],
            'net_realized_pnl': today['net_realized_pnl'],
            'unrealized_pnl': 0.0,
        },
    }

@app.before_request
def require_authentication():
    if request.endpoint in ('static', 'login', 'logout'):
        return
    # Bypass auth for Zerodha authentication redirect containing request_token
    if 'request_token' in request.args:
        return
    expected_user = os.environ.get('BASIC_AUTH_USER', 'admin')
    sess_user = session.get('authenticated_user')
    auth = request.authorization
    if auth and check_auth(auth.username, auth.password):
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and (request.headers.get('Sec-Fetch-Site') or '').lower() == 'cross-site':
            return jsonify({'error': 'Cross-site request blocked.'}), 403
        return
    if isinstance(sess_user, str) and hmac.compare_digest(sess_user.encode('utf-8'), expected_user.encode('utf-8')):
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and not _csrf_origin_valid():
            return jsonify({'error': 'CSRF origin validation failed.'}), 403
        return
    if request.method == 'GET' and not request.path.startswith('/api/') and request.accept_mimetypes.accept_html:
        return redirect(url_for('login', next=request.full_path.rstrip('?')))
    return authenticate()

# Create necessary static/css, static/js, and templates directories if they don't exist
os.makedirs(os.path.join(app.root_path, 'templates'), exist_ok=True)
os.makedirs(os.path.join(app.root_path, 'static', 'css'), exist_ok=True)
os.makedirs(os.path.join(app.root_path, 'static', 'js'), exist_ok=True)

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/paper')
def paper():
    return render_template('paper.html')

@app.route('/api/backtest', methods=['POST'])
def api_backtest():
    try:
        data = request.get_json() or {}
        
        # Parse inputs
        symbol = data.get('symbol', '^NSEI')
        period = data.get('period', '1mo')
        strategy_type = data.get('strategy_type', 'BOTH')
        
        strike_offset_pe = int(data.get('strike_offset_pe', 100))
        strike_offset_ce = int(data.get('strike_offset_ce', -100))
        
        entry_discount = float(data.get('entry_discount', 10)) / 100.0
        lot_1_target = float(data.get('lot_1_target', 40)) / 100.0
        max_reentries = int(data.get('max_reentries', 5))
        lot_size = int(data.get('lot_size', 65))
        
        iv = float(data.get('iv', 15)) / 100.0
        r = float(data.get('r', 7)) / 100.0
        capital = float(data.get('capital', 200000.0))
        
        # Download spot data
        df = download_nifty_spot_data(symbol, period)
        if df.empty:
            return jsonify({'error': 'No market data could be fetched or simulated.'}), 400
            
        from live_feed import load_strategy_config
        cfg = load_strategy_config()

        # Run backtest with Phase B live-parity guardrails by default (overridable by request)
        trades = run_backtest(
            df=df,
            strategy_type=strategy_type,
            strike_offset_pe=strike_offset_pe,
            strike_offset_ce=strike_offset_ce,
            entry_discount=entry_discount,
            lot_1_target_pct=lot_1_target,
            max_reentries=max_reentries,
            lot_size=lot_size,
            iv=iv,
            r=r,
            runaway_block_pct=float(data.get('runaway_block_pct', cfg.get('runaway_block_pct', 50.0))) / 100.0,
            runaway_unlock=bool(data.get('runaway_unlock_on_reversion', cfg.get('runaway_unlock_on_reversion', True))),
            max_consec_sl=int(data.get('max_consec_sl', 2 if cfg.get('enable_2sl_trend_freeze', True) else 0)),
            lock_leg_after_target_win=bool(data.get('lock_leg_after_target_win', cfg.get('lock_leg_after_target_win', True))),
            post_sl_cooldown_seconds=int(data.get('post_sl_cooldown_seconds', cfg.get('post_sl_cooldown_seconds', 20))),
            entry_cutoff_time=str(data.get('entry_cutoff_time', cfg.get('entry_cutoff_time', '14:15')) or ''),
            realistic_charges=bool(data.get('realistic_charges', cfg.get('realistic_paper_charges', True))),
            min_day_high=float(data.get('min_day_high', cfg.get('min_day_high', 90.0)) or 0.0),
        )
        
        # Calculate performance metrics
        metrics = generate_performance_metrics(trades, lot_size=lot_size, initial_capital=capital)
        
        # Include summary metadata for response
        metrics['symbol'] = symbol
        metrics['period'] = period
        metrics['strategy'] = strategy_type
        
        return jsonify(metrics)
        
    except Exception as e:
        return _internal_error('/api/backtest', e)

@app.route('/api/upload-csv', methods=['POST'])
def api_upload_csv():
    """
    Optional endpoint for uploading custom option/spot data.
    Runs a backtest on the uploaded file contents directly.
    """
    try:
        if 'file' not in request.files:
            return jsonify({'error': 'No file part in the request.'}), 400
            
        file = request.files['file']
        if file.filename == '':
            return jsonify({'error': 'No file selected.'}), 400
            
        # Read parameters from form
        strategy_type = request.form.get('strategy_type', 'BOTH')
        strike_offset_pe = int(request.form.get('strike_offset_pe', 100))
        strike_offset_ce = int(request.form.get('strike_offset_ce', -100))
        entry_discount = float(request.form.get('entry_discount', 10)) / 100.0
        lot_1_target = float(request.form.get('lot_1_target', 40)) / 100.0
        max_reentries = int(request.form.get('max_reentries', 5))
        lot_size = int(request.form.get('lot_size', 65))
        iv = float(request.form.get('iv', 15)) / 100.0
        r = float(request.form.get('r', 7)) / 100.0
        capital = float(request.form.get('capital', 200000.0))
        
        # Load CSV into pandas
        df = pd.read_csv(file)
        
        # Check required columns
        required_cols = {'Datetime', 'Open', 'High', 'Low', 'Close'}
        if not required_cols.issubset(df.columns):
            # Try parsing if columns have different capitalization
            df.columns = [c.capitalize() for c in df.columns]
            if not required_cols.issubset(df.columns):
                return jsonify({'error': f'CSV must contain columns: {required_cols}'}), 400
                
        df['Datetime'] = pd.to_datetime(df['Datetime'])
        # If naive, localize to Asia/Kolkata
        if df['Datetime'].dt.tz is None:
            df['Datetime'] = df['Datetime'].dt.localize('Asia/Kolkata')
        else:
            df['Datetime'] = df['Datetime'].dt.tz_convert('Asia/Kolkata')
            
        df = df.sort_values('Datetime').reset_index(drop=True)
        
        from live_feed import load_strategy_config
        cfg = load_strategy_config()

        # Run backtest with Phase B live-parity guardrails by default
        trades = run_backtest(
            df=df,
            strategy_type=strategy_type,
            strike_offset_pe=strike_offset_pe,
            strike_offset_ce=strike_offset_ce,
            entry_discount=entry_discount,
            lot_1_target_pct=lot_1_target,
            max_reentries=max_reentries,
            lot_size=lot_size,
            iv=iv,
            r=r,
            runaway_block_pct=float(request.form.get('runaway_block_pct', cfg.get('runaway_block_pct', 50.0))) / 100.0,
            runaway_unlock=_parse_bool_arg(request.form.get('runaway_unlock_on_reversion'), cfg.get('runaway_unlock_on_reversion', True)),
            max_consec_sl=int(request.form.get('max_consec_sl', 2 if cfg.get('enable_2sl_trend_freeze', True) else 0)),
            lock_leg_after_target_win=_parse_bool_arg(request.form.get('lock_leg_after_target_win'), cfg.get('lock_leg_after_target_win', True)),
            post_sl_cooldown_seconds=int(request.form.get('post_sl_cooldown_seconds', cfg.get('post_sl_cooldown_seconds', 20))),
            entry_cutoff_time=str(request.form.get('entry_cutoff_time', cfg.get('entry_cutoff_time', '14:15')) or ''),
            realistic_charges=_parse_bool_arg(request.form.get('realistic_charges'), cfg.get('realistic_paper_charges', True)),
            min_day_high=float(request.form.get('min_day_high', cfg.get('min_day_high', 90.0)) or 0.0),
        )
        
        metrics = generate_performance_metrics(trades, lot_size=lot_size, initial_capital=capital)
        metrics['symbol'] = 'Uploaded File'
        metrics['period'] = 'Custom'
        metrics['strategy'] = strategy_type
        
        return jsonify(metrics)
        
    except Exception as e:
        return _internal_error('/api/upload-csv', e)

@app.route('/api/playback/control', methods=['POST'])
def api_playback_control():
    try:
        data = request.get_json() or {}
        action = data.get('action')
        
        if action == 'start':
            from live_feed import load_strategy_config
            cfg = load_strategy_config()
            symbol = data.get('symbol', '^NSEI')
            date_str = data.get('date', '')
            speed = data.get('speed', 1.0)
            capital = data.get('capital', cfg.get('capital', 500000.0))
            strategy_type = data.get('strategy_type', cfg.get('strategy_type', 'BOTH'))
            strike_offset_pe = data.get('strike_offset_pe', cfg.get('strike_offset_pe', 100))
            strike_offset_ce = data.get('strike_offset_ce', cfg.get('strike_offset_ce', -100))
            entry_discount = data.get('entry_discount', cfg.get('entry_discount', 10.0))
            lot_1_target = data.get('lot_1_target', cfg.get('lot_1_target', 40.0))
            max_reentries = data.get('max_reentries', cfg.get('max_reentries', 5))
            lot_size = data.get('lot_size', cfg.get('lot_size', 65))
            iv = data.get('iv', cfg.get('iv', 15.0))
            r = data.get('r', cfg.get('r', 7.0))

            if not date_str:
                return jsonify({'error': 'Date is required for simulation.'}), 400

            playback_manager.start(
                symbol=symbol, date_str=date_str, speed=speed, capital=capital,
                strategy_type=strategy_type, strike_offset_pe=strike_offset_pe,
                strike_offset_ce=strike_offset_ce, entry_discount=entry_discount,
                lot_1_target=lot_1_target, max_reentries=max_reentries,
                lot_size=lot_size, iv=iv, r=r,
                enable_2sl_trend_freeze=_parse_bool_arg(data.get('enable_2sl_trend_freeze'), cfg.get('enable_2sl_trend_freeze', True)),
                lock_leg_after_target_win=_parse_bool_arg(data.get('lock_leg_after_target_win'), cfg.get('lock_leg_after_target_win', True)),
                runaway_block_pct=float(data.get('runaway_block_pct', cfg.get('runaway_block_pct', 50.0))),
                runaway_unlock_on_reversion=_parse_bool_arg(data.get('runaway_unlock_on_reversion'), cfg.get('runaway_unlock_on_reversion', True)),
                post_sl_cooldown_seconds=int(data.get('post_sl_cooldown_seconds', cfg.get('post_sl_cooldown_seconds', 20))),
                entry_cutoff_time=str(data.get('entry_cutoff_time', cfg.get('entry_cutoff_time', '14:15')) or ''),
                realistic_paper_charges=_parse_bool_arg(data.get('realistic_paper_charges', data.get('realistic_charges')), cfg.get('realistic_paper_charges', True)),
                min_day_high=float(data.get('min_day_high', cfg.get('min_day_high', 90.0)) or 0.0),
            )
        elif action == 'pause':
            playback_manager.pause()
        elif action == 'resume':
            playback_manager.resume()
        elif action == 'stop':
            playback_manager.stop()
        elif action == 'speed':
            speed = data.get('speed', 1.0)
            playback_manager.set_speed(speed)
        else:
            return jsonify({'error': f'Unknown action: {action}'}), 400
            
        return jsonify({'status': 'success', 'manager_status': playback_manager.status})
    except Exception as e:
        return _internal_error('/api/playback/control', e)

@app.route('/api/playback/stream')
def api_playback_stream():
    q = playback_manager.register_client()
    
    def event_stream():
        try:
            # Yield initial connection status
            yield f"data: {json.dumps({'event': 'status', 'status': playback_manager.status, 'log': 'Connected to Stream.'})}\n\n"
            
            while True:
                try:
                    # Wait up to 5 seconds for a tick update
                    data = q.get(timeout=5.0)
                    yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    # Send heartbeat ping to keep connection alive
                    yield "event: heartbeat\ndata: ping\n\n"
        except GeneratorExit:
            pass
        finally:
            playback_manager.unregister_client(q)
            
    resp = Response(event_stream(), mimetype="text/event-stream")
    resp.headers['X-Accel-Buffering'] = 'no'
    resp.headers['Cache-Control'] = 'no-cache, no-transform'
    return resp

@app.route('/live')
def live():
    return render_template('live.html')

@app.route('/api/live/control', methods=['POST'])
def api_live_control():
    try:
        from live_feed import autopilot_scheduler
        data = request.get_json() or {}
        action = data.get('action')
        
        if action == 'start':
            from live_feed import autopilot_scheduler as _ap, load_strategy_config
            cfg = load_strategy_config()
            _ap.manually_stopped_today = False
            mode = data.get('mode', cfg.get('mode', 'LIVE'))
            capital = data.get('capital', cfg.get('capital', 500000.0))
            strategy_type = data.get('strategy_type', cfg.get('strategy_type', 'BOTH'))
            strike_offset_pe = data.get('strike_offset_pe', cfg.get('strike_offset_pe', 100))
            strike_offset_ce = data.get('strike_offset_ce', cfg.get('strike_offset_ce', -100))
            entry_discount = data.get('entry_discount', cfg.get('entry_discount', 10.0))
            lot_1_target = data.get('lot_1_target', cfg.get('lot_1_target', 40.0))
            max_reentries = data.get('max_reentries', cfg.get('max_reentries', 5))
            lot_size = data.get('lot_size', cfg.get('lot_size', 65))
            iv = data.get('iv', cfg.get('iv', 15.0))
            r = data.get('r', cfg.get('r', 7.0))
            
            live_manager.start(
                mode=mode, capital=capital, strategy_type=strategy_type,
                strike_offset_pe=strike_offset_pe, strike_offset_ce=strike_offset_ce,
                entry_discount=entry_discount, lot_1_target=lot_1_target,
                max_reentries=max_reentries, lot_size=lot_size, iv=iv, r=r
            )
        elif action == 'stop':
            autopilot_scheduler.manually_stopped_today = True
            live_manager.stop()
        else:
            return jsonify({'error': f'Unknown action: {action}'}), 400
            
        return jsonify({'status': 'success', 'manager_status': live_manager.status})
    except Exception as e:
        return _internal_error('/api/live/control', e)

SECRET_MASK = "********"
SECRET_CONFIG_KEYS = ('kite_api_secret', 'kite_password', 'kite_totp_secret')

def _mask_config_secrets(cfg):
    masked = dict(cfg)
    for k in SECRET_CONFIG_KEYS:
        if masked.get(k):
            masked[k] = SECRET_MASK
    return masked

@app.route('/api/live/config', methods=['GET', 'POST'])
def api_live_config():
    try:
        from live_feed import load_strategy_config, save_strategy_config
        if request.method == 'GET':
            return jsonify(_mask_config_secrets(load_strategy_config()))
        else:
            data = request.get_json() or {}
            config = load_strategy_config()
            
            # Update values
            if 'auto_pilot' in data:
                config['auto_pilot'] = bool(data['auto_pilot'])
            if 'mode' in data:
                config['mode'] = str(data['mode'])
            if 'strategy_type' in data:
                config['strategy_type'] = str(data['strategy_type'])
                
            for int_key in ['strike_offset_pe', 'strike_offset_ce', 'max_reentries', 'lot_size', 'post_sl_cooldown_seconds']:
                if int_key in data:
                    config[int_key] = int(data[int_key])
            for float_key in ['capital', 'entry_discount', 'lot_1_target', 'iv', 'r', 'daily_loss_limit_pct', 'runaway_block_pct', 'min_day_high']:
                if float_key in data:
                    config[float_key] = float(data[float_key])
            for bool_key in ['enable_2sl_trend_freeze', 'lock_leg_after_target_win', 'realistic_paper_charges', 'resting_limit_entries', 'runaway_unlock_on_reversion']:
                if bool_key in data:
                    config[bool_key] = bool(data[bool_key])
            if 'entry_cutoff_time' in data:
                config['entry_cutoff_time'] = str(data['entry_cutoff_time'] or '').strip()
            if 'kite_api_key' in data:
                config['kite_api_key'] = str(data['kite_api_key'])
            if 'kite_user_id' in data:
                config['kite_user_id'] = str(data['kite_user_id'])
            for secret_key in SECRET_CONFIG_KEYS:
                if secret_key in data and str(data[secret_key]) != SECRET_MASK:
                    config[secret_key] = str(data[secret_key])
                
            save_strategy_config(config)
            
            # Hot-reload in-memory parameters of the active live session
            from live_feed import live_manager
            
            # Recalculate config values
            api_key = config.get('kite_api_key', '')
            api_secret = config.get('kite_api_secret', '')
            user_id = config.get('kite_user_id', '')
            password = config.get('kite_password', '')
            
            live_manager.kite_configured = bool(api_key and api_secret and user_id and password)
            
            # If credentials changed (non-masked), reset the active client so it re-authenticates on next tick
            cred_keys = ['kite_api_key', 'kite_api_secret', 'kite_user_id', 'kite_password', 'kite_totp_secret']
            if any(k in data and str(data[k]) != SECRET_MASK for k in cred_keys):
                live_manager.kite = None
                
            if live_manager.status == "RUNNING" or live_manager.status == "FEED_DISRUPTED":
                if 'iv' in data:
                    live_manager.iv = float(data['iv']) / 100.0
                if 'r' in data:
                    live_manager.r = float(data['r']) / 100.0
                if 'capital' in data:
                    live_manager.capital = float(data['capital'])
                if 'daily_loss_limit_pct' in data:
                    live_manager.daily_loss_limit_pct = float(data['daily_loss_limit_pct']) / 100.0
                if 'enable_2sl_trend_freeze' in data:
                    live_manager.enable_2sl_trend_freeze = bool(data['enable_2sl_trend_freeze'])
                if 'lock_leg_after_target_win' in data:
                    live_manager.lock_leg_after_target_win = bool(data['lock_leg_after_target_win'])
                if 'post_sl_cooldown_seconds' in data:
                    live_manager.post_sl_cooldown_seconds = int(data['post_sl_cooldown_seconds'])
                if 'realistic_paper_charges' in data:
                    live_manager.realistic_paper_charges = bool(data['realistic_paper_charges'])
                if 'resting_limit_entries' in data:
                    live_manager.resting_limit_entries = bool(data['resting_limit_entries'])
                if 'entry_cutoff_time' in data:
                    live_manager.entry_cutoff_time = config['entry_cutoff_time']
                if 'runaway_block_pct' in data:
                    live_manager.runaway_block_pct = float(data['runaway_block_pct']) / 100.0
                if 'runaway_unlock_on_reversion' in data:
                    live_manager.runaway_unlock_on_reversion = bool(data['runaway_unlock_on_reversion'])
                if 'min_day_high' in data:
                    live_manager.min_day_high = float(data['min_day_high'] or 0.0)
            
            return jsonify({'status': 'success', 'config': _mask_config_secrets(config)})
    except Exception as e:
        return _internal_error('/api/live/config', e)

@app.route('/api/live/kite-status', methods=['GET'])
def api_live_kite_status():
    try:
        from live_feed import live_manager
        if getattr(live_manager, 'kite', None) is not None:
            return jsonify({"status": "CONNECTED", "message": "Zerodha API Connected"})
        from kite_auth import STATUS_PATH
        if os.path.exists(STATUS_PATH):
            try:
                with open(STATUS_PATH, 'r') as f:
                    return jsonify(json.load(f))
            except Exception:
                pass
        return jsonify({"status": "IDLE", "message": ""})
    except Exception as e:
        return jsonify({"status": "IDLE", "message": str(e)})

@app.route('/api/live/totp', methods=['POST'])
def api_live_totp():
    try:
        data = request.get_json() or {}
        code = data.get('code')
        if not code or len(code) != 6 or not code.isdigit():
            return jsonify({'error': 'Invalid 6-digit TOTP code.'}), 400
            
        from kite_auth import TOTP_CODE_PATH, SCRATCH_DIR
        os.makedirs(SCRATCH_DIR, exist_ok=True)
        with open(TOTP_CODE_PATH, 'w') as f:
            f.write(code.strip())
        return jsonify({'status': 'success', 'message': 'TOTP code submitted successfully.'})
    except Exception as e:
        return _internal_error('/api/live/totp', e)

@app.route('/api/live/margin-info', methods=['GET'])
def api_live_margin_info():
    try:
        from live_feed import live_manager
        metrics = live_manager.get_margin_metrics()
        if live_manager.status == "STOPPED":
            hyd = _get_stopped_hydration(live_manager)
            span_per_lot = 135000.0 * (hyd['lot_size'] / 65.0)
            exp_per_lot = 35000.0 * (hyd['lot_size'] / 65.0)
            unhedged_max = (span_per_lot + exp_per_lot) * 4
            hedged_max = (span_per_lot * 2) + (exp_per_lot * 4)
            metrics['mode'] = hyd['mode']
            metrics['is_real_account'] = (hyd['mode'] == 'LIVE_REAL' and live_manager.kite is not None)
            metrics['total_account_balance'] = hyd['account']['balance']
            metrics['available_margin'] = hyd['account']['balance']
            metrics['max_strategy_required_margin'] = round(hedged_max, 2)
            metrics['hedging_benefit_amount'] = round(unhedged_max - hedged_max, 2)
        return jsonify(metrics)
    except Exception as e:
        return _internal_error('/api/live/margin-info', e)

@app.route('/api/live/trades', methods=['GET'])
def api_live_trades():
    try:
        from live_feed import load_live_trades
        trades = load_live_trades()
        date_filter = (request.args.get('date') or '').strip()
        if date_filter:
            trades = [t for t in trades if str(t.get('date', '')) == date_filter]
        offset_raw = request.args.get('offset')
        if offset_raw is not None and str(offset_raw).strip() != '':
            try:
                offset_n = int(offset_raw)
                if offset_n < 0:
                    raise ValueError('negative offset')
                trades = trades[offset_n:]
            except ValueError:
                return jsonify({'error': 'Invalid offset parameter.'}), 400
        limit_raw = request.args.get('limit')
        if limit_raw is not None and str(limit_raw).strip() != '':
            try:
                limit_n = int(limit_raw)
                if limit_n < 0:
                    raise ValueError('negative limit')
                trades = trades[-limit_n:] if limit_n > 0 else []
            except ValueError:
                return jsonify({'error': 'Invalid limit parameter.'}), 400
        return jsonify(trades)
    except Exception as e:
        return _internal_error('/api/live/trades', e)

@app.route('/api/live/inception-summary', methods=['GET'])
def api_live_inception_summary():
    try:
        from live_feed import get_inception_summary, live_manager
        unrealized = 0.0
        for opt_type in ['PE', 'CE']:
            unrealized += live_manager.strategy_state.get(opt_type, {}).get('unrealized', 0.0)
        return jsonify(get_inception_summary(unrealized_pnl=unrealized))
    except Exception as e:
        return _internal_error('/api/live/inception-summary', e)

@app.route('/api/live/panic-exit', methods=['POST'])
def api_live_panic_exit():
    try:
        from live_feed import live_manager
        live_manager.panic_square_off("User Emergency Panic Button")
        return jsonify({'status': 'success', 'message': 'Emergency Panic Square-Off executed successfully.'})
    except Exception as e:
        return _internal_error('/api/live/panic-exit', e)

@app.route('/api/live/market-status', methods=['GET'])
def api_live_market_status():
    from nse_holidays import get_market_day_status, is_market_hours_now
    now_ist = datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
    is_open, status_str = is_market_hours_now(now_ist)
    is_trading_day, day_reason = get_market_day_status(now_ist)
    return jsonify({
        'date': now_ist.strftime('%Y-%m-%d'),
        'time': now_ist.strftime('%H:%M:%S'),
        'is_open': is_open,
        'status': status_str,
        'is_trading_day': is_trading_day,
        'day_reason': day_reason
    })

@app.route('/api/live/health', methods=['GET'])
def api_live_health():
    try:
        from live_feed import live_manager
        health = live_manager.get_health_status()
        if live_manager.status == "STOPPED":
            hyd = _get_stopped_hydration(live_manager)
            health['mode'] = hyd['mode']
            if getattr(live_manager, 'feed_source', 'MOCK') == 'MOCK' and hyd['mode'] != 'MOCK':
                health['feed_source'] = hyd['mode']
            health['realized_charges'] = hyd['today']['charges']
            health['realized_net_pnl'] = hyd['today']['net_realized_pnl']
            if not health.get('nearest_expiry') and hyd['expiry_str']:
                health['nearest_expiry'] = hyd['expiry_str']
        return jsonify(health)
    except Exception as e:
        return jsonify({'status': 'ERROR', 'error': 'Internal server error checking health.'}), 500

@app.route('/api/live/stream')
def api_live_stream():
    q = live_manager.register_client()
    
    def event_stream():
        try:
            # Yield initial status packet with historical logs and Auto-Pilot settings
            from live_feed import autopilot_scheduler
            from nse_holidays import get_market_day_status, is_market_hours_now
            now_ist = datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
            hyd = _get_stopped_hydration(live_manager, now_ist=now_ist)
            config = hyd['config']
            is_open, market_status_str = is_market_hours_now(now_ist)
            is_trading_day, day_reason = get_market_day_status(now_ist)

            if live_manager.status == "STOPPED":
                initial_mode = hyd['mode']
                initial_feed_source = hyd['mode']
                initial_account = hyd['account']
            else:
                initial_mode = live_manager.mode
                initial_feed_source = getattr(live_manager, 'feed_source', 'MOCK')
                unrealized = round(
                    sum(float(live_manager.strategy_state.get(leg, {}).get('unrealized', 0.0) or 0.0) for leg in ('PE', 'CE')),
                    2,
                )
                charges = round(float(getattr(live_manager, 'realized_charges', 0.0) or 0.0), 2)
                net_realized = round(float(live_manager.realized_pnl or 0.0) - charges, 2)
                initial_account = {
                    'balance': round(float(live_manager.capital or 0.0) + net_realized + unrealized, 2),
                    'realized_pnl': round(float(live_manager.realized_pnl or 0.0), 2),
                    'charges': charges,
                    'net_realized_pnl': net_realized,
                    'unrealized_pnl': unrealized,
                }
            
            initial_packet = {
                'event': 'status',
                'status': live_manager.status,
                'mode': initial_mode,
                'feed_source': initial_feed_source,
                'expiry': hyd['expiry_str'],
                'account': initial_account,
                'market_status': market_status_str,
                'market_reason': day_reason,
                'is_trading_day': is_trading_day,
                'log': 'Connected to Live Stream.',
                'logs': live_manager.logs,
                'auto_pilot': config.get("auto_pilot", False),
                'manually_stopped_today': autopilot_scheduler.manually_stopped_today
            }
            yield f"data: {json.dumps(initial_packet)}\n\n"
            
            while True:
                try:
                    data = q.get(timeout=5.0)
                    yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    yield "event: heartbeat\ndata: ping\n\n"
        except GeneratorExit:
            pass
        finally:
            live_manager.unregister_client(q)

    resp = Response(event_stream(), mimetype="text/event-stream")
    resp.headers['X-Accel-Buffering'] = 'no'
    resp.headers['Cache-Control'] = 'no-cache, no-transform'
    return resp
            
@app.after_request
def add_header(response):
    if 'Cache-Control' not in response.headers:
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

# Start scheduler thread if Flask is running as the main application
from live_feed import autopilot_scheduler

if __name__ == '__main__':
    acquire_lock()
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true' or not app.debug:
        autopilot_scheduler.start()
    host = os.environ.get('HOST', '127.0.0.1')
    port = int(os.environ.get('PORT', 8080))
    def _serve_wsgi(h, p):
        try:
            from waitress import serve
            print(f"Starting production Waitress WSGI server on http://{h}:{p}")
            serve(app, host=h, port=p, threads=32, channel_timeout=3600)
        except ImportError:
            app.run(host=h, port=p, debug=False)
    try:
        _serve_wsgi(host, port)
    except Exception as e:
        print(f"Failed to start on {host}:{port} ({e}). Falling back to port 5001...")
        _serve_wsgi(host, 5001)
