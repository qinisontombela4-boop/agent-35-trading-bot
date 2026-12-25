import os, time, requests
from datetime import datetime, timedelta, timezone
import re, threading
import news_calendar

def get_keys():
    keys=[]
    for k in ["TWELVE_DATA_API_KEY"] + [f"TWELVE_DATA_API_KEY_{i}" for i in range(2, 13)]:   # up to 12 keys: _2 ... _12
        v=os.getenv(k)
        if v: keys.append(v)
    return keys

KEYS=get_keys()
KEY_INDEX=0

SYMBOL_MAP={
    "EURUSD":"EUR/USD","GBPUSD":"GBP/USD","USDJPY":"USD/JPY","USDCHF":"USD/CHF",
    "AUDUSD":"AUD/USD","USDCAD":"USD/CAD","NZDUSD":"NZD/USD","EURJPY":"EUR/JPY",
    "GBPJPY":"GBP/JPY","EURGBP":"EUR/GBP","AUDJPY":"AUD/JPY","CADJPY":"CAD/JPY",
    "CHFJPY":"CHF/JPY","EURCHF":"EUR/CHF","GBPCHF":"GBP/CHF","EURAUD":"EUR/AUD",
    "GBPAUD":"GBP/AUD","EURCAD":"EUR/CAD","GBPCAD":"GBP/CAD","EURNZD":"EUR/NZD",
    "GBPNZD":"GBP/NZD","AUDNZD":"AUD/NZD","AUDCAD":"AUD/CAD","NZDCAD":"NZD/CAD",
    "AUDCHF":"AUD/CHF","NZDJPY":"NZD/JPY",
    "XAUUSD":"XAU/USD","XAGUSD":"XAG/USD","XTIUSD":"WTI/USD","XBRUSD":"BRENT/USD",
    "US30":"DJI","NAS100":"NDX","SPX500":"SPX","GER40":"DAX","UK100":"FTSE",
    "FRA40":"CAC","ESP35":"IBEX","ITA40":"FTSE MIB","JPN225":"NIKKEI","AUS200":"ASX 200",
    "BTCUSD":"BTC/USD","ETHUSD":"ETH/USD","SOLUSD":"SOL/USD","BNBUSD":"BNB/USD",
    "XRPUSD":"XRP/USD","ADAUSD":"ADA/USD","DOGEUSD":"DOGE/USD","DOTUSD":"DOT/USD",
    "AVAXUSD":"AVAX/USD","LINKUSD":"LINK/USD","MATICUSD":"MATIC/USD","LTCUSD":"LTC/USD"
}

def get_next_key():
    global KEY_INDEX
    if not KEYS: return None
    key=KEYS[KEY_INDEX % len(KEYS)]; KEY_INDEX+=1; return key

# ---- Twelve Data budget guard -------------------------------------------------------------------------------
# The free plan allows 8 calls/minute and 800 credits/day PER KEY. Before this guard, a scan that needed more than
# that simply got errors back and the bot read them as "no H1 data" = "no signal" - silently, for the rest of the day
# (credits reset at 00:00 UTC = 02:00 SAST, which is exactly when signals used to reappear). Now every call is counted,
# a local budget stops the bot from hammering the API, quota errors pause the feed until the right moment, and the
# state is exposed through td_budget_status() so /health and the admin alert can say so out loud.
_TD = {"day": None, "calls": 0, "mins": [], "blocked_until": 0.0, "blocked_reason": "", "last_error": None,
       "errors_today": 0, "quota_hits_today": 0}

def _utc_day(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).strftime("%Y-%m-%d")

def _td_limits():
    n = max(1, len(KEYS))
    try: per_min = int(os.getenv("TD_CALLS_PER_MIN", "8"))
    except ValueError: per_min = 8
    try: per_day = int(os.getenv("TD_DAILY_CREDITS", "800"))
    except ValueError: per_day = 800
    return per_min * n, per_day * n

def _td_roll_day(now):
    d = _utc_day(now)
    if _TD["day"] != d:
        _TD.update({"day": d, "calls": 0, "mins": [], "errors_today": 0, "quota_hits_today": 0})
        if _TD["blocked_reason"] == "daily": _TD["blocked_until"] = 0.0

def td_budget_status():
    now = time.time(); _td_roll_day(now); per_min, per_day = _td_limits()
    mins = [t for t in _TD["mins"] if now - t < 60]
    return {"day_utc": _TD["day"], "calls_today": _TD["calls"], "daily_limit": per_day,
            "calls_last_minute": len(mins), "per_minute_limit": per_min, "keys": len(KEYS),
            "paused": now < _TD["blocked_until"], "paused_reason": _TD["blocked_reason"] if now < _TD["blocked_until"] else "",
            "quota_hits_today": _TD["quota_hits_today"], "errors_today": _TD["errors_today"], "last_error": _TD["last_error"],
            "rejected_symbols": sorted({k[0] for k in _BAD_SYM if time.time() - _BAD_SYM[k][0] < 1800})}

def td_budget_available():
    """True when one more API call is allowed right now (used by the scan to stop early instead of burning errors)."""
    now = time.time(); _td_roll_day(now); per_min, per_day = _td_limits()
    if now < _TD["blocked_until"] or _TD["calls"] >= per_day: return False
    return len([t for t in _TD["mins"] if now - t < 60]) < per_min

def _td_note_error(r, now):
    msg = str((r or {}).get("message", r))[:200]; low = msg.lower(); _TD["last_error"] = msg; _TD["errors_today"] += 1
    if (r or {}).get("code") == 429 or "credits" in low or "limit" in low:
        _TD["quota_hits_today"] += 1
        if "day" in low and "minute" not in low:     # out of credits for the day -> nothing works until 00:00 UTC
            nxt = (int(now // 86400) + 1) * 86400 + 5
            _TD["blocked_until"] = nxt; _TD["blocked_reason"] = "daily"
        else:                                          # per-minute limit -> back off for the rest of the minute
            _TD["blocked_until"] = max(_TD["blocked_until"], now + 20); _TD["blocked_reason"] = "minute"

def td_set_patience(seconds):
    """Let data requests wait (up to `seconds`) for a free per-minute slot instead of failing. Used by the scheduled scan only."""
    _TD["patient_until"] = time.time() + max(0, seconds)
    if seconds > 0 and _TD.get("blocked_reason") == "minute": _TD["blocked_until"] = 0.0

# ---- per-key tracking: skip a key that is full for this minute or dead for today, instead of rotating blindly ----
_KEYST = {}
_BAD_SYM = {}      # (symbol, interval) -> (time, message) for symbols the feed rejects
def _KS(key):
    return _KEYST.setdefault(key, {"mins": [], "hold": 0.0, "dead_day": None})

def _pick_key(now):
    global KEY_INDEX
    if not KEYS: return None
    try: per_key = int(os.getenv("TD_CALLS_PER_MIN", "8"))
    except ValueError: per_key = 8
    today = _utc_day(now)
    for _ in range(len(KEYS)):
        key = KEYS[KEY_INDEX % len(KEYS)]; KEY_INDEX += 1
        st = _KS(key); st["mins"] = [t for t in st["mins"] if now - t < 60]
        if st["dead_day"] == today or now < st["hold"] or len(st["mins"]) >= per_key: continue
        return key
    return None

def _key_note_429(key, r):
    low = str((r or {}).get("message", "")).lower(); st = _KS(key)
    if "day" in low and "minute" not in low: st["dead_day"] = _utc_day()
    else: st["hold"] = time.time() + 15

def _KEY_ALL_BUSY():
    today = _utc_day(); dead = [k for k in KEYS if _KS(k)["dead_day"] == today]
    if KEYS and len(dead) == len(KEYS):
        return {"code": 429, "message": "You have run out of API credits for the day (every key used up)."}
    return {"code": 429, "message": "You have run out of API credits for the current minute on every key - will retry on the next run.", "local": True}

def td_request(symbol, interval, outputsize=50):
    if not KEYS: return {"code":500,"message":"No keys"}
    now = time.time(); _td_roll_day(now); per_min, per_day = _td_limits()
    if now < _TD["blocked_until"] and _TD["blocked_reason"] == "minute" and now < _TD.get("patient_until", 0):
        time.sleep(min(15, _TD["blocked_until"] - now)); now = time.time()
    if now < _TD["blocked_until"]:
        return {"code":429,"message":f"data feed paused ({_TD['blocked_reason']} limit) - {_TD['last_error'] or ''}","local":True}
    _TD["mins"] = [t for t in _TD["mins"] if now - t < 60]
    # PATIENT MODE (set by the scan): instead of dropping the symbol when this minute's calls are used, wait for a slot to free up.
    # Before this, a cold scan (12 pairs x 4-5 timeframes) hit the per-minute cap and half the pairs were skipped as "no data".
    _spins = 0
    while len(_TD["mins"]) >= per_min and time.time() < _TD.get("patient_until", 0) and _spins < 30:
        _spins += 1
        wait = max(0.5, min(5.0, 60 - (time.time() - min(_TD["mins"])) + 0.2)); time.sleep(wait)
        now = time.time(); _TD["mins"] = [t for t in _TD["mins"] if now - t < 60]
    if len(_TD["mins"]) >= per_min: return {"code":429,"message":"per-minute data budget used - will retry on the next run","local":True}
    if _TD["calls"] >= per_day: return {"code":429,"message":"daily data budget used (credits reset 00:00 UTC)","local":True}
    td_symbol=SYMBOL_MAP.get(symbol,symbol); last_error=None
    _bs = _BAD_SYM.get((symbol, interval))
    if _bs and time.time() - _bs[0] < 1800:       # known-bad for ~30 min: no call, no credits
        return {"code": 400, "message": f"{symbol} not available from the data feed: {_bs[1]}", "local": True}
    for _ in range(len(KEYS)):
        key=_pick_key(time.time())
        if key is None:
            last_error = last_error or _KEY_ALL_BUSY(); break
        url=f"https://api.twelvedata.com/time_series?symbol={td_symbol}&interval={interval}&outputsize={outputsize}&timezone=UTC&apikey={key}"
        try:
            _TD["calls"] += 1; _TD["mins"].append(time.time()); _KS(key)["mins"].append(time.time())
            r=requests.get(url,timeout=12).json()
            if "code" in r and r["code"]==429:
                last_error=r; _key_note_429(key, r)
                if "minute" in str(r.get("message","")).lower() and time.time() < _TD.get("patient_until", 0): time.sleep(12)   # provider says this minute is full: let it clear
                continue
            if "values" in r: return r
            last_error=r
            # A bad symbol / unsupported-on-this-plan error is the same on EVERY key. Retrying it on all keys burned up to 9 credits
            # per call and made the local budget say "used up" while Twelve Data itself still had credits. Stop, and remember it.
            if r.get("code") in (400, 404, 403) and "key" not in str(r.get("message", "")).lower():
                _BAD_SYM[(symbol, interval)] = (time.time(), str(r.get("message", ""))[:160]); break
        except Exception as e: last_error={"code":500,"message":str(e)}; continue
    last_error = last_error if last_error else {"code":500,"message":"fail"}
    _td_note_error(last_error, time.time())
    return last_error

def get_values(symbol, interval, outputsize=50):
    data=td_request(symbol, interval, outputsize)
    if "values" not in data: return None, data
    vals=data["values"]; vals.reverse(); candles=[]
    for v in vals:
        try: candles.append({"open":float(v["open"]),"high":float(v["high"]),"low":float(v["low"]),"close":float(v["close"]),"time":v.get("datetime",""),"volume":float(v.get("volume") or 0)})
        except: continue
    return candles, None

# ---- NEW: simple per-analysis cache so the same symbol+interval is never
# fetched twice in one call to full_multi_tf_analysis. Saves API quota and
# guarantees h1_ob and multi_ob score off the SAME 1h candles, not two
# separately-fetched (and possibly slightly different) sets. ----
_DATA_CACHE = {}
_BAR_SECONDS = {"1day": 86400, "4h": 14400, "1h": 3600, "15min": 900, "5min": 300}
# how old a cached copy may be and still be used when a fresh fetch FAILS (budget / quota): the higher timeframes barely
# change, so serving them stale is far better than reporting "no data"; the entry timeframes get only a short grace.
_MAX_STALE = {"1day": 36*3600, "4h": 12*3600, "1h": 3*3600, "15min": 30*60, "5min": 10*60}

def _cache_fresh(interval, stored_at, now):
    """A cached candle set stays valid until the NEXT bar of that timeframe opens (+20s for the feed to publish it).
    Daily/4H/1H data therefore costs 1 / 6 / 24 calls per symbol per day instead of one per scan."""
    bar = _BAR_SECONDS.get(interval, 120)
    return int((stored_at - 20) // bar) == int((now - 20) // bar)

cache_fresh = _cache_fresh   # public alias (names starting with _ are not exported through the trading_engine shim)

def get_values_cached(cache, symbol, interval, outputsize=50, historical=None):
    # BACKTEST SUPPORT: if `historical` provides pre-fetched candles for this
    # interval, use those instead of calling the live API — this is what lets
    # the backtester reuse this EXACT function (and therefore the exact same
    # scoring logic) instead of a separate reimplementation that could drift
    # from what's actually trading live.
    if historical and interval in historical:
        candles = historical[interval]
        return (candles[-outputsize:] if outputsize else candles), None
    key=(symbol, interval, outputsize)
    if key in cache: return cache[key]
    hit = None
    if not historical:   # live: reuse recent fetches across scans/users so the API quota lasts
        hit = _DATA_CACHE.get((symbol, interval))
        if hit and _cache_fresh(interval, hit[0], time.time()) and len(hit[1]) >= min(outputsize, 30):
            return hit[1][-outputsize:], None
    # reuse an earlier, larger fetch of the same symbol+interval (no extra API request)
    for (s, i, o), (cached_candles, _err) in list(cache.items()):
        if s == symbol and i == interval and cached_candles and o >= outputsize:
            return cached_candles[-outputsize:], None
    result = get_values(symbol, interval, outputsize)
    if not result or not result[0]:
        # fetch failed: fall back to the last good copy if it is not too old
        if hit and time.time() - hit[0] < _MAX_STALE.get(interval, 600) and len(hit[1]) >= min(outputsize, 30):
            return hit[1][-outputsize:], None
        cache[key] = result
        return result
    cache[key] = result
    if not historical and result and result[0]:
        _DATA_CACHE[(symbol, interval)] = (time.time(), result[0])
    return result

def cached_candles(symbol, interval):
    """Candles already fetched by earlier scans (no API call, no credit). [] when nothing is cached."""
    hit = _DATA_CACHE.get((symbol, interval))
    return list(hit[1]) if hit and hit[1] else []

# Days (UTC, MM-DD) when forex, metals and indices are shut or barely trade: no signals on them (crypto still trades). Add more with the env var EXTRA_MARKET_HOLIDAYS, e.g. "12-26,12-31".
MARKET_HOLIDAYS = {"12-25", "01-01"} | {x.strip() for x in os.environ.get("EXTRA_MARKET_HOLIDAYS", "").split(",") if x.strip()}

def is_market_open(symbol, as_of=None):
    # BACKTEST SUPPORT: as_of lets a backtest ask "was the market open at
    # THIS simulated point in time" instead of always checking right now.
    now_utc = as_of or datetime.utcnow(); weekday = now_utc.weekday(); hour = now_utc.hour
    crypto = ["BTCUSD","ETHUSD","SOLUSD","BNBUSD","XRPUSD","ADAUSD","DOGEUSD","DOTUSD","AVAXUSD","LINKUSD","MATICUSD","LTCUSD"]
    if symbol in crypto: return True, ""
    if now_utc.strftime("%m-%d") in MARKET_HOLIDAYS: return False, "Closed - public holiday (forex, gold and indices are barely trading)"
    if weekday==5: return False, "Closed - Saturday"
    if weekday==6 and hour<22: return False, "Closed - Sunday opens 22:00 UTC"
    if weekday==4 and hour>=22: return False, "Closed - Friday 22:00"
    return True, ""

def ema(candles, period):
    if len(candles)<period: return None
    closes=[c["close"] for c in candles]; ema_val=sum(closes[:period])/period; k=2/(period+1)
    for price in closes[period:]: ema_val=price*k + ema_val*(1-k)
    return ema_val

# ---- FIXED: proper Wilder's RSI, smoothed across the WHOLE fetched series
# (not just the earliest period+1 candles). Reflects current momentum. ----
def rsi(candles, period=14):
    if len(candles) < period + 1: return 50
    closes = [c["close"] for c in candles]
    changes = [closes[i] - closes[i-1] for i in range(1, len(closes))]

    gains = [max(c, 0) for c in changes]
    losses = [max(-c, 0) for c in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0: return 100
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

# ---- NEW: ATR, used for stop-loss distance and volatility-aware scalp checks ----
def atr(candles, period=14):
    if len(candles) < period + 1: return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i-1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    recent = trs[-period:]
    return sum(recent) / len(recent)

def get_htf_bias(symbol, cache, historical=None):
    candles,_=get_values_cached(cache, symbol,"1day",100, historical)
    if not candles or len(candles)<30: return "NEUTRAL",50,None
    swings = find_swing_points(candles, lookback=2)
    events = detect_structure_events(candles, swings)
    if events:
        bias = events[-1]["direction"]
    else:
        ema5=ema(candles,5); ema20=ema(candles,20)
        bias = ("BULLISH" if ema5>ema20 else "BEARISH" if ema5<ema20 else "NEUTRAL") if (ema5 and ema20) else "NEUTRAL"
    d_range = compute_dealing_range(swings, lookback_swings=8, candles=candles)
    current = candles[-1]["close"]
    premium = fib_level(d_range, current)*100 if d_range else 50
    return bias,premium,candles

def check_4h_alignment(symbol, daily_bias, cache, historical=None):
    candles,_=get_values_cached(cache, symbol,"4h",100, historical)
    if not candles or len(candles)<30: return False,"NEUTRAL"
    swings = find_swing_points(candles, lookback=2)
    events = detect_structure_events(candles, swings)
    if events:
        bias4h = events[-1]["direction"]
    else:
        ema5=ema(candles,5); ema20=ema(candles,20)
        bias4h = ("BULLISH" if ema5>ema20 else "BEARISH" if ema5<ema20 else "NEUTRAL") if (ema5 and ema20) else "NEUTRAL"
    aligned=(bias4h==daily_bias and daily_bias!="NEUTRAL"); return aligned,bias4h

def detect_candle(candles):
    if len(candles)<3: return [],0
    last=candles[-1]; prev=candles[-2]; patterns=[]; score=0
    body=abs(last["close"]-last["open"]); range_c=last["high"]-last["low"]
    if range_c==0: return [],0
    if prev["close"]<prev["open"] and last["close"]>last["open"] and last["close"]>prev["open"] and last["open"]<prev["close"]: patterns.append("Bull Engulf"); score+=4
    if prev["close"]>prev["open"] and last["close"]<last["open"] and last["close"]<prev["open"] and last["open"]>prev["close"]: patterns.append("Bear Engulf"); score+=4
    lower_wick=min(last["open"],last["close"])-last["low"]; upper_wick=last["high"]-max(last["open"],last["close"])
    if lower_wick>body*2 and upper_wick<body*0.5 and range_c>0: patterns.append("Hammer"); score+=3
    if upper_wick>body*2 and lower_wick<body*0.5: patterns.append("Hang Man"); score+=3
    if body<range_c*0.1: patterns.append("Doji"); score+=2
    return patterns,score

def detect_sweep(candles, bias):
    if len(candles)<12: return False,0
    recent=candles[-11:-1]; last=candles[-1]
    if "BULLISH" in bias.upper():
        recent_low=min([c["low"] for c in recent])
        if last["low"]<recent_low and last["close"]>recent_low: return True,3
    if "BEARISH" in bias.upper():
        recent_high=max([c["high"] for c in recent])
        if last["high"]>recent_high and last["close"]<recent_high: return True,3
    return False,0

def detect_fvg(candles):
    if len(candles)<4: return False
    c1=candles[-3]; c3=candles[-1]
    if c3["low"]>c1["high"]: return True
    if c3["high"]<c1["low"]: return True
    return False

# ================= REAL MARKET STRUCTURE (swings, BOS/CHoCH, liquidity, =================
# ================= dealing range) — replaces crude rolling-window checks =================
#
# WHY THIS EXISTS: the old approach used a rolling 20-candle high/low for
# "BOS" and a 10-candle high/low for "sweep" — arbitrary windows with no
# concept of genuine swing structure. That let a raw breakout candle at the
# top of an extended move score as a valid bullish continuation (BOS +
# daily/4H trend + a pattern), even with nothing above it but liquidity to
# grab before a pullback — exactly the false signal this section fixes.

def find_swing_points(candles, lookback=2):
    """A swing high/low: the most extreme high/low among `lookback` candles
    on both sides — a genuine structural pivot, not a window maximum."""
    swings = []
    n = len(candles)
    for i in range(lookback, n - lookback):
        window = candles[i-lookback:i+lookback+1]
        c = candles[i]
        left = candles[i-lookback:i]
        # Strictly higher than everything to the LEFT, >= everything to the right:
        # if two adjacent candles share an identical extreme (a flat top/bottom),
        # only the FIRST is the pivot. Without this, one turning point was
        # reported as two swings - corrupting HH/HL checks and fabricating
        # "equal highs/lows" liquidity pools out of a single pivot.
        if c["high"] == max(k["high"] for k in window) and c["high"] > max(k["high"] for k in left):
            swings.append({"index": i, "candle": c, "kind": "high"})
        if c["low"] == min(k["low"] for k in window) and c["low"] < min(k["low"] for k in left):
            swings.append({"index": i, "candle": c, "kind": "low"})
    return swings

def detect_structure_events(candles, swings):
    """Walks forward tracking the last confirmed swing and the active
    trend. BOS = price closes beyond the last swing in the SAME direction
    as the trend (continuation). CHoCH = closes beyond it AGAINST the
    trend — the first sign of a possible reversal.

    Break checks run BEFORE this candle's own swing-point status is
    recorded, so a candle that both breaks a prior swing AND becomes the
    new extreme itself (common on a single strong impulse candle) still
    registers the break — it isn't silently absorbed into swing-point
    formation just because it happens to be both things at once."""
    events = []
    if not swings: return events
    trend = None
    last_high = None; last_low = None
    swings_by_index = {s["index"]: s for s in swings}
    for i, c in enumerate(candles):
        if last_high is not None and c["close"] > last_high["candle"]["high"]:
            kind = "CHoCH" if trend in (None, "BEARISH") else "BOS"
            events.append({"index": i, "kind": kind, "direction": "BULLISH", "level": last_high["candle"]["high"], "candle": c})
            trend = "BULLISH"; last_high = None
        elif last_low is not None and c["close"] < last_low["candle"]["low"]:
            kind = "CHoCH" if trend in (None, "BULLISH") else "BOS"
            events.append({"index": i, "kind": kind, "direction": "BEARISH", "level": last_low["candle"]["low"], "candle": c})
            trend = "BEARISH"; last_low = None
        if i in swings_by_index:
            s = swings_by_index[i]
            if s["kind"] == "high": last_high = s
            else: last_low = s
    return events

def find_liquidity_zones(swings, tolerance_pct=0.0008):
    """Clusters swing highs within tolerance into a buy-side liquidity pool
    (equal highs), swing lows into sell-side (equal lows) — genuine resting
    stop-order pools, not an arbitrary N-candle lookback high/low."""
    zones = []
    highs = sorted([s for s in swings if s["kind"]=="high"], key=lambda s: s["candle"]["high"])
    lows = sorted([s for s in swings if s["kind"]=="low"], key=lambda s: s["candle"]["low"])
    def cluster(points, attr, kind):
        used = set()
        for i, p in enumerate(points):
            if p["index"] in used: continue
            level = p["candle"][attr]
            group = [p]
            for q in points[i+1:]:
                if q["index"] in used: continue
                other = q["candle"][attr]
                if level != 0 and abs(other-level)/level <= tolerance_pct:
                    group.append(q); used.add(q["index"])
            if len(group) >= 2:
                avg = sum(g["candle"][attr] for g in group)/len(group)
                zones.append({"price": avg, "kind": kind, "indices": [g["index"] for g in group]})
            used.add(p["index"])
    cluster(highs, "high", "buy_side")
    cluster(lows, "low", "sell_side")
    return zones

def check_sweep(zones, candles, lookback_bars=20):
    """Was any liquidity zone swept (wick through, close back inside)
    within the last `lookback_bars` candles? Returns the most recent sweep
    event (with its resulting direction), or None."""
    start_index = max(0, len(candles) - lookback_bars)
    latest = None
    for z in zones:
        zone_start = max(z["indices"], default=start_index) + 1
        for i in range(max(zone_start, start_index), len(candles)):
            c = candles[i]
            if z["kind"]=="buy_side" and c["high"] > z["price"] and c["close"] < z["price"]:
                if latest is None or i > latest["index"]: latest = {"index": i, "direction": "BEARISH"}
            if z["kind"]=="sell_side" and c["low"] < z["price"] and c["close"] > z["price"]:
                if latest is None or i > latest["index"]: latest = {"index": i, "direction": "BULLISH"}
    return latest

def compute_dealing_range(swings, lookback_swings=8, candles=None, raw_lookback=40):
    """Current dealing range from the most recent swing points — highest
    high and lowest low among them. Discount = below equilibrium (favorable
    for buying), Premium = above (favorable for selling).

    Also widens the range to include the raw recent candle extremes (not
    just CONFIRMED swing points) when `candles` is provided. A swing needs
    a couple of pullback candles afterward before it's confirmed — so a
    still-extending breakout that hasn't paused yet has no confirmed swing
    at its own tip, and without this widening, current price could sit
    miles outside a now-stale range, producing a nonsensical reading like
    "251% premium" instead of the correct "100%, fully extended right now."
    """
    top = None; bottom = None
    if len(swings) >= 2:
        recent = swings[-lookback_swings:]
        highs = [s for s in recent if s["kind"]=="high"]
        lows = [s for s in recent if s["kind"]=="low"]
        if highs: top = max(h["candle"]["high"] for h in highs)
        if lows: bottom = min(l["candle"]["low"] for l in lows)
    if candles:
        window = candles[-raw_lookback:]
        raw_high = max(c["high"] for c in window)
        raw_low = min(c["low"] for c in window)
        top = raw_high if top is None else max(top, raw_high)
        bottom = raw_low if bottom is None else min(bottom, raw_low)
    if top is None or bottom is None or top <= bottom:
        return None
    return {"high": top, "low": bottom}

def zone_of(dealing_range, price):
    if not dealing_range: return "none"
    eq = (dealing_range["high"] + dealing_range["low"]) / 2
    if price > eq: return "premium"
    if price < eq: return "discount"
    return "equilibrium"

def ob_in_zone(bounds, direction, dealing_range):
    """Is this specific order block actually SITTING in a zone appropriate
    to its direction — a bullish OB in discount/equilibrium, a bearish OB
    in premium/equilibrium? Without this check, "an order block exists"
    could be satisfied by a block sitting right at a fresh high (premium),
    which is exactly the false-confidence-to-chase-a-breakout pattern this
    whole rewrite exists to prevent — an order block is not inherently a
    reason to buy if it's up at the top of the move, not down in the dip."""
    if not bounds or not dealing_range: return False
    mid = (bounds[0] + bounds[1]) / 2
    z = zone_of(dealing_range, mid)
    if direction == "BULLISH": return z in ("discount", "equilibrium")
    if direction == "BEARISH": return z in ("premium", "equilibrium")
    return False

def fib_level(dealing_range, price):
    """0.0 at the range low, 1.0 at the range high — matches the old
    premium_pct field's semantics exactly, for compatibility."""
    if not dealing_range: return 0.5
    span = dealing_range["high"] - dealing_range["low"]
    if span == 0: return 0.5
    return (price - dealing_range["low"]) / span

# ---- FIXED: now takes `bias` and only returns an order block that AGREES
# with it (a bearish OB can no longer add score to a bullish setup).
# Also scans from the MOST RECENT candidate backward, so the nearest
# (most relevant, least likely already-invalidated) OB wins over an older
# one further back in the lookback window. ----
def detect_order_block(candles, bias=None):
    if len(candles) < 20: return False, "", 0, None
    last_close = candles[-1]["close"]; last_low = candles[-1]["low"]; last_high = candles[-1]["high"]
    want_bull = bias is None or "BULLISH" in bias.upper()
    want_bear = bias is None or "BEARISH" in bias.upper()

    for i in range(len(candles)-4, len(candles)-15, -1):
        c = candles[i]; body = abs(c["close"] - c["open"])
        if body == 0: continue
        next_candles = candles[i+1:i+5]
        if len(next_candles) < 2: continue

        if want_bull and c["close"] < c["open"]:
            impulse_high = max([cc["close"] for cc in next_candles])
            impulse_strength = (impulse_high - c["high"]) / c["high"] if c["high"]!=0 else 0
            if impulse_strength > 0.002:
                ob_low = c["low"]; ob_high = c["high"]; ob_mid = (ob_low + ob_high)/2
                tolerance = ob_high * 0.005 if ob_high > 1000 else ob_high * 0.0015
                # Invalidation: a normal retest dips INTO or slightly THROUGH
                # the zone before reversing — that's not a break, it's the
                # entry. Only treat it as genuinely broken if price closed a
                # full zone-height beyond it (a decisive structural break),
                # not just a marginal tick past a tight tolerance band.
                zone_height = ob_high - ob_low
                break_margin = max(zone_height, tolerance)
                broken = any(cc["close"] < ob_low - break_margin for cc in candles[i+1:-1])
                if broken: continue
                if abs(last_close - ob_mid) <= tolerance or (last_low <= ob_high and last_close >= ob_low):
                    return True, f"Bull OB {ob_low:.2f}-{ob_high:.2f}", 4, (ob_low, ob_high)

        if want_bear and c["close"] > c["open"]:
            impulse_low = min([cc["close"] for cc in next_candles])
            impulse_strength = (c["low"] - impulse_low) / c["low"] if c["low"]!=0 else 0
            if impulse_strength > 0.002:
                ob_low = c["low"]; ob_high = c["high"]; ob_mid = (ob_low + ob_high)/2
                tolerance = ob_high * 0.005 if ob_high > 1000 else ob_high * 0.0015
                # Same reasoning as the bullish case: only a full zone-height
                # breach counts as genuinely broken, not a marginal retest.
                zone_height = ob_high - ob_low
                break_margin = max(zone_height, tolerance)
                broken = any(cc["close"] > ob_high + break_margin for cc in candles[i+1:-1])
                if broken: continue
                if abs(last_close - ob_mid) <= tolerance or (last_high >= ob_low and last_close <= ob_high):
                    return True, f"Bear OB {ob_low:.2f}-{ob_high:.2f}", 4, (ob_low, ob_high)
    return False, "", 0, None

# ---- NEW: decimal precision per instrument CATEGORY, not per live price
# level. The old approach ("if price < 20, use 5 decimals, else 2") breaks
# down constantly: JPY pairs and indices sit above 20 but need their own
# conventions, and crypto alts drift across that threshold over time,
# silently changing how many decimals a symbol displays from one signal to
# the next. This is fixed per-symbol instead, matching how real trading
# platforms quote each instrument. ----
# Prices shown in text (zones, levels, FVGs) use the PAIR'S OWN decimals (EURUSD 5, USDJPY 3, gold 2, indices 1 ...). They used to
# be printed with 5 SIGNIFICANT figures, which cut digits off (EURUSD 1.0823 instead of 1.08234, US30 45124 instead of 45123.5).
_TXT = threading.local()
def _px(v):
    sym = getattr(_TXT, "symbol", None)
    try:
        return f"{float(v):.{price_decimals(sym)}f}" if sym else f"{float(v):.5g}"
    except (TypeError, ValueError):
        return str(v)


def price_decimals(symbol):
    if symbol == "XAUUSD": return 2
    if symbol == "XAGUSD": return 3
    if symbol in ("XTIUSD", "XBRUSD"): return 2
    if symbol in ("US30","NAS100","SPX500","GER40","UK100","FRA40","ESP35","ITA40","JPN225","AUS200"): return 1
    if symbol in ("BTCUSD","ETHUSD"): return 2
    if symbol in ("SOLUSD","BNBUSD","LINKUSD","LTCUSD","AVAXUSD"): return 3
    if symbol in ("XRPUSD","ADAUSD","DOGEUSD","DOTUSD","MATICUSD"): return 5
    if "JPY" in symbol: return 3
    return 5  # standard forex majors/crosses (pipette precision)

# ---- NEW: builds a short, plain-language explanation FROM the same factors
# that produced the score — not a separate guess, just that reasoning
# translated into a sentence a human can read in the Telegram message. ----
def build_rationale(symbol, final_bias, score, daily_bias, aligned_4h, bias_4h, premium_pct,
                     rsi_h1, bos_bull, bos_bear, breakout_bull, breakout_bear,
                     h1_fvg, m5_fvg, h1_ob, h1_ob_zone, m5_ob, multi_ob, multi_ob_details,
                     h1_sweep, m5_sweep, h1_patterns, m5_patterns):
    direction_word = "buyers" if final_bias == "BULLISH" else "sellers"
    parts = []

    if aligned_4h:
        parts.append(f"daily and 4H trend both point {final_bias.lower()}, so {direction_word} have the higher-timeframe trend behind them")
    elif daily_bias != "NEUTRAL":
        parts.append(f"daily trend is {daily_bias.lower()}")

    if final_bias == "BULLISH" and premium_pct <= 35:
        parts.append(f"price is in the discount zone of its recent range ({premium_pct:.0f}%), a level buyers have tended to defend")
    elif final_bias == "BEARISH" and premium_pct >= 65:
        parts.append(f"price is in the premium zone of its recent range ({premium_pct:.0f}%), a level sellers have tended to defend")

    if h1_sweep or m5_sweep:
        parts.append("a recent liquidity sweep took out resting stops just before reversing")

    ob_note = None
    if h1_ob: ob_note = f"an H1 {h1_ob_zone.split(' ')[0].lower()} order block"
    elif multi_ob: ob_note = f"an order block on {multi_ob_details.split('|')[0].strip()}"
    elif m5_ob: ob_note = "a fresh 5-minute order block"
    if ob_note:
        parts.append(f"price is reacting from {ob_note}")

    if h1_fvg or m5_fvg:
        parts.append("an unfilled imbalance (fair value gap) sits nearby, often acting as a magnet")

    if bos_bull or bos_bear or breakout_bull or breakout_bear:
        parts.append(f"structure just broke {'higher' if final_bias=='BULLISH' else 'lower'}, confirming momentum")

    pats = h1_patterns + m5_patterns
    if pats:
        parts.append(f"a {', '.join(sorted(set(pats)))} candle confirms rejection at this level")

    if final_bias=="BULLISH" and 40<=rsi_h1<=55:
        parts.append(f"RSI at {rsi_h1:.0f} shows a healthy pullback, not an overbought chase")
    elif final_bias=="BEARISH" and 45<=rsi_h1<=60:
        parts.append(f"RSI at {rsi_h1:.0f} shows a healthy pullback, not an oversold chase")

    if not parts:
        return f"{score}/10 confluence with no single dominant factor — lower-conviction setup, size accordingly."

    return f"{'; '.join(parts)}.".capitalize()

# ---- FIXED: reuses the already-fetched 1h candles instead of re-fetching,
# and passes bias through so it doesn't count an opposite-direction OB. ----
def detect_multi_tf_ob(symbol, bias, cache, h1_candles=None, historical=None):
    timeframes = ["4h","2h","1h"]; ob_found = False; ob_details = []; total_score = 0
    for tf in timeframes:
        if tf == "1h" and h1_candles is not None:
            candles = h1_candles
        else:
            candles,_ = get_values_cached(cache, symbol, tf, 50, historical)
        if not candles or len(candles) < 20: continue
        found, zone, score, _bounds = detect_order_block(candles, bias)
        if found: ob_found = True; ob_details.append(f"{tf.upper()} {zone}"); total_score += score
    return ob_found, " | ".join(ob_details), total_score

# ---- FIXED: now backed by a real economic calendar (news_calendar.py via
# JBlanked's API) instead of guessed date ranges, and scoped to the specific
# SYMBOL being analyzed — only blocks symbols actually correlated with the
# currency behind the imminent event, not a blanket block on everything. ----
def is_news_time(symbol, user_settings):
    trade_news = user_settings.get("trade_news", True)
    if trade_news:
        return False, ""  # user is OK trading through news — nothing to check
    blocked, event = news_calendar.is_in_blackout(
        symbol,
        minutes_before=user_settings.get("news_blackout_before_min", 15),
        minutes_after=user_settings.get("news_blackout_after_min", 15),
    )
    if blocked and event:
        when = event["time"].strftime("%H:%M UTC")
        return True, f"NEWS BLOCKED - {event['currency']} {event['name']} ({when})"
    return False, ""

# ================= 10-STRATEGY CONFLUENCE ENGINE =================
# Each of the ten strategies below is evaluated INDEPENDENTLY and returns
# either a direction ("BULLISH"/"BEARISH") or nothing. The confluence
# score is simply how many strategies agree on the same direction.
# Anything under `min_score` (currently 2 — see DEFAULT_WEIGHTS below for
# the history of that number) is not sent to the user.
#
# HONEST CAVEATS baked into the design:
#  - These aren't ten independent opinions. AMD, Wyckoff, SMC, ICT and the
#    Liquidity Sweep model can all be triggered by the SAME sweep event, so
#    a single stop-hunt can legitimately earn several votes at once. The
#    backtester (backtest.py / analyze_backtest.py) is how you find out
#    whether "5+ aligned" actually has an edge — don't assume it does.
#  - Volume Profile uses real volume when the data feed provides it
#    (crypto, some indices) and falls back to a time-at-price (TPO) profile
#    when it doesn't (spot forex has no real volume).
#  - ICT's SMT divergence needs a second correlated instrument's feed and
#    is NOT implemented; ICT votes on Asia-sweep + killzone MSS + OTE only.
#  - "Buy/Sell Power flip" (from the Power Channel indicator) is an
#    approximation: dominance of buying vs selling candle-body pressure
#    flipping across two consecutive M5 windows.

STRATEGY_NAMES = [
    "AMD", "SMC", "ICT", "Wyckoff", "Supply&Demand",
    "Volume Profile", "Breakout+Retest", "Trend Following",
    "Mean Reversion", "Liquidity Sweep",
]

DEFAULT_WEIGHTS = {name: 1.0 for name in STRATEGY_NAMES}
DEFAULT_WEIGHTS.update({
    # LOWERED from 5->2 and 1->2: in testing, several of the ten strategies
    # individually need quite narrow conditions (Trend Following needs
    # 200+ clean trending candles, ICT only evaluates inside a ~6hr/day
    # killzone window, Wyckoff/AMD need specific range geometry). Requiring
    # FIVE of them to agree simultaneously turned out to be unrealistic for
    # live data (zero signals across 11 real hours). This is a judgment
    # call, not a backtested number — validate it with backtest.py once you
    # have real results, and adjust from there.
    "min_score": 2,        # strategies that must line up before a signal is sent
    "regular_min_score": 5,  # REGULAR (SMC) mode: checklist items (of 10) needed (lowered from 6 by request); the 4 required gates already count
    "max_opposing": 2,     # if more than this many strategies vote the OTHER way, skip
    "zone_veto": True,     # never buy in premium / sell in discount unless a zone-appropriate OB backs it
    "fixed_tp_r": 0,       # 0 = off. HIGH-WIN-RATE profile: set e.g. 1.0 to use a fixed 1R target
    "trend_cont": False,   # OFF: backtest (11 pairs, Mar-Nov 2026) of the TREND-CONTINUATION entry (daily+4H+1H agree, price at the far end of the range): 388 extra regular trades 31% win / -57R, scalp -55R. Opt in per user with user_settings["trend_trades"]=True
    "tc_ext_pct": 35,      # price must be within this % of the range extreme (<=35% for sells, >=65% for buys)
    "tc_extra_score": 0,   # extra checklist points a trend-continuation setup needs on top of regular_min_score
    "require_fvg": True,   # REGULAR mode: the move must have left a fair value gap (imbalance). Backtest (8 pairs, 293 continuation trades): with FVG 41% win / +32R, without 34% / -14R
    "scalp_require_fvg": True,
})
# ---- BOT PROFILE (set BOT_PROFILE on a SECOND deployment to run a higher-win-rate bot; unset = the main bot) ----
# Same signals, same stops - only the take-profit is a fixed small multiple of the risk. Backtest (11 pairs, Mar-Nov 2026, learning + pauses):
#   default (1:2 / liquidity up to 3R): ~41% win, +58R, 12% max drawdown      <- best profit, the main bot
#   balanced (1.5R target):             ~47% win, +30R, 13% drawdown
#   steady   (1.0R target):             ~55% win, +16R, 21% drawdown
#   (a 0.75R target reached ~61% win but made no profit after costs, so it is not offered)
BOT_PROFILE = (os.getenv("BOT_PROFILE", "default") or "default").lower()
PROFILE_TP_R = {"default": 0.0, "balanced": 1.5, "steady": 1.0}
DEFAULT_WEIGHTS["fixed_tp_r"] = float(os.getenv("FIXED_TP_R") or PROFILE_TP_R.get(BOT_PROFILE, 0.0))


# ---- v25 rework constants (all from the Mar-Nov 2026 MT5 backtests on 8 pairs) ----
LIQ_MAX_R = 3.0            # liquidity take-profit is only used when it is within 3R. Targets of 5R+ won just 6-13% of the time; 2-3R targets were profitable
REGULAR_STOP_FLOOR_ATR = 1.0   # stop is never tighter than 1.0 x 1H ATR (was 0.5): trades stopped out inside 4h won only 2-8%
MAX_COST_R_SCALP = 0.08    # scalp stops are small, so costs bite harder: with this cap the scalp backtest went from -78R to about break-even on EURUSD/BTC/gold
MAX_COST_R = 0.15          # skip a signal when the spread would cost more than 15% of the stop distance (ETHUSD lost 0.33R per trade to spread alone)
# Typical broker spreads in PRICE units (from the user's MT5 exports). Anything not listed is estimated by asset class in est_spread().
SPREAD_EST = {"EURUSD": 0.00018, "USDCHF": 0.00021, "XAUUSD": 0.36, "BTCUSD": 42.0, "ETHUSD": 8.1, "US30": 3.4, "NAS100": 29.0, "XTIUSD": 0.05, "XBRUSD": 0.05, "XAGUSD": 0.04, "USDZAR": 0.0073, "SPX500": 2.4}

def est_spread(symbol, price, user_settings=None):
    """Estimated spread in price units, or None when unknown (then the cost check is skipped). Never lower than what the user configured."""
    try:
        if symbol in SPREAD_EST: base = SPREAD_EST[symbol]
        elif symbol.endswith("JPY"): base = 0.02
        elif symbol.startswith("XAU"): base = 0.36
        elif symbol[:3] in ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOG", "DOT", "AVA", "LIN", "MAT", "LTC"): base = 0.003 * price
        elif symbol in ("US30", "NAS100", "SPX500", "GER40", "UK100", "FRA40", "ESP35", "ITA40", "JPN225", "AUS200"): return None
        else: base = 0.00020
        us = user_settings or {}
        cfg = None
        if symbol.startswith("XAU"): cfg = us.get("spread_gold")
        elif symbol.endswith("JPY"): cfg = (us.get("spread_forex") or 0) * 0.01 if us.get("spread_forex") else None
        elif len(symbol) == 6 and not symbol.startswith(("BTC", "ETH", "XAG", "XTI", "XBR")): cfg = (us.get("spread_forex") or 0) * 0.0001 if us.get("spread_forex") else None
        return max(base, float(cfg)) if cfg else base
    except Exception:
        return None

# ---------------- shared helpers ----------------

def _fmt_score(s):
    s = round(s, 1)
    return int(s) if s == int(s) else s

def _dt(c):
    t = c.get("time") if isinstance(c, dict) else None
    if isinstance(t, datetime): return t
    if isinstance(t, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try: return datetime.strptime(t, fmt)
            except ValueError: pass
    return None

def _ny(dt_utc):
    try:
        from zoneinfo import ZoneInfo
        return dt_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return dt_utc - timedelta(hours=4)  # EDT approximation if tz data is unavailable

def killzone_name(dt_utc):
    """ICT killzones in New York time: London 03:00-06:00, NY open 08:00-11:00."""
    if dt_utc is None: return None
    h = _ny(dt_utc).hour
    if 3 <= h < 6: return "London killzone"
    if 8 <= h < 11: return "NY killzone"
    return None

def adx(candles, period=14):
    """Wilder's ADX. Below ~20 = no trend (range), above ~25 = trending."""
    n = len(candles)
    if n < period * 2 + 1: return None
    plus_dm, minus_dm, tr = [], [], []
    for i in range(1, n):
        up = candles[i]["high"] - candles[i-1]["high"]
        dn = candles[i-1]["low"] - candles[i]["low"]
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i-1]["close"]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    def dx(a, p, m):
        if a == 0: return 0.0
        pdi, mdi = 100 * p / a, 100 * m / a
        s = pdi + mdi
        return 0.0 if s == 0 else 100 * abs(pdi - mdi) / s
    a_s, p_s, m_s = sum(tr[:period]), sum(plus_dm[:period]), sum(minus_dm[:period])
    dxs = [dx(a_s, p_s, m_s)]
    for i in range(period, len(tr)):
        a_s = a_s - a_s / period + tr[i]
        p_s = p_s - p_s / period + plus_dm[i]
        m_s = m_s - m_s / period + minus_dm[i]
        dxs.append(dx(a_s, p_s, m_s))
    if len(dxs) < period: return None
    val = sum(dxs[:period]) / period
    for d in dxs[period:]:
        val = (val * (period - 1) + d) / period
    return val

def volume_profile(candles, bins=24):
    """Volume Profile / Market Profile. Uses real volume if >=80% of bars
    carry it, otherwise counts time-at-price (TPO). Returns POC, value
    area (VAH/VAL) and high/low-volume nodes."""
    if not candles: return None
    lo = min(c["low"] for c in candles); hi = max(c["high"] for c in candles)
    if hi <= lo: return None
    vols = [(c.get("volume", 0) or 0) for c in candles]
    use_vol = sum(1 for v in vols if v > 0) >= 0.8 * len(candles)
    mean_vol = (sum(vols) / len(vols)) if use_vol else 1.0
    bw = (hi - lo) / bins
    prof = [0.0] * bins
    for c, v in zip(candles, vols):
        wgt = (v if v > 0 else mean_vol) if use_vol else 1.0
        b0 = min(bins - 1, int((c["low"] - lo) / bw)); b1 = min(bins - 1, int((c["high"] - lo) / bw))
        share = wgt / (b1 - b0 + 1)
        for b in range(b0, b1 + 1): prof[b] += share
    total = sum(prof); mean = total / bins
    poc_i = max(range(bins), key=lambda i: prof[i])
    lo_i = hi_i = poc_i; acc = prof[poc_i]
    while acc < 0.7 * total and (lo_i > 0 or hi_i < bins - 1):
        below = prof[lo_i - 1] if lo_i > 0 else -1
        above = prof[hi_i + 1] if hi_i < bins - 1 else -1
        if above >= below: hi_i += 1; acc += prof[hi_i]
        else: lo_i -= 1; acc += prof[lo_i]
    center = lambda i: lo + (i + 0.5) * bw
    hvns = [center(i) for i in range(1, bins - 1)
            if prof[i] > 1.25 * mean and prof[i] >= prof[i-1] and prof[i] >= prof[i+1]]
    lvns = [center(i) for i in range(1, bins - 1)
            if prof[i] < 0.6 * mean and prof[i] <= prof[i-1] and prof[i] <= prof[i+1]]
    return {"poc": center(poc_i), "vah": lo + (hi_i + 1) * bw, "val": lo + lo_i * bw,
            "hvns": hvns, "lvns": lvns, "uses_volume": use_vol}

def recent_fvg(candles, direction, max_age=30, after_index=0):
    """Most recent unfilled fair value gap in `direction` (3-candle imbalance)."""
    n = len(candles)
    for i in range(n - 1, max(2, n - max_age) - 1, -1):
        if i < after_index: break
        a, c = candles[i - 2], candles[i]
        later = candles[i + 1:]
        if direction == "BULLISH" and a["high"] < c["low"]:
            if not later or min(k["low"] for k in later) > a["high"]:
                return {"index": i, "top": c["low"], "bottom": a["high"]}
        if direction == "BEARISH" and a["low"] > c["high"]:
            if not later or max(k["high"] for k in later) < a["low"]:
                return {"index": i, "top": a["low"], "bottom": c["high"]}
    return None

def _bull_pat(pats): return any(p in pats for p in ("Bull Engulf", "Hammer"))
def _bear_pat(pats): return any(p in pats for p in ("Bear Engulf", "Hang Man"))

def power_flip(m5):
    """Approximation of a buy/sell 'power' flip: candle-body pressure
    dominance switching between two consecutive 8-bar windows."""
    if len(m5) < 20: return None
    def powers(seg):
        return (sum(max(c["close"] - c["open"], 0) for c in seg),
                sum(max(c["open"] - c["close"], 0) for c in seg))
    pb, ps = powers(m5[-16:-8]); nb, ns = powers(m5[-8:])
    if ps > pb and nb > ns: return "BULLISH"
    if pb > ps and ns > nb: return "BEARISH"
    return None

def find_fresh_zone(candles, direction, atr, max_back=60):
    """Untouched demand (bullish) / supply (bearish) zone: the last opposite
    candle before an imbalanced move of >=1.2 ATR that price has not
    revisited since."""
    n = len(candles)
    if not atr: return None
    for i in range(n - 4, max(n - max_back, 2), -1):
        c = candles[i]
        if direction == "BULLISH" and c["close"] < c["open"]:
            imp = max(k["close"] for k in candles[i+1:i+4]) - c["high"]
            if imp >= 1.2 * atr and all(k["low"] > c["high"] for k in candles[i+4:n-2]):
                return (c["low"], c["high"])
        if direction == "BEARISH" and c["close"] > c["open"]:
            imp = c["low"] - min(k["close"] for k in candles[i+1:i+4])
            if imp >= 1.2 * atr and all(k["high"] < c["low"] for k in candles[i+4:n-2]):
                return (c["low"], c["high"])
    return None

# ---------------- the ten strategies ----------------
# Each takes the shared context dict `x` and returns (direction|None, note).

def strat_amd(x):
    """Accumulation box -> sweep of one side (manipulation) -> reclaim ->
    retest of the box's Point of Control -> distribution move."""
    h1, atr, price = x["h1"], x["atr_h1"], x["price"]
    if not atr or len(h1) < 40: return None, ""
    for post in range(1, 9):
        for box_len in (12, 18, 24):
            box = h1[-(post + box_len):-post]
            if len(box) < box_len: continue
            bh = max(c["high"] for c in box); bl = min(c["low"] for c in box)
            height = bh - bl
            if height <= 0 or height > 4.0 * atr: continue             # must be a tight, sideways box
            if abs(box[-1]["close"] - box[0]["open"]) > 0.5 * height: continue   # no drift
            prof = volume_profile(box, bins=12)
            if not prof: continue
            poc = prof["poc"]
            for c in h1[-post:]:
                if c["low"] < bl and c["close"] > bl and price > bl and abs(price - poc) <= 0.3 * height:
                    return "BULLISH", f"box {_px(bl)}-{_px(bh)} lows swept, reclaimed, PoC {_px(poc)} retested"
                if c["high"] > bh and c["close"] < bh and price < bh and abs(price - poc) <= 0.3 * height:
                    return "BEARISH", f"box {_px(bl)}-{_px(bh)} highs swept, reclaimed, PoC {_px(poc)} retested"
    return None, ""

def strat_smc(x):
    """HTF order block (that swept liquidity first) -> LTF BOS/CHoCH -> LTF FVG."""
    m5 = x["m5"]
    for d in ("BULLISH", "BEARISH"):
        tfs = []
        for tf, cand, rng in (("H1", x["h1"], x["h1_range"]), ("H4", x["h4"], x["h4_range"])):
            if len(cand) < 20: continue
            found, _z, _s, bounds = detect_order_block(cand, d)
            if found and ob_in_zone(bounds, d, rng): tfs.append(tf)
        if not tfs: continue
        swept = any(ev and ev["direction"] == d for ev in (x["h1_sweep"], x["m5_sweep"]))
        if not swept: continue
        evs = [e for e in x["m5_events"] if e["direction"] == d and e["index"] >= len(m5) - 30]
        if not evs: continue
        ev = evs[-1]
        fvg = recent_fvg(m5, d, max_age=30, after_index=max(ev["index"] - 1, 2))
        if not fvg: continue
        return d, f"{'/'.join(tfs)} order block after liquidity sweep, M5 {ev['kind']} + FVG"
    return None, ""

def strat_ict(x):
    """ICT 2022 model: killzone active -> Asia range swept -> M5 market
    structure shift inside a killzone -> price in the 62-79% OTE zone."""
    now = x["now"]
    kz = killzone_name(now)
    if not kz: return None, ""
    day = now.date() if now.hour >= 5 else (now - timedelta(days=1)).date()
    asia_start = datetime(day.year, day.month, day.day, 0, 0)
    asia_end = asia_start + timedelta(hours=5)
    stream = []
    for src in (x["h1"], x["m5"]):
        for c in src:
            t = _dt(c)
            if t: stream.append((t, c))
    stream.sort(key=lambda p: p[0])
    asia = [c for t, c in stream if asia_start <= t < asia_end]
    if len(asia) < 3: return None, ""
    ah = max(c["high"] for c in asia); al = min(c["low"] for c in asia)
    sweep_t = None; d = None
    for t, c in stream:
        if t < asia_end: continue
        if c["low"] < al and c["close"] > al: sweep_t, d = t, "BULLISH"
        elif c["high"] > ah and c["close"] < ah: sweep_t, d = t, "BEARISH"
    if not d: return None, ""
    ev = None
    for e in x["m5_events"]:
        et = _dt(e["candle"])
        if e["direction"] == d and et and et >= sweep_t and killzone_name(et) and e["index"] >= len(x["m5"]) - 60:
            ev = e
    if not ev: return None, ""
    after = [c for t, c in stream if t >= sweep_t]
    price = x["price"]
    if d == "BULLISH":
        s = min(c["low"] for c in after); hgh = max(c["high"] for c in after)
        if hgh <= s: return None, ""
        r = (hgh - price) / (hgh - s)
    else:
        s = max(c["high"] for c in after); low = min(c["low"] for c in after)
        if s <= low: return None, ""
        r = (price - low) / (s - low)
    if 0.62 <= r <= 0.79:
        return d, f"{kz}: Asia {'low' if d=='BULLISH' else 'high'} swept, MSS, OTE {r*100:.0f}% retrace"
    return None, ""

def strat_wyckoff(x):
    """Spring/Upthrust + Test -> Last Point of Support/Supply, after a
    prior markdown/markup into a trading range."""
    h1, atr = x["h1"], x["atr_h1"]
    if not atr or len(h1) < 90: return None, ""
    base = h1[-60:-6]
    rh = max(c["high"] for c in base); rl = min(c["low"] for c in base)
    height = rh - rl
    if height <= 0 or height > 10 * atr: return None, ""     # must actually be a range
    prior = h1[-90:-60]
    prior_avg = sum(c["close"] for c in prior) / len(prior)
    mid = (rh + rl) / 2
    tail = h1[-6:]
    def quieter(a, spring):
        va, vs = a.get("volume", 0) or 0, spring.get("volume", 0) or 0
        if va > 0 and vs > 0: return va < vs
        return (a["high"] - a["low"]) < (spring["high"] - spring["low"])
    for idx, c in enumerate(tail[:-1]):
        after = tail[idx + 1:]
        if prior_avg > mid and c["low"] < rl and c["close"] > rl:
            test = any(a["low"] > c["low"] and a["low"] <= rl + 0.35 * height and quieter(a, c) for a in after)
            if test and tail[-1]["close"] > rl + 0.15 * height and x["price"] > c["close"]:
                return "BULLISH", f"spring below {_px(rl)}, quiet higher-low test, last point of support"
        if prior_avg < mid and c["high"] > rh and c["close"] < rh:
            test = any(a["high"] < c["high"] and a["high"] >= rh - 0.35 * height and quieter(a, c) for a in after)
            if test and tail[-1]["close"] < rh - 0.15 * height and x["price"] < c["close"]:
                return "BEARISH", f"upthrust above {_px(rh)}, quiet lower-high test, last point of supply"
    return None, ""

def strat_supply_demand(x):
    """Fresh zone + buy/sell power flip + engulfing candle."""
    h1, atr, price = x["h1"], x["atr_h1"], x["price"]
    if not atr: return None, ""
    flip = power_flip(x["m5"])
    if not flip: return None, ""
    pats = set(x["m5_patterns"]) | set(x["h1_patterns"])
    for d in ("BULLISH", "BEARISH"):
        if flip != d: continue
        if d == "BULLISH" and "Bull Engulf" not in pats: continue
        if d == "BEARISH" and "Bear Engulf" not in pats: continue
        zone = find_fresh_zone(h1, d, atr)
        if not zone or not ob_in_zone(zone, d, x["h1_range"]): continue
        zl, zh = zone
        if zl - 0.2 * atr <= price <= zh + 0.2 * atr:
            kind = "demand" if d == "BULLISH" else "supply"
            return d, f"fresh {kind} zone {_px(zl)}-{_px(zh)}, power flip, engulfing"
    return None, ""

def strat_volume_profile(x):
    """Return to a High Volume Node / POC with a rejection candle."""
    prof, atr, price = x["profile"], x["atr_h1"], x["price"]
    if not prof or not atr: return None, ""
    tol = 0.35 * atr
    nodes = [("POC", prof["poc"])] + [("HVN", h) for h in prof["hvns"]]
    hit = [(n, l) for n, l in nodes if abs(price - l) <= tol]
    if not hit: return None, ""
    name, level = hit[0]
    pats = set(x["m5_patterns"]) | set(x["h1_patterns"])
    src = "volume" if prof["uses_volume"] else "time-at-price"
    if _bull_pat(pats) and price <= prof["poc"] + tol:
        return "BULLISH", f"rejection at {name} {_px(level)} ({src} profile), buying at/below fair value"
    if _bear_pat(pats) and price >= prof["poc"] - tol:
        return "BEARISH", f"rejection at {name} {_px(level)} ({src} profile), selling at/above fair value"
    return None, ""

def strat_breakout_retest(x):
    """Clean breakout (>70% body, volume-confirmed if available) of a range,
    then a RETEST of the broken level - not the first break."""
    h1, atr, price = x["h1"], x["atr_h1"], x["price"]
    n = len(h1)
    if not atr or n < 50: return None, ""
    for b in range(n - 9, n - 1):
        base = h1[b - 30:b]
        if len(base) < 30: continue
        rh = max(k["high"] for k in base); rl = min(k["low"] for k in base)
        if rh - rl > 8 * atr: continue                      # not a range
        c = h1[b]; rng = c["high"] - c["low"]
        if rng <= 0 or abs(c["close"] - c["open"]) / rng <= 0.7: continue
        vols = [(k.get("volume", 0) or 0) for k in base]
        if sum(1 for v in vols if v > 0) >= 0.8 * len(base) and (c.get("volume", 0) or 0) > 0:
            if c["volume"] <= 1.2 * (sum(vols) / len(vols)): continue
        after = h1[b + 1:]
        if c["close"] > rh and c["close"] > c["open"]:
            if any(a["low"] <= rh + 0.25 * atr and a["close"] > rh - 0.1 * atr for a in after) \
               and price > rh and price - rh <= 1.2 * atr:
                return "BULLISH", f"strong breakout above {_px(rh)}, retest held"
        if c["close"] < rl and c["close"] < c["open"]:
            if any(a["high"] >= rl - 0.25 * atr and a["close"] < rl + 0.1 * atr for a in after) \
               and price < rl and rl - price <= 1.2 * atr:
                return "BEARISH", f"strong breakdown below {_px(rl)}, retest rejected"
    return None, ""

def strat_trend_following(x):
    """50/200 EMA + HH/HL (or LH/LL), pullback to the 21 EMA, BOS in trend direction."""
    h1, atr, price = x["h1"], x["atr_h1"], x["price"]
    n = len(h1)
    if not atr or n < 205: return None, ""
    e21, e50, e200 = ema(h1, 21), ema(h1, 50), ema(h1, 200)
    if None in (e21, e50, e200): return None, ""
    highs = [s for s in x["h1_swings"] if s["kind"] == "high"][-2:]
    lows = [s for s in x["h1_swings"] if s["kind"] == "low"][-2:]
    if len(highs) < 2 or len(lows) < 2: return None, ""
    hh = highs[1]["candle"]["high"] > highs[0]["candle"]["high"]
    hl = lows[1]["candle"]["low"] > lows[0]["candle"]["low"]
    lh = highs[1]["candle"]["high"] < highs[0]["candle"]["high"]
    ll = lows[1]["candle"]["low"] < lows[0]["candle"]["low"]
    recent = h1[-10:]   # the EMA touch comes BEFORE the BOS, so look back a little further
    bos = [e for e in x["h1_events"] if e["index"] >= n - 12]
    daily = x["daily_bias"]
    if e50 > e200 and price > e200 and hh and hl and daily != "BEARISH":
        touched = min(c["low"] for c in recent) <= e21 + 0.4 * atr and h1[-1]["close"] > e21 - 0.4 * atr
        if touched and any(e["direction"] == "BULLISH" for e in bos):
            return "BULLISH", "uptrend (50>200 EMA, HH/HL), pullback to 21 EMA, bullish BOS"
    if e50 < e200 and price < e200 and lh and ll and daily != "BULLISH":
        touched = max(c["high"] for c in recent) >= e21 - 0.4 * atr and h1[-1]["close"] < e21 + 0.4 * atr
        if touched and any(e["direction"] == "BEARISH" for e in bos):
            return "BEARISH", "downtrend (50<200 EMA, LH/LL), pullback to 21 EMA, bearish BOS"
    return None, ""

def strat_mean_reversion(x):
    """RSI extreme at HTF support/resistance, only when ADX < 20 (no trend)."""
    h1, atr, price = x["h1"], x["atr_h1"], x["price"]
    a = x["adx_h1"]
    if not atr or a is None or a >= 20: return None, ""
    r = x["rsi_h1"]
    h4, d1 = x["h4"], x["d1"]
    if len(h4) < 20: return None, ""
    res = [max(c["high"] for c in h4[-40:])] + [z["price"] for z in x["h4_liq"] if z["kind"] == "buy_side"]
    sup = [min(c["low"] for c in h4[-40:])] + [z["price"] for z in x["h4_liq"] if z["kind"] == "sell_side"]
    if d1:
        res.append(max(c["high"] for c in d1[-20:])); sup.append(min(c["low"] for c in d1[-20:]))
    if r > 70 and any(lv - 0.8 * atr <= price <= lv + 0.5 * atr for lv in res):
        return "BEARISH", f"RSI {r:.0f} overbought at HTF resistance, ADX {a:.0f} (ranging)"
    if r < 30 and any(lv - 0.5 * atr <= price <= lv + 0.8 * atr for lv in sup):
        return "BULLISH", f"RSI {r:.0f} oversold at HTF support, ADX {a:.0f} (ranging)"
    return None, ""

def strat_liquidity_sweep(x):
    """Equal highs/lows taken by a wick, then an immediate reversal candle."""
    for label, ev, cand, recent in (("M5", x["m5_sweep"], x["m5"], 8), ("H1", x["h1_sweep"], x["h1"], 3)):
        if not ev or ev["index"] < len(cand) - recent: continue
        d = ev["direction"]
        for k in range(ev["index"], len(cand)):
            pats, _ = detect_candle(cand[:k + 1])
            if d == "BULLISH" and any(p in pats for p in ("Hammer", "Bull Engulf", "Doji")):
                return d, f"{label} equal lows swept, reversal candle ({', '.join(pats)})"
            if d == "BEARISH" and any(p in pats for p in ("Hang Man", "Bear Engulf", "Doji")):
                return d, f"{label} equal highs swept, reversal candle ({', '.join(pats)})"
    return None, ""

STRATEGY_FUNCS = [
    ("AMD", strat_amd), ("SMC", strat_smc), ("ICT", strat_ict), ("Wyckoff", strat_wyckoff),
    ("Supply&Demand", strat_supply_demand), ("Volume Profile", strat_volume_profile),
    ("Breakout+Retest", strat_breakout_retest), ("Trend Following", strat_trend_following),
    ("Mean Reversion", strat_mean_reversion), ("Liquidity Sweep", strat_liquidity_sweep),
]

def build_confluence_rationale(direction, score, aligned):
    """Plain-language summary: which strategies lined up and why."""
    if not aligned: return "No strategies aligned."
    parts = "; ".join(f"{name}: {note}" for name, note in aligned)
    return f"{_fmt_score(score)}/10 strategies agree on a {direction.lower()} setup. {parts}."

# ================= REGULAR (SMC) MODE: DAILY BIAS -> 1H SMC -> 15m/5m ENTRY =================
#
# Top-down, like the TradingView reference chart:
#   1. DAILY BIAS (structure: last daily BOS/CHoCH) decides the ONLY direction allowed. No bias = no trade.
#   2. 1H chart = the SMC map: swing structure (BOS/CHoCH), dealing range with
#      premium / equilibrium / discount, order blocks (Bu-OB / Be-OB), equal
#      highs/lows, previous-day high/low, liquidity sweeps. The trade must come
#      from an unmitigated 1H order block in the right half of the range
#      (discount for buys, premium for sells) - never a chase.
#   3. 15m and 5m REFINE THE ENTRY: price must have tapped the 1H order block
#      and then shown a 15m structure shift (CHoCH/BOS) in the bias direction;
#      a 5m trigger (BOS or engulfing/hammer) adds confirmation.
#   4. The STOP goes beyond the order block / the sweep low-high (structure),
#      not an arbitrary distance. TP = the user's RR multiple of that stop.
# The ten strategies still vote on the 1H chart, but only votes WITH the daily
# bias count, and they are one checklist item rather than the trigger.

SWING_1H = 4          # swing length for 1H "swing structure" (bigger than the 2-bar internal swings -> fewer, cleaner BOS/CHoCH)
REGULAR_CHECKLIST = ["Daily bias", "4H agrees", "1H structure agrees", "Right side of range", "1H order block tapped",
                     "FVG / imbalance", "Liquidity swept", "15m structure shift", "5m trigger", "Strategies agree"]

def _ob_for_event(candles, ev, direction):
    """LuxAlgo-style order block: the candle with the lowest low (bullish) / highest
    high (bearish) between the swing that got broken and the candle that broke it."""
    e = ev["index"]; start = max(0, e - 20)
    for k in range(e - 1, max(-1, e - 60), -1):   # find the broken swing's candle (the level that was closed beyond)
        c = candles[k]
        if (direction == "BULLISH" and c["high"] == ev["level"]) or (direction == "BEARISH" and c["low"] == ev["level"]):
            start = k; break
    window = candles[start:e]
    if not window: return None
    if direction == "BULLISH": m = min(range(len(window)), key=lambda j: window[j]["low"])
    else: m = max(range(len(window)), key=lambda j: window[j]["high"])
    idx = start + m; c = candles[idx]
    return {"index": idx, "low": c["low"], "high": c["high"], "break_index": e, "kind": ev["kind"]}

def find_h1_poi(h1, events, direction, rng, atr, price, zone_free=False):
    """Nearest UNMITIGATED 1H order block (not closed through since it formed), sitting in
    the correct half of the dealing range, of sane size."""
    best = None
    for ev in [e for e in events if e["direction"] == direction][-6:]:
        ob = _ob_for_event(h1, ev, direction)
        if not ob or ob["high"] <= ob["low"]: continue
        after = h1[ev["index"] + 1:]
        if direction == "BULLISH" and any(c["close"] < ob["low"] for c in after): continue
        if direction == "BEARISH" and any(c["close"] > ob["high"] for c in after): continue
        if not zone_free and not ob_in_zone((ob["low"], ob["high"]), direction, rng): continue
        if (ob["high"] - ob["low"]) > 3.0 * atr: continue
        dist = (price - ob["high"]) if direction == "BULLISH" else (ob["low"] - price)   # >0: price still on the approach side
        key = abs(dist)
        if best is None or key < best[0]: best = (key, ob)
    return best[1] if best else None

def find_mitigation_block(h1, events, direction, rng, atr, price, zone_free=False):
    """Mitigation block / breaker: an order block of the OPPOSITE direction that price has since closed through
    (e.g. a bullish OB that broke down becomes bearish supply when price rallies back up into it). Valid while
    price has not closed back through it, sitting in the right half of the range, of sane size."""
    opp = _opp(direction); best = None
    for ev in [e for e in events if e["direction"] == opp][-6:]:
        ob = _ob_for_event(h1, ev, opp)
        if not ob or ob["high"] <= ob["low"] or (ob["high"] - ob["low"]) > 3.0 * atr: continue
        broke = None
        for k in range(ev["index"] + 1, len(h1)):
            cl = h1[k]["close"]
            if (opp == "BULLISH" and cl < ob["low"]) or (opp == "BEARISH" and cl > ob["high"]): broke = k; break
        if broke is None: continue
        later = h1[broke + 1:]
        if direction == "BEARISH" and any(k["close"] > ob["high"] for k in later): continue
        if direction == "BULLISH" and any(k["close"] < ob["low"] for k in later): continue
        if not zone_free and not ob_in_zone((ob["low"], ob["high"]), direction, rng): continue
        dist = (price - ob["high"]) if direction == "BULLISH" else (ob["low"] - price)
        if best is None or abs(dist) < best[0]: best = (abs(dist), {**ob, "type": "MB", "kind": "mitigation"})
    return best[1] if best else None

def best_poi(h1, events, direction, rng, atr, price, zone_free=False):
    """Nearest 1H point of interest: an unmitigated order block OR a mitigation block."""
    cands = []
    ob = find_h1_poi(h1, events, direction, rng, atr, price, zone_free)
    if ob: cands.append({**ob, "type": "OB"})
    mb = find_mitigation_block(h1, events, direction, rng, atr, price, zone_free)
    if mb: cands.append(mb)
    if not cands: return None
    dist = lambda o: abs((price - o["high"]) if direction == "BULLISH" else (o["low"] - price))
    return min(cands, key=dist)

def liquidity_grab(candles, swings, direction, d1, lookback=24):
    """Was sell-side (for buys) / buy-side (for sells) liquidity taken in the last `lookback` 1H
    candles - a prior swing extreme or the previous-day low/high - with the close back inside?"""
    n = len(candles); start = max(1, n - lookback); notes = []
    kind = "low" if direction == "BULLISH" else "high"
    levels = [(s["candle"][kind], "swing " + kind) for s in swings if s["kind"] == kind and s["index"] < start][-4:]
    if d1 and len(d1) >= 2:
        pd = d1[-2]; levels.append((pd["low"], "previous-day low") if direction == "BULLISH" else (pd["high"], "previous-day high"))
    for lvl, name in levels:
        for c in candles[start:]:
            if direction == "BULLISH" and c["low"] < lvl < c["close"]: return f"{name} {_px(lvl)} swept"
            if direction == "BEARISH" and c["high"] > lvl > c["close"]: return f"{name} {_px(lvl)} swept"
    return None

def find_grab(candles, swings, direction, d1, lookback=12):
    """Most recent liquidity grab in the last `lookback` 1H candles: buy-side swept (wick above a prior swing
    high / equal highs / previous-day high, close back below) for BEARISH, sell-side for BULLISH. Returns the
    swept level and the extreme of the grab - used as a 'sweep reversal' point of interest."""
    n = len(candles); start = max(1, n - lookback)
    hi = direction == "BEARISH"; kind = "high" if hi else "low"
    levels = [(s["candle"][kind], f"swing {kind}") for s in swings if s["kind"] == kind and s["index"] < start][-5:]
    for z in find_liquidity_zones(swings, 0.0008):
        if (z["kind"] == "buy_side") == hi and max(z["indices"]) < start: levels.append((z["price"], "equal " + kind + "s"))
    if d1 and len(d1) >= 2:
        pd = d1[-2]; levels.append((pd[kind], "previous-day " + kind))
    best = None
    for lvl, name in levels:
        for i in range(start, n):
            k = candles[i]
            if (hi and k["high"] > lvl > k["close"]) or ((not hi) and k["low"] < lvl < k["close"]):
                if best is None or i > best["index"]: best = {"index": i, "level": lvl, "name": name}
    if not best: return None
    seg = candles[best["index"]:]
    extreme = max(k["high"] for k in seg) if hi else min(k["low"] for k in seg)
    low, high = (best["level"], extreme) if hi else (extreme, best["level"])
    return {"index": best["index"], "low": low, "high": high, "kind": "sweep", "name": best["name"], "level": best["level"]}

def _h1_rejection(h1, direction, poi, atr_h1, look=3):
    """Hammer / engulfing on one of the last `look` CLOSED 1H candles that wicked into the zone and closed back out of its
    near half (bullish: closed above the zone midpoint; bearish: below it)."""
    if len(h1) < look + 4: return None
    mid = (poi["low"] + poi["high"]) / 2.0; tol = 0.15 * atr_h1
    for k in range(2, look + 2):                      # h1[-1] may still be forming, so start at h1[-2]
        seg = h1[:len(h1) - k + 1]; cdl = seg[-1]
        pats, _ = detect_candle(seg)
        if direction == "BULLISH" and _bull_pat(pats) and cdl["low"] <= poi["high"] + tol and cdl["close"] > mid:
            return [p for p in pats if p in ("Bull Engulf", "Hammer")][0]
        if direction == "BEARISH" and _bear_pat(pats) and cdl["high"] >= poi["low"] - tol and cdl["close"] < mid:
            return [p for p in pats if p in ("Bear Engulf", "Hang Man")][0]
    return None

def _m5_trigger(m5, direction, m5_events):
    if not m5: return None
    ev = [e for e in m5_events if e["direction"] == direction and e["index"] >= len(m5) - 24]
    if ev: return f"5m {ev[-1]['kind']}"
    for k in range(0, 3):
        seg = m5[:len(m5) - k] if k else m5
        pats, _ = detect_candle(seg)
        if direction == "BULLISH" and _bull_pat(pats): return "5m " + [p for p in pats if p in ("Bull Engulf", "Hammer")][0]
        if direction == "BEARISH" and _bear_pat(pats): return "5m " + [p for p in pats if p in ("Bear Engulf", "Hang Man")][0]
    return None

def _opp(d): return "BEARISH" if d == "BULLISH" else "BULLISH"

def liquidity_pools(candles, swings, d1):
    """Resting liquidity on a chart: swing highs/lows and equal highs/lows that price has NOT traded
    through since they formed ('untaken'), plus previous-day and prior-5-day highs/lows.
    side 'sell' = sell-side liquidity (stops under lows), 'buy' = buy-side (stops over highs)."""
    pools = []
    for s in swings[-40:]:
        hi = s["kind"] == "high"; lvl = s["candle"]["high" if hi else "low"]
        later = candles[s["index"] + 1:]
        taken = any(k["high"] > lvl for k in later) if hi else any(k["low"] < lvl for k in later)
        pools.append({"name": "swing high" if hi else "swing low", "level": lvl, "taken": taken, "side": "buy" if hi else "sell"})
    for z in find_liquidity_zones(swings, 0.0008):
        later = candles[max(z["indices"]) + 1:]
        buy = z["kind"] == "buy_side"
        taken = any(k["high"] > z["price"] for k in later) if buy else any(k["low"] < z["price"] for k in later)
        pools.append({"name": "equal highs" if buy else "equal lows", "level": z["price"], "taken": taken, "side": "buy" if buy else "sell"})
    if d1 and len(d1) >= 2:
        pd, today = d1[-2], d1[-1]
        pools.append({"name": "previous-day high", "level": pd["high"], "taken": today["high"] > pd["high"], "side": "buy"})
        pools.append({"name": "previous-day low", "level": pd["low"], "taken": today["low"] < pd["low"], "side": "sell"})
    if d1 and len(d1) >= 7:
        wk = d1[-6:-1]; wh = max(k["high"] for k in wk); wl = min(k["low"] for k in wk)
        pools.append({"name": "5-day high", "level": wh, "taken": d1[-1]["high"] > wh, "side": "buy"})
        pools.append({"name": "5-day low", "level": wl, "taken": d1[-1]["low"] < wl, "side": "sell"})
    return pools

def untaken_liquidity(pools, price, side, n=4):
    """Nearest untaken pools: side 'sell' -> below price, 'buy' -> above price."""
    if side == "sell": cand = sorted([p for p in pools if p["side"] == "sell" and not p["taken"] and p["level"] < price], key=lambda p: -p["level"])
    else: cand = sorted([p for p in pools if p["side"] == "buy" and not p["taken"] and p["level"] > price], key=lambda p: p["level"])
    seen, out = set(), []
    for p in cand:
        k = round(p["level"], 5)
        if k in seen: continue
        seen.add(k); out.append(p)
    return out[:n]

def htf_pois(direction, d1, h4, h1, price):
    """Unmitigated order blocks in the `direction` (daily, 4H, 1H) - e.g. the daily Bu-OB in discount that
    price is falling toward. Nearest to price first."""
    out = []
    for name, cand, lb in (("Daily", d1, 2), ("4H", h4, 3), ("1H", h1, SWING_1H)):
        if not cand or len(cand) < 30: continue
        sw = find_swing_points(cand, lb); ev = detect_structure_events(cand, sw)
        rng = compute_dealing_range(sw, 12, cand, 120 if name == "1H" else 60); a = atr(cand, 14)
        if not rng or not a: continue
        poi = find_h1_poi(cand, ev, direction, rng, a, price)
        if not poi: continue
        dist = (price - poi["high"]) if direction == "BULLISH" else (poi["low"] - price)
        if dist < -(poi["high"] - poi["low"]): continue       # price is already beyond it
        out.append({"tf": name, "low": poi["low"], "high": poi["high"], "dist": dist, "kind": poi["kind"]})
    out.sort(key=lambda p: abs(p["dist"]))
    return out

def _fmt_pool(p): return f"{p['name']} {_px(p['level'])}"

def _entry_from_poi(c, direction, poi, pullback_target=None, trend=False):
    """Stage 3+4 for ONE direction/POI: tap -> 15m structure shift -> 5m trigger -> structural stop -> room check."""
    symbol, h1, d1, h4, now, cache, historical = c["symbol"], c["h1"], c["d1"], c["h4"], c["now"], c["cache"], c["historical"]
    atr_h1, h1_range, h1_swings, h1_events = c["atr_h1"], c["h1_range"], c["h1_swings"], c["h1_events"]
    pullback = pullback_target is not None
    last_ev = h1_events[-1] if h1_events else None
    zone = c["zone"]
    items = {k: False for k in REGULAR_CHECKLIST}; notes = {}
    items["Daily bias"] = True; notes["Daily bias"] = f"daily {c['daily_bias'].lower()}"
    items["4H agrees"] = c["bias_4h"] == direction; notes["4H agrees"] = f"4H {c['bias_4h'].lower()}"
    items["1H structure agrees"] = bool(last_ev and last_ev["direction"] == direction)
    notes["1H structure agrees"] = f"last 1H break: {last_ev['kind']} {last_ev['direction'].lower()}" if last_ev else "no 1H break yet"
    items["Right side of range"] = (zone == "discount") if direction == "BULLISH" else (zone == "premium")
    notes["Right side of range"] = f"price at {c['h1_pct']:.0f}% of the 1H range ({zone})"
    is_sweep = poi.get("kind") == "sweep"
    poi_txt = (f"1H sweep of {poi['name']} {_px(poi['level'])}" if is_sweep else
               f"1H {'Bull' if direction=='BULLISH' else 'Bear'} {poi.get('type','OB')} {_px(poi['low'])}-{_px(poi['high'])}")
    tag = "PULLBACK " if pullback else ("TREND " if trend else "")

    def out(reason, details=None, score=None):
        sc = sum(items.values()) if score is None else score
        d = {"checklist": dict(items), "notes": notes, "regular_mode": True, "poi": poi, "zone": zone, "pullback": pullback}
        if details: d.update(details)
        return c["_out"](reason, score=sc, bias=direction, entry=price, pct=h1_pct, details=d, extra={"mode_stage": "regular"})

    price = c["price"]; h1_pct = c["h1_pct"]
    # CREDIT SAVER (live only, regular mode): fetch the 5m candles first and run the SAME tap test on them (96 x 5m = the 8h window the 15m
    # test uses). If the zone was not touched there is nothing to confirm, so the 15m fetch is skipped. Same result as before, one call fewer.
    m5 = get_values_cached(cache, symbol, "5min", 100, historical)[0] or []
    if historical is None and len(m5) >= 96:      # only when a full ~8h of 5m bars is in hand (a short cached copy would hide an older tap)
        rec = m5   # all ~100 fetched 5m bars (about 8h20m) - slightly MORE than the 8h the 15m tap test looks at, so a tap can never be missed
        touched = any(k["low"] <= poi["high"] for k in rec) if direction == "BULLISH" else any(k["high"] >= poi["low"] for k in rec)
        if not touched:
            _TD["lazy_skips"] = _TD.get("lazy_skips", 0) + 1
            return out(f"{tag}{poi_txt} not tapped yet - waiting", {"waiting_for": "tap",
                       "heads_up": {"key": f"{symbol}|tap|{direction}|{round(poi['low'],5)}", "text": f"{symbol}: price is approaching the {poi_txt}. Watching for a 15m structure shift {direction.lower()} after the tap before any signal."}})
    m15 = [] if (historical is not None and "15min" not in historical) else (get_values_cached(cache, symbol, "15min", 100, historical)[0] or [])
    if not m15 and not m5:
        return out("No 15m/5m data to confirm the entry")
    ltf = m15 or m5
    price = (m5 or m15)[-1]["close"]; h1_pct = fib_level(h1_range, price) * 100
    look = ltf[-32:] if m15 else ltf[-96:]
    base = len(ltf) - len(look); tap = None
    for i, k in enumerate(look):
        if (direction == "BULLISH" and k["low"] <= poi["high"]) or (direction == "BEARISH" and k["high"] >= poi["low"]):
            tap = base + i; break
    if tap is None:
        return out(f"{tag}{poi_txt} not tapped yet - waiting", {"waiting_for": "tap",
                   "heads_up": {"key": f"{symbol}|tap|{direction}|{round(poi['low'],5)}", "text": f"{symbol}: price is approaching the {poi_txt}. Watching for a 15m structure shift {direction.lower()} after the tap before any signal."}})
    after_tap = ltf[tap:]
    buf = 0.25 * atr_h1
    if (direction == "BULLISH" and any(k["close"] < poi["low"] - buf for k in after_tap)) or \
       (direction == "BEARISH" and any(k["close"] > poi["high"] + buf for k in after_tap)):
        return out(f"{poi_txt} was closed through after the tap - order block invalidated")
    items["1H order block tapped"] = True; notes["1H order block tapped"] = f"{poi_txt} tapped"
    sw = find_swing_points(ltf, lookback=2); evs = detect_structure_events(ltf, sw)
    mss = [e for e in evs if e["direction"] == direction and e["index"] >= tap and e["index"] >= len(ltf) - (16 if m15 else 48)]
    tf_name = "15m" if m15 else "5m"
    if mss: items["15m structure shift"] = True; notes["15m structure shift"] = f"{tf_name} {mss[-1]['kind']} {direction.lower()} after the tap"
    else:
        rej = _h1_rejection(h1, direction, poi, atr_h1)     # a clean 1H hammer / engulfing rejecting the zone counts as the confirmation too
        if rej: items["15m structure shift"] = True; tf_name = "1H"; notes["15m structure shift"] = f"1H rejection at the zone ({rej})"
    m5_swings = find_swing_points(m5, lookback=2) if m5 else []
    m5_events = detect_structure_events(m5, m5_swings) if m5 else []
    trig = _m5_trigger(m5, direction, m5_events)
    if trig: items["5m trigger"] = True; notes["5m trigger"] = trig
    grab = liquidity_grab(h1, h1_swings, direction, d1)
    if grab: items["Liquidity swept"] = True; notes["Liquidity swept"] = grab
    fvg = recent_fvg(ltf, direction, max_age=30, after_index=max(tap - 1, 2)) or recent_fvg(h1, direction, max_age=30)
    if fvg and ((fvg["bottom"] <= poi["high"] + atr_h1 and fvg["top"] >= poi["low"] - atr_h1) or mss):
        items["FVG / imbalance"] = True; notes["FVG / imbalance"] = f"FVG {_px(fvg['bottom'])}-{_px(fvg['top'])}"
    try:
        m5_l = m5 or []
        sw2 = find_swing_points(h1, 2)
        h4_sw = find_swing_points(h4, 2) if h4 else []
        x = {"symbol": symbol, "now": now, "price": price, "d1": d1, "h4": h4, "h1": h1, "m5": m5_l,
             "daily_bias": c["daily_bias"], "bias_4h": c["bias_4h"], "aligned_4h": c["aligned_4h"], "atr_h1": atr_h1,
             "atr_m5": atr(m5_l, 14) if m5_l else None, "rsi_h1": rsi(h1, 14), "adx_h1": adx(h1, 14),
             "h1_swings": sw2, "h1_events": detect_structure_events(h1, sw2), "h1_range": h1_range,
             "h4_range": compute_dealing_range(h4_sw, 8, h4) if h4 else None, "h4_liq": find_liquidity_zones(h4_sw, 0.0012) if h4 else [],
             "m5_swings": m5_swings, "m5_events": m5_events, "m5_liq": find_liquidity_zones(m5_swings, 0.001) if m5_swings else [],
             "m5_patterns": detect_candle(m5_l)[0] if m5_l else [], "h1_patterns": detect_candle(h1)[0], "profile": volume_profile(h1[-100:])}
        x["h1_liq"] = find_liquidity_zones(sw2, 0.0008)
        x["h1_sweep"] = check_sweep(x["h1_liq"], h1, lookback_bars=20)
        x["m5_sweep"] = check_sweep(x["m5_liq"], m5_l, lookback_bars=30) if m5_l else None
        votes = {}
        for name, fn in STRATEGY_FUNCS:
            try: votes[name] = fn(x)
            except Exception: votes[name] = (None, "")
    except Exception:
        votes = {n: (None, "") for n in STRATEGY_NAMES}
    agree = [n for n in STRATEGY_NAMES if votes[n][0] == direction]
    against = [n for n in STRATEGY_NAMES if votes[n][0] and votes[n][0] != direction]
    if len(agree) >= 4: items["Strategies agree"] = True
    notes["Strategies agree"] = f"{len(agree)}/10 with this direction" + (f" ({', '.join(agree)})" if agree else "")
    score = sum(items.values())
    common = {"votes": {n: votes[n][0] for n in STRATEGY_NAMES}, "strategies_agree": agree, "strategies_against": against}
    if not items["15m structure shift"]:
        _hu = None if (pullback or trend) else {"key": f"{symbol}|conf|{direction}|{round(poi['low'], 5)}",
              "text": f"{symbol}: SETUP FORMING - price has tapped the {poi_txt} ({direction.lower()} setup). The bot is waiting for a {tf_name} structure shift {direction.lower()} before it will send a signal."}
        return out(f"{tag}{poi_txt} tapped, but no {tf_name} structure shift {direction.lower()} yet - waiting for confirmation ({score}/10)", {**common, "waiting_for": "confirmation", **({"heads_up": _hu} if _hu else {})})
    if pullback and not is_sweep and not items["1H structure agrees"]:
        return out(f"Pullback {direction.lower()} setup rejected: the 1H structure hasn't turned {direction.lower()} yet", common)

    entry = price
    if direction == "BULLISH":
        extreme = min([poi["low"]] + [k["low"] for k in after_tap]); stop = extreme - buf; risk = entry - stop
    else:
        extreme = max([poi["high"]] + [k["high"] for k in after_tap]); stop = extreme + buf; risk = stop - entry
    min_risk = c.get("min_stop_atr", 0.5) * atr_h1   # stop floor: a stop tighter than half a 1H ATR sits inside normal noise (seen in backtests as 2-5 pip stops)
    if 0 < risk < min_risk:
        risk = min_risk; stop = entry - risk if direction == "BULLISH" else entry + risk
    liq_pool = None
    if pullback:
        # take the first (nearest, order blocks before liquidity pools) target that leaves enough room; the TP sits
        # AT an order block's near edge, or just before an untaken liquidity pool (which is where price is drawn to)
        cands_t = pullback_target if isinstance(pullback_target, list) else [pullback_target]
        pullback_target = None; target = None; too_far = None
        for t in cands_t:
            if t["tf"] == "liquidity": tl = t["low"] + (0.1 * atr_h1 if direction == "BEARISH" else -0.1 * atr_h1)
            else: tl = t["high"] if direction == "BEARISH" else t["low"]
            rm = (entry - tl) if direction == "BEARISH" else (tl - entry)
            if risk > 0 and rm >= min_rr_of(c) * risk:
                if rm > PULLBACK_MAX_R * risk: too_far = rm / risk; break      # a counter-trend target this far away almost never gets hit (backtest: 4R+ pullback targets lost -110R)
                pullback_target, target, room = t, tl, rm; break
        if pullback_target is None and too_far:
            return out(f"Pullback target is {too_far:.1f}R away - counter-trend targets beyond {PULLBACK_MAX_R:.0f}R rarely get hit, so it is skipped", common)
        if pullback_target is None:
            t0 = cands_t[0]; tl0 = t0["high"] if (direction == "BEARISH" and t0["tf"] != "liquidity") else (t0["low"] if t0["tf"] != "liquidity" else t0["low"])
            rm0 = ((entry - tl0) if direction == "BEARISH" else (tl0 - entry))
            return out(f"Only {max(rm0,0)/risk:.1f}R of room to the nearest target - need {min_rr_of(c):.1f}R" if risk > 0 else "Rejected: invalid stop distance", common)
    else:
        target = h1_range["high"] if direction == "BULLISH" else h1_range["low"]
        room = (target - entry) if direction == "BULLISH" else (entry - target)
        if trend:   # price is already at the far end of the range: there is no range target ahead, so aim at the reward ratio (or untaken liquidity within 3R)
            target = entry + risk * c["rr"] if direction == "BULLISH" else entry - risk * c["rr"]; room = risk * c["rr"]
        # TAKE PROFIT AT UNTAKEN LIQUIDITY: price is drawn to resting stops (swing / equal highs-lows, previous-day and 5-day levels).
        # Use the nearest untaken pool in the trade direction that leaves at least the user's reward ratio (and at most LIQ_MAX_R = 3R), stopping just short of it. If none fits, fall back
        # to the user's reward-ratio target below.
        liq_pool = None
        if risk > 0 and c.get("pools"):
            side = "buy" if direction == "BULLISH" else "sell"
            for lp in untaken_liquidity(c["pools"], entry, side, 6):
                tl = lp["level"] - 0.1 * atr_h1 if direction == "BULLISH" else lp["level"] + 0.1 * atr_h1
                rm = (tl - entry) if direction == "BULLISH" else (entry - tl)
                if max(min_rr_of(c), c.get("rr", 2.0)) * risk <= rm <= LIQ_MAX_R * risk: liq_pool, target, room = lp, tl, rm; break
    if c.get("fixed_tp") and not pullback and risk > 0:   # HIGH-WIN-RATE profile: a fixed small target (k x risk) instead of the reward ratio / liquidity target
        target = entry + risk * c["fixed_tp"] if direction == "BULLISH" else entry - risk * c["fixed_tp"]; room = risk * c["fixed_tp"]; liq_pool = None
    if risk <= 0: return out("Rejected: invalid stop distance", common)
    if risk > 3.0 * atr_h1: return out(f"Stop would be {risk/atr_h1:.1f} ATR wide (beyond the order block) - setup too wide to trade", common)
    _fast = False
    if room < min_rr_of(c) * risk:
        # FAST 1:1 TRADE: not enough room for the user's reward ratio, but the setup itself is valid -> send it with a 1R target instead of skipping it
        # (backtest: ~90 extra trades, 59-62% win, +12R to +17R, +2 signals/week). Never for pullbacks. Users can switch it off in Settings.
        if c.get("fast_trades") and not pullback and risk > 0:
            target = entry + risk if direction == "BULLISH" else entry - risk; room = risk; liq_pool = None; _fast = True
        else:
            return out(f"Only {room/risk:.1f}R of room to the target - need {min_rr_of(c):.1f}R", common)
    _sp = est_spread(symbol, entry, c.get("user_settings"))
    _cap = MAX_COST_R_SCALP if c.get("scalp") else MAX_COST_R
    if _sp and risk > 0 and _sp / risk > _cap:
        return out(f"Spread (~{_px(_sp)}) would cost {_sp/risk:.0%} of the stop distance - skipped (over {_cap:.0%} of the risk is lost to costs)", {**common, "cost_skip": True})
    if c.get("require_fvg") and not pullback and not items["FVG / imbalance"]:
        return out(f"{poi_txt} tapped and {tf_name} confirmed, but the move left no fair value gap (imbalance) - skipped ({score}/10)", {**common, "waiting_for": "fvg"})
    if score < c["min_score"] + (1 if pullback else 0) + (c.get("tc_extra", 0) if trend else 0):   # trading against the daily bias needs one more confirmation than a trade with it
        return out(f"{score}/10 checklist - need {c['min_score']}+ ({', '.join(k for k, v in items.items() if not v)} missing)", common)
    rr = c["rr"]
    tp = target if (pullback or liq_pool or _fast or c.get("fixed_tp")) else (entry + risk * rr if direction == "BULLISH" else entry - risk * rr)
    if pullback:
        tgt_desc = (f"the untaken {pullback_target['name']} {_px(pullback_target['low'])}" if pullback_target["tf"] == "liquidity" else
                    f"the {pullback_target['tf']} {'Bull' if c['daily_bias']=='BULLISH' else 'Bear'} OB {_px(pullback_target['low'])}-{_px(pullback_target['high'])}")
        why = [f"PULLBACK {direction.lower()} with the 1H move, against the daily {c['daily_bias'].lower()} bias: price is heading toward {tgt_desc}",
               f"1H: {poi_txt}" + (" then rejected" if is_sweep else " tapped")]
    elif _fast: why = [f"FAST 1:1 TRADE: Daily {direction.lower()} bias, 1H {zone} ({h1_pct:.0f}% of range), {poi_txt} tapped - little room to a bigger target, so this one aims for just 1R (quick, higher win rate, smaller profit)"]
    elif trend: why = [f"TREND CONTINUATION {direction.lower()}: daily, 4H and 1H all {direction.lower()}, price at {h1_pct:.0f}% of the 1H range (the far end of the move)", f"1H: {poi_txt} tapped on the retrace"]
    else: why = [f"Daily {direction.lower()} bias" + (", 4H agrees" if items["4H agrees"] else ""), f"1H: price in {zone} ({h1_pct:.0f}% of range), {poi_txt} tapped"]
    if grab: why.append(grab)
    why.append(notes["15m structure shift"] + (f", {trig}" if trig else ""))
    why.append(f"{len(agree)}/10 strategies agree")
    why.append(f"stop beyond the order block at {_px(stop)}; target {_px(target)} ({room/risk:.1f}R)" + (f", just before the untaken {liq_pool['name']} {_px(liq_pool['level'])}" if liq_pool else ""))
    if pullback: why.append("this trades the 1H move toward the target while the daily bias is still " + c['daily_bias'].lower() + " - take profit at the target, then look for the trade back in the daily direction")
    return {
        "symbol": symbol, "signal": True, "score": score, "bias": direction, "bias_4h": c["bias_4h"], "entry": entry,
        "stop_loss": stop, "take_profit": tp, "risk_reward": round(abs(tp - entry) / risk, 2), "premium_pct": h1_pct,
        "reason": f"{tag}{score}/10 SMC checklist: " + ", ".join(k for k, v in items.items() if v),
        "rationale": ". ".join(why) + ".", "confluence": ("PULLBACK | " if pullback else ("TREND | " if trend else "")) + " | ".join(k for k, v in items.items() if v),
        "details": {"checklist": dict(items), "notes": notes, "regular_mode": True, "poi": poi, "zone": zone, "pullback": pullback,
                    **common, "stop": stop, "target_liquidity": target, "room_r": round(room / risk, 2), "tap_index": tap,
                    "fvg_zone": ({"top": fvg["top"], "bottom": fvg["bottom"]} if fvg else None)},
        "mode": "regular", "structural": True, "mode_stage": "regular", "pullback": pullback, "trend": trend, "tp_is_target": bool(pullback or liq_pool or _fast), "fast": _fast, "tp_liquidity": (liq_pool or {}).get("name"),
        "factors": {**{n: (votes[n][0] == direction) for n in STRATEGY_NAMES}, "zone": zone, "zone_veto_blocked": False},
    }

# Fast 1:1 fallback (setups with too little room get a 1R target instead of being skipped). OFF by default: the real-engine backtest found it
# adds only ~10 trades in 8 months and they lost (20% win, -5.5R). Turn on for everyone with the env var FAST_TRADES_DEFAULT=on.
PULLBACK_MAX_R = float(os.getenv("PULLBACK_MAX_R", "4"))   # pullbacks: nearest target must be within this many R
FAST_TRADES_DEFAULT = os.getenv("FAST_TRADES_DEFAULT", "off").lower() == "on"
def min_rr_of(c): return c["min_rr"]


# ---- SCALP MODE ---------------------------------------------------------------------------------------------------
# The old scalp mode let any 2 of 10 loosely-related strategies vote, counted a Doji as a trigger in BOTH directions and
# sized stops from the account risk, not the chart. It is replaced by the SAME SMC engine as regular mode, run one
# timeframe set lower:  4H = bias (was Daily), 1H = agreement (was 4H), 15m = structure + order blocks (was 1H),
# 5m = tap / structure shift (was 15m).  Stops sit beyond the order block (never tighter than 1 x 15m ATR) and the same
# gates apply: bias, right side of the range, tapped order block, a structure shift.  London / New York sessions only.
_SCALP_FRAMES = {"1day": "4h", "4h": "1h", "1h": "15min", "15min": "5min"}
_SCALP_LABELS = {"Daily": "4H", "4H": "1H", "1H": "15m", "15m": "5m"}

class _ScalpFrames(dict):
    """historical-style mapping that re-labels timeframes one step down and fetches each one only when the engine asks."""
    def __init__(self, fetch): super().__init__(); self._fetch = fetch
    def __bool__(self): return True
    def __contains__(self, k): return k in _SCALP_FRAMES or k == "5min"
    def __getitem__(self, k):
        if k == "5min": return []                       # nothing below 5m: the 5m shift is the entry trigger
        return self._fetch(_SCALP_FRAMES[k]) or []

def _relabel(text):
    if not isinstance(text, str): return text
    return re.sub(r"Daily|4H|1H|15m", lambda m: _SCALP_LABELS[m.group(0)], text)

def _scalp_mode(symbol, user_settings, historical, as_of, w, cache, now, _out):
    crypto = symbol in ("BTCUSD", "ETHUSD", "SOLUSD", "BNBUSD", "XRPUSD", "ADAUSD", "DOGEUSD", "DOTUSD", "AVAXUSD", "LINKUSD", "MATICUSD", "LTCUSD")
    hr = now.hour + now.minute / 60.0
    if not crypto and not (7 <= hr < 20):
        return _out("Scalp mode only trades the London / New York sessions (07:00-20:00 UTC) - waiting", details={"waiting_for": "session"})
    if historical is not None:
        shifted = {k: historical.get(v, []) for k, v in _SCALP_FRAMES.items()}; shifted["5min"] = []
        fetch = lambda iv: historical.get(iv, [])
    else:
        fetch = lambda iv: get_values_cached(cache, symbol, iv, 200 if iv != "4h" else 120)[0]
        shifted = _ScalpFrames(fetch)
    f4, f1, f15 = fetch("4h"), fetch("1h"), fetch("15min")
    if not f15 or len(f15) < 60 or not f4 or len(f4) < 30:
        return _out("No scalp data (4H / 15m candles unavailable)" + (f" ({str((_TD.get('last_error') or ''))[:90]})" if _TD.get("last_error") else ""), details={"data_error": True})
    r = _regular_mode(symbol, user_settings, shifted, as_of, w, cache, now, f4[-120:], (f1 or [])[-200:], f15[-250:], _out, scalp=True)
    for k in ("reason", "rationale", "confluence"):
        if k in r: r[k] = _relabel(r[k])
    r["mode"] = "scalp"
    det = r.get("details") or {}
    if isinstance(det.get("checklist"), dict): det["checklist"] = {_relabel(k): v for k, v in det["checklist"].items()}
    if isinstance(det.get("heads_up"), dict) and "text" in det["heads_up"]: det["heads_up"]["text"] = _relabel(det["heads_up"]["text"])
    return r

def _regular_mode(symbol, user_settings, historical, as_of, w, cache, now, d1, h4, h1, _out, scalp=False):
    c = {"symbol": symbol, "user_settings": user_settings, "historical": historical, "cache": cache, "now": now,
         "d1": d1, "h4": h4, "h1": h1, "_out": _out,
         "rr": float(user_settings.get("rr_ratio", 2.0) or 2.0), "min_rr": float(user_settings.get("min_risk_reward", 1.5) or 1.5),
         "min_score": w.get("regular_min_score", 5), "scalp": scalp, "min_stop_atr": 1.0 if scalp else REGULAR_STOP_FLOOR_ATR,
         "require_fvg": bool(w.get("scalp_require_fvg", True) if scalp else w.get("require_fvg", True)),
         "fixed_tp": float(w.get("fixed_tp_r") or 0), "fast_trades": bool(user_settings.get("fast_trades", FAST_TRADES_DEFAULT))}
    if c["fixed_tp"]: c["min_rr"] = min(c["min_rr"], c["fixed_tp"])
    allow_pullback = bool(user_settings.get("pullback_trades", False))   # default OFF: 733 backtested pullback trades on 8 pairs lost -174R

    def wait(reason, bias="NEUTRAL", entry=0, pct=50, score=0, details=None):
        d = {"regular_mode": True}
        if details: d.update(details)
        return _out(reason, score=score, bias=bias, entry=entry, pct=pct, details=d, extra={"mode_stage": "regular"})

    daily_bias, daily_pct, _dc = get_htf_bias(symbol, cache, historical)
    aligned_4h, bias_4h = check_4h_alignment(symbol, daily_bias, cache, historical)
    if not d1 or len(d1) < 30:
        return _out("No daily data" + (f" ({str((_TD.get('last_error') or ''))[:90]})" if _TD.get("last_error") else ""), details={"data_error": True})
    if daily_bias not in ("BULLISH", "BEARISH"):
        return wait("No clear daily bias (no daily BOS/CHoCH yet) - regular mode only trades with the daily bias")
    direction = daily_bias
    h1_swings = find_swing_points(h1, lookback=SWING_1H)
    h1_events = detect_structure_events(h1, h1_swings)
    h1_range = compute_dealing_range(h1_swings, lookback_swings=12, candles=h1, raw_lookback=120)
    atr_h1 = atr(h1, 14)
    if not h1_range or not atr_h1: return wait("Not enough 1H structure yet", bias=direction)
    price = h1[-1]["close"]; h1_pct = fib_level(h1_range, price) * 100; zone = zone_of(h1_range, price)
    c.update(daily_bias=daily_bias, aligned_4h=aligned_4h, bias_4h=bias_4h, h1_swings=h1_swings, h1_events=h1_events,
             h1_range=h1_range, atr_h1=atr_h1, price=price, h1_pct=h1_pct, zone=zone)
    base_items = {k: False for k in REGULAR_CHECKLIST}; base_items["Daily bias"] = True
    base_items["4H agrees"] = aligned_4h
    base_items["1H structure agrees"] = bool(h1_events and h1_events[-1]["direction"] == direction)
    right_side = (zone == "discount") if direction == "BULLISH" else (zone == "premium")
    base_items["Right side of range"] = right_side
    pools = liquidity_pools(h1, h1_swings, d1)
    want_side = "sell" if direction == "BULLISH" else "buy"
    liq = untaken_liquidity(pools, price, want_side)
    liq_txt = (" Untaken liquidity on the way: " + ", ".join(_fmt_pool(p) for p in liq) + ".") if liq else ""
    dz = f"{'discount' if daily_pct < 50 else 'premium'} {daily_pct:.0f}% of the daily range"

    # ---- CONTINUATION: 1H price is in the right half -> look for the 1H order block entry ----
    if right_side:
        poi = best_poi(h1, h1_events, direction, h1_range, atr_h1, price)
        if poi:
            gap = (price - poi["high"]) if direction == "BULLISH" else (poi["low"] - price)
            poi_txt = f"{'Bull' if direction=='BULLISH' else 'Bear'} {poi.get('type','OB')} {_px(poi['low'])}-{_px(poi['high'])}"
            if gap > 1.5 * atr_h1:
                return wait(f"Daily {direction.lower()} (price in {dz}); 1H in {zone} - waiting for price to reach the 1H {poi_txt} ({gap/atr_h1:.1f} ATR away).{liq_txt}",
                            bias=direction, entry=price, pct=h1_pct, score=sum(base_items.values()), details={"poi": poi, "waiting_for": "poi", "liquidity": [_fmt_pool(p) for p in liq]})
            c["pools"] = pools
            return _entry_from_poi(c, direction, poi)

    # ---- TREND CONTINUATION: daily + 4H + 1H all agree and price is at the FAR end of the range (a steady trend that never retraces into
    #      premium/discount). Sell the retrace into a fresh 1H bearish block / breaker (buy for bullish), with the same tap + shift + FVG gates. ----
    if bool(user_settings.get("trend_trades", w.get("trend_cont", False))) and not right_side and aligned_4h and base_items["1H structure agrees"]:
        ext = h1_pct <= w.get("tc_ext_pct", 35) if direction == "BEARISH" else h1_pct >= 100 - w.get("tc_ext_pct", 35)
        if ext:
            tpoi = best_poi(h1, h1_events, direction, h1_range, atr_h1, price, zone_free=True)
            if tpoi:
                tgap = (price - tpoi["high"]) if direction == "BULLISH" else (tpoi["low"] - price)
                if tgap <= 1.5 * atr_h1:
                    c["pools"] = pools; c["tc_extra"] = w.get("tc_extra_score", 0)
                    tres = _entry_from_poi(c, direction, tpoi, trend=True)
                    if tres.get("signal"): return tres
                    tc_note = tres.get("reason")
                else: tc_note = None
            else: tc_note = None
        else: tc_note = None
    else: tc_note = None

    # ---- RETRACEMENT PHASE: daily bias intact, but the 1H is on the wrong side of its range (e.g. daily bullish, 1H in premium
    #      falling toward an untaken bullish order block). The bot knows WHERE it is heading and what liquidity is left to take. ----
    targets = htf_pois(direction, d1, h4, h1, price)
    tgt = targets[0] if targets else None
    if tgt:
        pips = abs(tgt["dist"]); tgt_txt = f"{tgt['tf']} {'Bull' if direction=='BULLISH' else 'Bear'} OB {_px(tgt['low'])}-{_px(tgt['high'])} ({abs(tgt['dist'])/atr_h1:.1f} ATR {'below' if direction=='BULLISH' else 'above'})"
        reason = (f"Daily {direction.lower()} (price in {dz}), but the 1H is in {zone} ({h1_pct:.0f}% of its range): price is retracing toward the {tgt_txt}"
                  f".{liq_txt} Waiting for the tap + a 15m shift {direction.lower()}.")
        det = {"phase": "retracement", "target_poi": tgt, "all_targets": targets, "liquidity": [_fmt_pool(p) for p in liq], "waiting_for": "retracement",
               "heads_up": {"key": f"{symbol}|retr|{direction}|{tgt['tf']}|{round(tgt['low'],5)}",
                            "text": f"{symbol}: daily bias is {direction.lower()}, but the 1H is retracing - price is heading toward the {tgt_txt}.{liq_txt}\nThe bot will only signal once price taps it and the 15m shifts {direction.lower()}."}}
        if abs(tgt["dist"]) > 4 * atr_h1: det.pop("heads_up", None)     # a zone that is 4+ ATR away is not "forming" yet - no heads-up for it
    else:
        reason = f"Daily {direction.lower()} (price in {dz}), 1H in {zone} ({h1_pct:.0f}% of range) and no unmitigated {direction.lower()} order block to trade from yet - waiting"
        det = {"phase": "retracement", "waiting_for": "poi"}
    if allow_pullback:
        counter = _opp(direction)
        ptarget = list(targets) + [{"tf": "liquidity", "low": lp["level"], "high": lp["level"], "dist": abs(price - lp["level"]), "kind": "liq", "name": lp["name"]} for lp in liq]
        ptarget = ptarget or None
        c_right = (zone == "premium") if counter == "BEARISH" else (zone == "discount")
        if ptarget and c_right:
            cands = []
            cpoi = find_h1_poi(h1, h1_events, counter, h1_range, atr_h1, price)
            if cpoi: cands.append({**cpoi, "type": "OB"})
            cmb = find_mitigation_block(h1, h1_events, counter, h1_range, atr_h1, price)
            if cmb: cands.append(cmb)
            sp = find_grab(h1, h1_swings, counter, d1)
            if sp and (sp["high"] - sp["low"]) <= 3.0 * atr_h1: cands.append(sp)
            for cp in cands:
                cgap = (price - cp["high"]) if counter == "BULLISH" else (cp["low"] - price)
                if cp.get("kind") != "sweep" and cgap > 1.5 * atr_h1: continue
                res = _entry_from_poi(c, counter, cp, pullback_target=ptarget)
                if res.get("signal"): return res
                det["pullback_status"] = res.get("reason"); reason += f" Pullback {counter.lower()} check: {res.get('reason')}"
                if (res.get("details") or {}).get("heads_up") and "heads_up" not in det: det["heads_up"] = res["details"]["heads_up"]
                break
    if tc_note: reason += f" Trend-continuation check: {tc_note}"
    return wait(reason, bias=direction, entry=price, pct=h1_pct, score=sum(base_items.values()), details=det)

def market_map(symbol, historical=None):
    """Everything the bot 'sees' on one symbol: daily bias, where price sits on D1/4H/1H ranges, unmitigated order
    blocks on every timeframe (both directions), untaken liquidity above and below, and the current phase."""
    cache = {}
    d1 = get_values_cached(cache, symbol, "1day", 100, historical)[0] or []
    h4 = get_values_cached(cache, symbol, "4h", 100, historical)[0] or []
    h1 = get_values_cached(cache, symbol, "1h", 250, historical)[0] or []
    if len(h1) < 30 or len(d1) < 30: return {"symbol": symbol, "error": "not enough candle data (check the Twelve Data key)"}
    price = h1[-1]["close"]
    daily_bias, daily_pct, _ = get_htf_bias(symbol, cache, historical)
    _al, bias_4h = check_4h_alignment(symbol, daily_bias, cache, historical)
    sw = find_swing_points(h1, SWING_1H); ev = detect_structure_events(h1, sw)
    rng = compute_dealing_range(sw, 12, h1, 120); atr_h1 = atr(h1, 14)
    h1_pct = fib_level(rng, price) * 100 if rng else 50
    tf_zone = {}
    for name, cand in (("Daily", d1), ("4H", h4), ("1H", h1)):
        if not cand: continue
        s2 = find_swing_points(cand, 2 if name == "Daily" else (3 if name == "4H" else SWING_1H))
        r2 = compute_dealing_range(s2, 12, cand, 60 if name != "1H" else 120)
        if r2: tf_zone[name] = {"pct": round(fib_level(r2, price) * 100), "zone": zone_of(r2, price), "high": r2["high"], "low": r2["low"]}
    pools = liquidity_pools(h1, sw, d1)
    return {"symbol": symbol, "price": price, "daily_bias": daily_bias, "bias_4h": bias_4h, "atr_h1": atr_h1,
            "zones": tf_zone, "last_1h_break": (f"{ev[-1]['kind']} {ev[-1]['direction'].lower()} @ {_px(ev[-1]['level'])}" if ev else None),
            "bull_obs": htf_pois("BULLISH", d1, h4, h1, price), "bear_obs": htf_pois("BEARISH", d1, h4, h1, price),
            "liquidity_below": untaken_liquidity(pools, price, "sell", 6), "liquidity_above": untaken_liquidity(pools, price, "buy", 6),
            "taken_recently": [p for p in pools if p["taken"] and p["name"] in ("previous-day high", "previous-day low", "5-day high", "5-day low")]}


# ================= ORCHESTRATION =================
def full_multi_tf_analysis(symbol, user_settings=None, historical=None, as_of=None, weights=None):
    """historical: optional dict {"1day":[...], "4h":[...], "1h":[...], "5min":[...]}
    of pre-fetched candles, used by the backtester instead of live API calls -
    this is the SAME function the live bot calls, so backtest and live never
    diverge. as_of: the datetime a backtest is simulating as "now".
    weights: optional overrides of DEFAULT_WEIGHTS (per-strategy vote
    multipliers, min_score, max_opposing, zone_veto)."""
    _TXT.symbol = symbol
    if user_settings is None: user_settings = {"trade_news": True, "trading_mode": "regular", "currency": "ZAR"}
    mode = user_settings.get("trading_mode", "regular")
    min_rr = user_settings.get("min_risk_reward", 1.5)
    cache = {}
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    now = as_of or datetime.utcnow()

    def _out(reason, score=0, bias="NEUTRAL", entry=0, pct=50, details=None, extra=None):
        base = {"symbol": symbol, "signal": False, "score": score, "bias": bias, "bias_4h": "NEUTRAL",
                "entry": entry, "premium_pct": pct, "reason": reason, "rationale": reason,
                "confluence": reason, "details": details or {}, "mode": mode}
        if extra: base.update(extra)
        return base

    is_open, closed_reason = is_market_open(symbol, as_of)
    if not is_open:
        return _out(closed_reason, details={"market_closed": True})
    blocked, news_reason = is_news_time(symbol, user_settings)
    if blocked:
        return _out(news_reason, details={"news_blocked": True})

    if mode == "scalp":   # scalp = the SMC engine one timeframe set lower (see _scalp_mode)
        return _scalp_mode(symbol, user_settings, historical, as_of, w, cache, now, _out)
    d1, _e = get_values_cached(cache, symbol, "1day", 100, historical)
    h4, _e = get_values_cached(cache, symbol, "4h", 100, historical)
    h1, _e = get_values_cached(cache, symbol, "1h", 250, historical)
    d1, h4 = d1 or [], h4 or []
    if not h1 or len(h1) < 30:
        return _out("No H1 data" + (f" ({str((_e or {}).get('message', ''))[:90]})" if _e else ""), details={"data_error": True})
    if mode != "scalp":   # regular (SMC) mode: daily bias -> 1H SMC -> 15m/5m entry (fetches 15m/5m only when price is at the 1H order block)
        return _regular_mode(symbol, user_settings, historical, as_of, w, cache, now, d1, h4, h1, _out)
    m5, _e = get_values_cached(cache, symbol, "5min", 100, historical)
    # existing helpers, reused as-is (same cache keys as the fetches above -> no extra API calls)
    daily_bias, _daily_pct, _dc = get_htf_bias(symbol, cache, historical)
    aligned_4h, bias_4h = check_4h_alignment(symbol, daily_bias, cache, historical)
    m5 = m5 or []
    price = m5[-1]["close"] if m5 else h1[-1]["close"]

    # ---- shared structure / context, computed once and handed to every strategy ----
    h1_swings = find_swing_points(h1, lookback=2)
    h1_events = detect_structure_events(h1, h1_swings)
    h1_range = compute_dealing_range(h1_swings, lookback_swings=8, candles=h1)
    h4_swings = find_swing_points(h4, lookback=2) if h4 else []
    h4_range = compute_dealing_range(h4_swings, lookback_swings=8, candles=h4) if h4 else None
    h1_liq = find_liquidity_zones(h1_swings, tolerance_pct=0.0008)
    h4_liq = find_liquidity_zones(h4_swings, tolerance_pct=0.0012) if h4 else []
    m5_swings = find_swing_points(m5, lookback=2) if m5 else []
    m5_events = detect_structure_events(m5, m5_swings) if m5 else []
    m5_liq = find_liquidity_zones(m5_swings, tolerance_pct=0.001) if m5 else []
    h1_patterns, _p1 = detect_candle(h1)
    m5_patterns, _p2 = detect_candle(m5) if m5 else ([], 0)
    atr_h1 = atr(h1, 14); atr_m5 = atr(m5, 14) if m5 else None
    h1_zone = zone_of(h1_range, price)
    h1_pct = fib_level(h1_range, price) * 100 if h1_range else 50

    x = {
        "symbol": symbol, "now": now, "price": price,
        "d1": d1, "h4": h4, "h1": h1, "m5": m5,
        "daily_bias": daily_bias, "bias_4h": bias_4h, "aligned_4h": aligned_4h,
        "atr_h1": atr_h1, "atr_m5": atr_m5,
        "rsi_h1": rsi(h1, 14), "adx_h1": adx(h1, 14),
        "h1_swings": h1_swings, "h1_events": h1_events, "h1_range": h1_range, "h1_liq": h1_liq,
        "h4_range": h4_range, "h4_liq": h4_liq,
        "m5_swings": m5_swings, "m5_events": m5_events, "m5_liq": m5_liq,
        "h1_sweep": check_sweep(h1_liq, h1, lookback_bars=20),
        "m5_sweep": check_sweep(m5_liq, m5, lookback_bars=30) if m5 else None,
        "h1_patterns": h1_patterns, "m5_patterns": m5_patterns,
        "profile": volume_profile(h1[-100:]),
    }

    # ---- every strategy votes independently ----
    votes, errors = {}, {}
    for name, fn in STRATEGY_FUNCS:
        try: votes[name] = fn(x)
        except Exception as e:
            votes[name] = (None, ""); errors[name] = f"{type(e).__name__}: {e}"

    bull = [n for n in STRATEGY_NAMES if votes[n][0] == "BULLISH"]
    bear = [n for n in STRATEGY_NAMES if votes[n][0] == "BEARISH"]
    bs = sum(w.get(n, 1.0) for n in bull); rs = sum(w.get(n, 1.0) for n in bear)
    if bs > rs:   direction, agree, score, opposing = "BULLISH", bull, bs, len(bear)
    elif rs > bs: direction, agree, score, opposing = "BEARISH", bear, rs, len(bull)
    else:         direction, agree, score, opposing = None, [], max(bs, rs), len(bull)
    score_disp = _fmt_score(score)

    # ---- the safety veto: don't buy the premium / sell the discount ----
    # (unless a zone-appropriate order block/fresh zone backs the trade -
    # SMC and Supply&Demand only vote when they have one)
    veto = False
    if w["zone_veto"] and direction and h1_range:
        backed = any(n in agree for n in ("SMC", "Supply&Demand"))
        if direction == "BULLISH" and h1_zone == "premium" and not backed: veto = True
        if direction == "BEARISH" and h1_zone == "discount" and not backed: veto = True

    m5_trigger = (bool(m5_patterns) and
                  ((direction == "BULLISH" and any(p in m5_patterns for p in ("Bull Engulf", "Hammer", "Doji"))) or
                   (direction == "BEARISH" and any(p in m5_patterns for p in ("Bear Engulf", "Hang Man", "Doji")))))

    is_signal = False
    if direction is None:
        reason = "No strategy alignment" if score == 0 else f"Conflict: {len(bull)} bullish vs {len(bear)} bearish strategies"
    elif score < w["min_score"]:
        reason = f"{score_disp}/10 strategies aligned {direction} - need {w['min_score']}+"
    elif opposing > w["max_opposing"]:
        reason = f"{score_disp}/10 aligned {direction} but {opposing} strategies vote the other way"
    elif veto:
        reason = f"{score_disp}/10 {direction} but price in {h1_zone} ({h1_pct:.0f}%) with no zone-backed order block - refusing to chase"
    elif mode == "scalp" and not m5_trigger:
        reason = f"{score_disp}/10 aligned {direction}; scalp mode waiting for an M5 trigger candle"
    else:
        is_signal = True
        reason = f"{score_disp}/10 strategies aligned {direction}: {', '.join(agree)}"

    entry = price
    stop_loss = take_profit = risk_reward = None
    if is_signal and entry:
        ref_atr = atr_m5 if (mode == "scalp" and atr_m5) else atr_h1
        if ref_atr:
            buffer = ref_atr * 1.2
            rec_high = h1_range["high"] if h1_range else max(c["high"] for c in h1[-21:-1])
            rec_low = h1_range["low"] if h1_range else min(c["low"] for c in h1[-21:-1])
            if direction == "BULLISH":
                stop_loss = min(entry - buffer, min(rec_low, h1[-1]["low"]) - buffer * 0.25)
                risk = entry - stop_loss; take_profit = entry + risk * min_rr
            else:
                stop_loss = max(entry + buffer, max(rec_high, h1[-1]["high"]) + buffer * 0.25)
                risk = stop_loss - entry; take_profit = entry - risk * min_rr
            risk_reward = min_rr
            if risk <= 0:
                stop_loss = take_profit = risk_reward = None
                is_signal = False; reason = "Rejected: invalid SL distance"

    aligned_notes = [(n, votes[n][1]) for n in agree]
    rationale = build_confluence_rationale(direction, score, aligned_notes) if direction else reason
    bias = direction or "NEUTRAL"

    return {
        "symbol": symbol, "signal": is_signal, "score": score_disp, "bias": bias,
        "bias_4h": bias_4h, "entry": entry, "stop_loss": stop_loss, "take_profit": take_profit,
        "risk_reward": risk_reward, "premium_pct": h1_pct, "reason": reason, "rationale": rationale,
        "confluence": " | ".join(agree) if agree else "No confluence",
        "details": {
            "votes": {n: votes[n][0] for n in STRATEGY_NAMES},
            "notes": {n: votes[n][1] for n in STRATEGY_NAMES if votes[n][0]},
            "opposing": opposing, "zone": h1_zone, "zone_veto_blocked": veto,
            "rsi_h1": round(x["rsi_h1"], 1), "adx_h1": round(x["adx_h1"], 1) if x["adx_h1"] is not None else None,
            "candles": h1_patterns + m5_patterns, "strategy_errors": errors,
        },
        "mode": mode,
        # per-strategy flags (True = this strategy voted WITH the signal direction),
        # for the backtest analyzer to read reliably.
        "factors": {**{n: (votes[n][0] == direction and direction is not None) for n in STRATEGY_NAMES},
                    "zone": h1_zone, "zone_veto_blocked": veto},
    }
