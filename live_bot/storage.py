import datetime
import glob
import io
import json
import os
import threading
import zipfile

CREDENTIAL_ENV_MAPPING = {
    'kite_api_key': 'KITE_API_KEY',
    'kite_api_secret': 'KITE_API_SECRET',
    'kite_user_id': 'KITE_USER_ID',
    'kite_password': 'KITE_PASSWORD',
    'kite_totp_secret': 'KITE_TOTP_SECRET',
}
SECRET_CONFIG_FIELDS = ('kite_api_secret', 'kite_password', 'kite_totp_secret')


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


def sanitize_for_json(obj):
    if isinstance(obj, dict):
        return {k: sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_json(v) for v in obj]
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, float) and (obj == float('inf') or obj == float('-inf')):
        return 999999.0
    return obj


def read_json_safe(path, default):
    if not path or not os.path.exists(path):
        return default() if callable(default) else default
    try:
        with open(path, 'r') as f:
            content = f.read().strip()
            if not content:
                return default() if callable(default) else default
            return json.loads(content)
    except Exception as e:
        print(f"Error loading {os.path.basename(path)}: {e}")
        return default() if callable(default) else default


def write_json_atomic(path, data, sanitize=False):
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        temp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        payload = sanitize_for_json(data) if sanitize else data
        with open(temp_path, 'w') as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
        return True
    except Exception as e:
        print(f"Error saving {os.path.basename(path)}: {e}")
        return False


def load_env_file_vars(env_path):
    if not env_path or not os.path.exists(env_path):
        return
    try:
        with open(env_path, 'r') as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith('#') and '=' in stripped:
                    k, v = stripped.split('=', 1)
                    k, v = k.strip(), v.strip()
                    if k and k not in os.environ:
                        os.environ[k] = v
    except Exception as e:
        print(f"Error loading .env file: {e}")


def update_env_file_vars(env_path, env_updates):
    if not env_path or not env_updates:
        return
    try:
        lines = []
        if os.path.exists(env_path):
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
        parent = os.path.dirname(env_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(env_path, 'w') as f:
            f.writelines(new_lines)
        try:
            os.chmod(env_path, 0o600)
        except Exception:
            pass
    except Exception as e:
        print(f"Error updating .env file: {e}")


def create_ledger_backup_zip(backup_dir, date_str, file_paths, sanitized_config=None, retain_count=30):
    """Create a zip backup of runtime ledgers in backup_dir and rotate old archives."""
    try:
        os.makedirs(backup_dir, exist_ok=True)
        zip_path = os.path.join(backup_dir, f"theta_gang_2_backup_{date_str}.zip")
        with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for p in file_paths:
                if p and os.path.exists(p):
                    zf.write(p, arcname=os.path.basename(p))
            if isinstance(sanitized_config, dict):
                clean_cfg = {k: v for k, v in sanitized_config.items() if k not in CREDENTIAL_ENV_MAPPING}
                zf.writestr("config_sanitized.json", json.dumps(clean_cfg, indent=2))

        archives = sorted(glob.glob(os.path.join(backup_dir, "theta_gang_2_backup_*.zip")))
        if len(archives) > retain_count:
            for old in archives[:-retain_count]:
                try:
                    os.remove(old)
                except Exception:
                    pass
        return zip_path
    except Exception as e:
        print(f"Error creating ledger backup zip: {e}")
        return None


def send_telegram_document_async(zip_path, caption="", token=None, chat_id=None):
    """Dispatch a backup document asynchronously via Telegram Bot API."""
    tok = token or os.environ.get('TELEGRAM_BOT_TOKEN')
    cid = chat_id or os.environ.get('TELEGRAM_CHAT_ID')
    if not tok or not cid or not zip_path or not os.path.exists(zip_path):
        return False

    def _dispatch():
        try:
            import requests
            url = f"https://api.telegram.org/bot{tok}/sendDocument"
            with open(zip_path, 'rb') as fp:
                requests.post(url, data={"chat_id": cid, "caption": caption[:1000]}, files={"document": (os.path.basename(zip_path), fp)}, timeout=15)
        except Exception as e:
            print(f"Error sending Telegram backup document: {e}")

    t = threading.Thread(target=_dispatch, daemon=True)
    t.start()
    return True
