"""
NSE Trading Holidays Calendar & Helpers
Contains official trading holidays declared by the National Stock Exchange of India (NSE).
Supports equities, equity derivatives (F&O), and currency derivatives.
"""
import datetime
import json
import os
import pytz

CUSTOM_HOLIDAYS_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "nse_holidays_custom.json")
VERIFIED_NSE_YEARS = frozenset({2025, 2026})
PROVISIONAL_NSE_YEARS = frozenset({2027})

NSE_HOLIDAYS_2025 = frozenset({
    "2025-01-01", "2025-01-26", "2025-02-26", "2025-03-14",
    "2025-03-31", "2025-04-03", "2025-04-14", "2025-04-18",
    "2025-05-01", "2025-06-07", "2025-07-17", "2025-08-15",
    "2025-08-27", "2025-10-02", "2025-10-21", "2025-10-22",
    "2025-11-05", "2025-12-25",
})

HOLIDAY_NAMES_2025 = {
    "2025-01-01": "New Year",
    "2025-01-26": "Republic Day",
    "2025-02-26": "Maha Shivaratri",
    "2025-03-14": "Holi",
    "2025-03-31": "Id-ul-Fitr",
    "2025-04-03": "Ram Navami",
    "2025-04-14": "Dr. Ambedkar Jayanti",
    "2025-04-18": "Good Friday",
    "2025-05-01": "Maharashtra Day",
    "2025-06-07": "Bakri Id",
    "2025-07-17": "Muharram",
    "2025-08-15": "Independence Day",
    "2025-08-27": "Ganesh Chaturthi",
    "2025-10-02": "Mahatma Gandhi Jayanti",
    "2025-10-21": "Dussehra",
    "2025-10-22": "Diwali Laxmi Pujan",
    "2025-11-05": "Prakash Gurpurab",
    "2025-12-25": "Christmas",
}

NSE_HOLIDAYS_2026 = frozenset({
    "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31",
    "2026-04-03", "2026-04-14", "2026-05-01", "2026-05-28",
    "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20",
    "2026-11-09", "2026-11-10", "2026-11-24", "2026-12-25",
})

HOLIDAY_NAMES_2026 = {
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Ram Navami",
    "2026-03-31": "Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-09": "Diwali (Muhurat Trading)",
    "2026-11-10": "Diwali Balipratipada",
    "2026-11-24": "Guru Nanak Jayanti",
    "2026-12-25": "Christmas",
}

# Provisional 2027 NSE Equity & F&O weekday holidays (pending official circular; override via nse_holidays_custom.json)
NSE_HOLIDAYS_2027 = frozenset({
    "2027-01-26",  # Republic Day (Fixed National Holiday)
    "2027-03-10",  # Id-ul-Fitr (Provisional)
    "2027-03-22",  # Holi (Provisional)
    "2027-03-26",  # Good Friday (Provisional)
    "2027-04-14",  # Dr. Baba Saheb Ambedkar Jayanti (Provisional)
    "2027-04-15",  # Ram Navami (Provisional)
    "2027-04-19",  # Mahavir Jayanti (Provisional)
    "2027-05-17",  # Bakri Id (Provisional)
    "2027-06-15",  # Muharram (Provisional)
    "2027-10-29",  # Diwali Laxmi Pujan (Provisional)
})

HOLIDAY_NAMES_2027 = {
    "2027-01-26": "Republic Day",
    "2027-03-10": "Id-ul-Fitr (Provisional)",
    "2027-03-22": "Holi (Provisional)",
    "2027-03-26": "Good Friday (Provisional)",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti (Provisional)",
    "2027-04-15": "Ram Navami (Provisional)",
    "2027-04-19": "Mahavir Jayanti (Provisional)",
    "2027-05-17": "Bakri Id (Provisional)",
    "2027-06-15": "Muharram (Provisional)",
    "2027-10-29": "Diwali Laxmi Pujan (Provisional)",
}

# Combined holidays
NSE_HOLIDAYS = NSE_HOLIDAYS_2025 | NSE_HOLIDAYS_2026 | NSE_HOLIDAYS_2027
HOLIDAY_NAMES = {**HOLIDAY_NAMES_2025, **HOLIDAY_NAMES_2026, **HOLIDAY_NAMES_2027}


def _load_effective_holidays():
    holidays = set(NSE_HOLIDAYS)
    names = dict(HOLIDAY_NAMES)
    verified_years = set(VERIFIED_NSE_YEARS)
    if CUSTOM_HOLIDAYS_PATH and os.path.exists(CUSTOM_HOLIDAYS_PATH):
        try:
            with open(CUSTOM_HOLIDAYS_PATH, 'r') as f:
                custom = json.load(f) or {}
            if isinstance(custom.get("holidays"), dict):
                for d_str, h_name in custom["holidays"].items():
                    holidays.add(str(d_str))
                    names[str(d_str)] = str(h_name)
            elif isinstance(custom.get("holidays"), list):
                for d_str in custom["holidays"]:
                    holidays.add(str(d_str))
                    names.setdefault(str(d_str), "Holiday")
            for yr in (custom.get("verified_years") or []):
                verified_years.add(int(yr))
        except Exception:
            pass
    return holidays, names, verified_years


def get_holiday_calendar_status(ref_dt=None, lookahead_days=21):
    """Verify whether current and upcoming (lookahead_days) years have verified holiday tables."""
    _, dt_obj = _normalize_date_str(ref_dt)
    if dt_obj is None:
        dt_obj = datetime.datetime.now(pytz.timezone('Asia/Kolkata')).date()
    _, _, verified_years = _load_effective_holidays()
    check_years = sorted({dt_obj.year, (dt_obj + datetime.timedelta(days=lookahead_days)).year})
    warnings = []
    for yr in check_years:
        if yr not in verified_years:
            if yr in PROVISIONAL_NSE_YEARS:
                warnings.append(f"NSE holiday calendar for {yr} is currently PROVISIONAL; verify circular & update nse_holidays_custom.json.")
            else:
                warnings.append(f"NSE holiday calendar for {yr} is MISSING; update nse_holidays.py or nse_holidays_custom.json.")
    return {
        "target_years": check_years,
        "verified": (len(warnings) == 0),
        "warnings": warnings,
    }


def _normalize_date_str(dt=None):
    if dt is None:
        dt = datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
    if hasattr(dt, 'date'):
        dt = dt.date()
    if isinstance(dt, datetime.date):
        return dt.strftime('%Y-%m-%d'), dt
    elif isinstance(dt, str):
        try:
            parsed = datetime.datetime.strptime(dt, '%Y-%m-%d').date()
            return dt, parsed
        except Exception:
            return dt, None
    return str(dt), None


def is_trading_holiday(dt=None):
    """Returns True if the specified date (or current IST date) is an NSE trading holiday."""
    d_str, _ = _normalize_date_str(dt)
    holidays, _, _ = _load_effective_holidays()
    return d_str in holidays


def get_holiday_name(dt=None):
    """Returns the holiday name if dt is an NSE holiday, else None."""
    d_str, _ = _normalize_date_str(dt)
    _, names, _ = _load_effective_holidays()
    return names.get(d_str, None)


def get_market_day_status(dt=None):
    """
    Evaluates whether the specified day (or current IST day) is an active trading day.
    Returns: (is_trading_day: bool, reason: str)
    e.g. (False, 'Weekend (Saturday)'), (False, 'Holiday: Ganesh Chaturthi'), (True, 'Trading Day')
    """
    d_str, date_obj = _normalize_date_str(dt)
    if date_obj is None:
        return True, 'Trading Day'
        
    weekday = date_obj.weekday()
    if weekday == 5:
        return False, 'Weekend (Saturday)'
    elif weekday == 6:
        return False, 'Weekend (Sunday)'
        
    holidays, names, _ = _load_effective_holidays()
    if d_str in holidays:
        h_name = names.get(d_str, 'Holiday')
        return False, f'Holiday: {h_name}'
        
    return True, 'Trading Day'


def is_market_hours_now(dt=None):
    """
    Checks if current IST time is within NSE market trading hours (09:08 to 15:30 IST)
    on an active trading day.
    Returns: (is_open: bool, status_str: str)
    """
    if dt is None:
        dt = datetime.datetime.now(pytz.timezone('Asia/Kolkata'))
    is_trading_day, reason = get_market_day_status(dt)
    if not is_trading_day:
        return False, f'CLOSED ({reason})'
        
    t_time = dt.time()
    if t_time < datetime.time(9, 8):
        return False, 'PRE_OPEN'
    elif t_time > datetime.time(15, 30):
        return False, 'CLOSED (After Hours)'
        
    return True, 'OPEN'
