"""
MARKET HOLIDAYS - days when banks are closed and forex / gold / indices trade thinly with wide spreads and spiky prices.
No signals are sent on the affected pairs during the affected hours, and a wick alone does not count as a stop/target hit (see check_trade_outcome in app.py).
Crypto trades every day and is never blocked.

Tiers
  GLOBAL  Christmas Day, New Year's Day, Good Friday: forex, metals and indices blocked for the whole UTC day.
  THIN    Christmas Eve and New Year's Eve: blocked from 16:00 UTC (liquidity dries up in the afternoon).
  Regional bank holidays (US, UK, Eurozone/TARGET, Japan, Canada, Australia, New Zealand, Switzerland): only the pairs that use that currency
          (gold and US indices count as USD), for the whole UTC day (REGION_HOURS can narrow this to that region's trading hours).
Data covers 2026-2028 (generated from official national holiday calendars). Add or remove a day without touching the table with the
environment variables EXTRA_MARKET_HOLIDAYS="MM-DD,MM-DD" (whole-day block for every non-crypto pair) and SKIP_MARKET_HOLIDAYS="YYYY-MM-DD,...".
"""
import os
from datetime import datetime, timedelta

REGION_HOURS = {r: (0, 24) for r in ("US", "CA", "UK", "EU", "CH", "JP", "AU", "NZ")}   # whole UTC day. To block only that region's trading hours instead, use e.g. "US": (13, 22), "UK": (7, 16), "JP": (0, 7)
REGION_NAME = {"US": "United States", "UK": "United Kingdom", "EU": "Eurozone", "JP": "Japan", "CA": "Canada", "AU": "Australia", "NZ": "New Zealand", "CH": "Switzerland"}
CCY_REGION = {"USD": "US", "EUR": "EU", "GBP": "UK", "JPY": "JP", "CAD": "CA", "AUD": "AU", "NZD": "NZ", "CHF": "CH", "XAU": "US", "XAG": "US"}
INDEX_REGION = {"NAS100": "US", "SPX500": "US", "US30": "US", "USOIL": "US", "UKOIL": "UK", "GER40": "EU", "DE40": "EU", "DAX": "EU", "UK100": "UK", "FTSE": "UK", "JP225": "JP", "NIKKEI": "JP", "AUS200": "AU"}
CRYPTO_PREFIX = ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOG", "DOT", "AVA", "LIN", "MAT", "LTC")
THIN_FROM_HOUR = 16

HOLIDAYS = {
    '2026-01-01': {'US': "New Year's Day", 'UK': "New Year's Day", 'EU': "New Year's Day", 'JP': "New Year's Day", 'CA': "New Year's Day", 'AU': "New Year's Day", 'NZ': "New Year's Day", 'CH': "New Year's Day", 'GLOBAL': "New Year's Day"},
    '2026-01-02': {'NZ': "Day after New Year's Day", 'JP': 'Japan year-end bank closure'},
    '2026-01-12': {'JP': 'Coming of Age Day'},
    '2026-01-19': {'US': 'Martin Luther King Jr. Day'},
    '2026-01-26': {'AU': 'Australia Day'},
    '2026-02-06': {'NZ': 'Waitangi Day'},
    '2026-02-11': {'JP': 'Foundation Day'},
    '2026-02-16': {'US': "Washington's Birthday"},
    '2026-02-23': {'JP': "Emperor's Birthday"},
    '2026-03-20': {'JP': 'Vernal Equinox Day'},
    '2026-04-03': {'UK': 'Good Friday', 'EU': 'Good Friday', 'CA': 'Good Friday', 'AU': 'Good Friday', 'NZ': 'Good Friday', 'GLOBAL': 'Good Friday'},
    '2026-04-06': {'EU': 'Easter Monday', 'AU': 'Easter Monday', 'NZ': 'Easter Monday'},
    '2026-04-27': {'NZ': 'Anzac Day (observed)'},
    '2026-04-29': {'JP': 'Showa Day'},
    '2026-05-01': {'EU': 'Labour Day'},
    '2026-05-04': {'UK': 'May Day', 'JP': 'Greenery Day'},
    '2026-05-05': {'JP': "Children's Day"},
    '2026-05-06': {'JP': 'Substitute Holiday'},
    '2026-05-14': {'CH': 'Ascension Day'},
    '2026-05-25': {'US': 'Memorial Day', 'UK': 'Spring Bank Holiday'},
    '2026-06-01': {'NZ': "King's Birthday"},
    '2026-06-19': {'US': 'Juneteenth National Independence Day'},
    '2026-07-01': {'CA': 'Canada Day'},
    '2026-07-03': {'US': 'Independence Day (observed)'},
    '2026-07-10': {'NZ': 'Matariki'},
    '2026-07-20': {'JP': 'Marine Day'},
    '2026-08-11': {'JP': 'Mountain Day'},
    '2026-09-07': {'US': 'Labor Day', 'CA': 'Labour Day'},
    '2026-09-21': {'JP': 'Respect for the Aged Day'},
    '2026-09-22': {'JP': 'National Holiday'},
    '2026-09-23': {'JP': 'Autumnal Equinox Day'},
    '2026-10-12': {'US': 'Columbus Day', 'JP': 'Sports Day'},
    '2026-10-26': {'NZ': 'Labour Day'},
    '2026-11-03': {'JP': 'Culture Day'},
    '2026-11-11': {'US': 'Veterans Day'},
    '2026-11-23': {'JP': 'Labor Thanksgiving Day'},
    '2026-11-26': {'US': 'Thanksgiving Day'},
    '2026-12-24': {'THIN': 'Christmas Eve'},
    '2026-12-25': {'US': 'Christmas Day', 'UK': 'Christmas Day', 'EU': 'Christmas Day', 'CA': 'Christmas Day', 'AU': 'Christmas Day', 'NZ': 'Christmas Day', 'CH': 'Christmas Day', 'GLOBAL': 'Christmas Day'},
    '2026-12-28': {'UK': 'Boxing Day (observed)', 'NZ': 'Boxing Day (observed)'},
    '2026-12-29': {'JP': 'Japan year-end bank closure'},
    '2026-12-30': {'JP': 'Japan year-end bank closure'},
    '2026-12-31': {'THIN': "New Year's Eve"},
    '2027-01-01': {'US': "New Year's Day", 'UK': "New Year's Day", 'EU': "New Year's Day", 'JP': "New Year's Day", 'CA': "New Year's Day", 'AU': "New Year's Day", 'NZ': "New Year's Day", 'CH': "New Year's Day", 'GLOBAL': "New Year's Day"},
    '2027-01-04': {'NZ': "Day after New Year's Day (observed)"},
    '2027-01-11': {'JP': 'Coming of Age Day'},
    '2027-01-18': {'US': 'Martin Luther King Jr. Day'},
    '2027-01-26': {'AU': 'Australia Day'},
    '2027-02-08': {'NZ': 'Waitangi Day (observed)'},
    '2027-02-11': {'JP': 'Foundation Day'},
    '2027-02-15': {'US': "Washington's Birthday"},
    '2027-02-23': {'JP': "Emperor's Birthday"},
    '2027-03-22': {'JP': 'Substitute Holiday'},
    '2027-03-26': {'UK': 'Good Friday', 'EU': 'Good Friday', 'CA': 'Good Friday', 'AU': 'Good Friday', 'NZ': 'Good Friday', 'GLOBAL': 'Good Friday'},
    '2027-03-29': {'EU': 'Easter Monday', 'AU': 'Easter Monday', 'NZ': 'Easter Monday'},
    '2027-04-26': {'NZ': 'Anzac Day (observed)'},
    '2027-04-29': {'JP': 'Showa Day'},
    '2027-05-03': {'UK': 'May Day', 'JP': 'Constitution Day'},
    '2027-05-04': {'JP': 'Greenery Day'},
    '2027-05-05': {'JP': "Children's Day"},
    '2027-05-06': {'CH': 'Ascension Day'},
    '2027-05-31': {'US': 'Memorial Day', 'UK': 'Spring Bank Holiday'},
    '2027-06-07': {'NZ': "King's Birthday"},
    '2027-06-18': {'US': 'Juneteenth National Independence Day (observed)'},
    '2027-06-25': {'NZ': 'Matariki'},
    '2027-07-01': {'CA': 'Canada Day'},
    '2027-07-05': {'US': 'Independence Day (observed)'},
    '2027-07-19': {'JP': 'Marine Day'},
    '2027-08-11': {'JP': 'Mountain Day'},
    '2027-09-06': {'US': 'Labor Day', 'CA': 'Labour Day'},
    '2027-09-20': {'JP': 'Respect for the Aged Day'},
    '2027-09-23': {'JP': 'Autumnal Equinox Day'},
    '2027-10-11': {'US': 'Columbus Day', 'JP': 'Sports Day'},
    '2027-10-25': {'NZ': 'Labour Day'},
    '2027-11-03': {'JP': 'Culture Day'},
    '2027-11-11': {'US': 'Veterans Day'},
    '2027-11-23': {'JP': 'Labor Thanksgiving Day'},
    '2027-11-25': {'US': 'Thanksgiving Day'},
    '2027-12-24': {'US': 'Christmas Day (observed)', 'THIN': 'Christmas Eve'},
    '2027-12-27': {'UK': 'Christmas Day (observed)', 'CA': 'Christmas Day (observed)', 'NZ': 'Christmas Day (observed)'},
    '2027-12-28': {'UK': 'Boxing Day (observed)', 'NZ': 'Boxing Day (observed)'},
    '2027-12-29': {'JP': 'Japan year-end bank closure'},
    '2027-12-30': {'JP': 'Japan year-end bank closure'},
    '2027-12-31': {'US': "New Year's Day (observed)", 'THIN': "New Year's Eve"},
    '2028-01-03': {'UK': "New Year's Day (observed)", 'CA': "New Year's Day (observed)", 'NZ': "New Year's Day (observed)", 'JP': 'Japan year-end bank closure'},
    '2028-01-04': {'NZ': "Day after New Year's Day (observed)"},
    '2028-01-10': {'JP': 'Coming of Age Day'},
    '2028-01-17': {'US': 'Martin Luther King Jr. Day'},
    '2028-01-26': {'AU': 'Australia Day'},
    '2028-02-07': {'NZ': 'Waitangi Day (observed)'},
    '2028-02-11': {'JP': 'Foundation Day'},
    '2028-02-21': {'US': "Washington's Birthday"},
    '2028-02-23': {'JP': "Emperor's Birthday"},
    '2028-03-20': {'JP': 'Vernal Equinox Day'},
    '2028-04-14': {'UK': 'Good Friday', 'EU': 'Good Friday', 'CA': 'Good Friday', 'AU': 'Good Friday', 'NZ': 'Good Friday', 'GLOBAL': 'Good Friday'},
    '2028-04-17': {'EU': 'Easter Monday', 'AU': 'Easter Monday', 'NZ': 'Easter Monday'},
    '2028-04-25': {'AU': 'ANZAC Day', 'NZ': 'Anzac Day'},
    '2028-05-01': {'UK': 'May Day', 'EU': 'Labour Day'},
    '2028-05-03': {'JP': 'Constitution Day'},
    '2028-05-04': {'JP': 'Greenery Day'},
    '2028-05-05': {'JP': "Children's Day"},
    '2028-05-25': {'CH': 'Ascension Day'},
    '2028-05-29': {'US': 'Memorial Day', 'UK': 'Spring Bank Holiday'},
    '2028-06-05': {'NZ': "King's Birthday"},
    '2028-06-19': {'US': 'Juneteenth National Independence Day'},
    '2028-07-04': {'US': 'Independence Day'},
    '2028-07-14': {'NZ': 'Matariki'},
    '2028-07-17': {'JP': 'Marine Day'},
    '2028-08-01': {'CH': 'National Day'},
    '2028-08-11': {'JP': 'Mountain Day'},
    '2028-09-04': {'US': 'Labor Day', 'CA': 'Labour Day'},
    '2028-09-18': {'JP': 'Respect for the Aged Day'},
    '2028-09-22': {'JP': 'Autumnal Equinox Day'},
    '2028-10-09': {'US': 'Columbus Day', 'JP': 'Sports Day'},
    '2028-10-23': {'NZ': 'Labour Day'},
    '2028-11-03': {'JP': 'Culture Day'},
    '2028-11-10': {'US': 'Veterans Day (observed)'},
    '2028-11-23': {'US': 'Thanksgiving Day', 'JP': 'Labor Thanksgiving Day'},
    '2028-12-25': {'US': 'Christmas Day', 'UK': 'Christmas Day', 'EU': 'Christmas Day', 'CA': 'Christmas Day', 'AU': 'Christmas Day', 'NZ': 'Christmas Day', 'CH': 'Christmas Day', 'GLOBAL': 'Christmas Day'},
    '2028-12-26': {'UK': 'Boxing Day', 'EU': 'Christmas Holiday', 'AU': 'Boxing Day', 'NZ': 'Boxing Day'},
    '2028-12-29': {'JP': 'Japan year-end bank closure'},
}


def _skip(): return {x.strip() for x in os.environ.get("SKIP_MARKET_HOLIDAYS", "").split(",") if x.strip()}
def _extra(): return {x.strip() for x in os.environ.get("EXTRA_MARKET_HOLIDAYS", "").split(",") if x.strip()}


def is_crypto(symbol): return str(symbol).upper().startswith(CRYPTO_PREFIX)


def regions_for(symbol):
    s = str(symbol).upper()
    if s in INDEX_REGION: return {INDEX_REGION[s]}
    out = set()
    for ccy in (s[:3], s[3:6]):
        if ccy in CCY_REGION: out.add(CCY_REGION[ccy])
    return out


def blocked(symbol, when_utc):
    """(True, reason) if this symbol should not be traded / its stops should not be trusted at this UTC time, else (False, '')."""
    if is_crypto(symbol): return False, ""
    day = when_utc.strftime("%Y-%m-%d")
    if day in _skip(): return False, ""
    if when_utc.strftime("%m-%d") in _extra(): return True, "Closed - public holiday (banks closed, market barely trading)"
    h = HOLIDAYS.get(day)
    if not h: return False, ""
    if "GLOBAL" in h: return True, f"Closed - {h['GLOBAL']} (banks closed worldwide, market barely trading)"
    if "THIN" in h and when_utc.hour >= THIN_FROM_HOUR: return True, f"Closed - {h['THIN']} (very thin market)"
    for r in regions_for(symbol):
        if r in h:
            a, b = REGION_HOURS[r]
            if a <= when_utc.hour < b: return True, f"Closed - {h[r]} in {REGION_NAME[r]} (banks closed, thin market)"
    return False, ""


def upcoming(from_utc=None, days=120):
    """Rows for the public list: date, what is closed, and when (UTC)."""
    start = (from_utc or datetime.utcnow()).replace(hour=0, minute=0, second=0, microsecond=0); rows = []
    for i in range(days):
        d = start + timedelta(days=i); h = HOLIDAYS.get(d.strftime("%Y-%m-%d"))
        if not h: continue
        if "GLOBAL" in h: rows.append((d, h["GLOBAL"], "All forex, gold and indices", "Whole day")); continue
        if "THIN" in h: rows.append((d, h["THIN"], "All forex, gold and indices", f"From {THIN_FROM_HOUR}:00 UTC"))
        for r in ("US", "UK", "EU", "JP", "CA", "AU", "NZ", "CH"):
            if r in h:
                a, b = REGION_HOURS[r]; what = {"US": "USD pairs, gold and US indices", "CA": "CAD pairs", "UK": "GBP pairs", "EU": "EUR pairs", "CH": "CHF pairs", "JP": "JPY pairs", "AU": "AUD pairs", "NZ": "NZD pairs"}[r]
                rows.append((d, f"{h[r]} ({REGION_NAME[r]})", what, "Whole day" if (a, b) == (0, 24) else f"{a:02d}:00-{b:02d}:00 UTC"))
    return rows
