"""
AGENT 45 - the fast scalping mode of Agent 35 PRO (one site, two modes).

What is shared with Agent 35: the login and the user's linked Telegram chat (so signals reach the same person).
Everything else is separate: its own account settings (balance, risk %, pairs, daily cap), its own signals, its own
tracking, its own journal and its own cron job (/cron/a45-scan, every minute).

Strategy ("pullback-and-go", ported 1:1 from the standalone agent45_bot.py, pure python so no pandas is needed):
  * 5m bias   : EMA20 vs EMA50 on CLOSED 5m candles.
  * 1m setup  : EMA9 vs EMA21 trend, price pulled back to EMA21 in the last few candles, then a strong candle closes back
                through EMA9 and breaks the previous candle's extreme.
  * Filters   : RSI band, ATR-sized stop, trading cost must be small vs. the risk, high-impact news blackout,
                daily loss limit and loss-streak pause (shared by all users, because the signal is the same for everyone).
  * Exit      : fixed SL / TP (1.5R) or a time exit (15 bars). Signals only - the bot never places orders.
Data: the same Twelve Data feed and the same pairs as Agent 35 (1-minute candles), within a share of its credit budget.
"""
import os, json, time, html as _html
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import requests
try:
    import smc_tags as _TAGS
except Exception:      # the test tag is optional: no file = no tag, nothing else changes
    _TAGS = None
try: import trade_mgmt as tm          # the same break-even / profit-lock rules Agent 35's Smooth mode uses
except Exception: tm = None

UTC = timezone.utc
TF = "1m"; TFM = 1; BIAS_MIN = 5
WARMUP = 600

CRYPTO = ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOG", "DOT", "AVA", "LIN", "MAT", "LTC")
METALS_ENERGY = ("XAU", "XAG", "XTI", "XBR")
INDICES = ("US30", "NAS100", "SPX500", "GER40", "UK100", "FRA40", "ESP35", "ITA40", "JPN225", "AUS200")
SYMBOLS = []; SYM = {}
_EST_SPREAD = None; _GET_VALUES = None; _BUDGET = None
LOCKED = os.getenv("A45_LOCKED", "off").lower() == "on"      # Agent 45 is in its live test period (December): users opt in from the Agent 45 Settings page. Set A45_LOCKED=on on Render to lock it again
A45_MAX_SYMBOLS_PER_USER = int(os.getenv("A45_MAX_SYMBOLS_PER_USER", "4"))
A45_MIN_SHARE = float(os.getenv("A45_MIN_SHARE", "0.5"))      # share of the Twelve Data per-minute budget Agent 45 may use
A45_DAILY_SHARE = float(os.getenv("A45_DAILY_SHARE", "0.65"))  # share of the daily credits Agent 45 may use (the rest stays for Agent 35)


def _contract_size(n):
    if n.startswith("XAU"): return 100.0
    if n.startswith("XAG"): return 5000.0
    if n[:3] in ("XTI", "XBR"): return 1000.0
    if n in INDICES or n[:3] in CRYPTO: return 1.0
    return 100000.0


def configure(all_symbols, get_values, est_spread, budget_status):
    """Called once by app.py: Agent 45 trades the SAME pairs as Agent 35 and reads candles from the SAME Twelve Data feed (1-minute)."""
    global SYMBOLS, SYM, _EST_SPREAD, _GET_VALUES, _BUDGET
    SYMBOLS = [{"name": n, "feed": "td", "contract_size": _contract_size(n), "label": n} for n in all_symbols]
    SYM.clear(); SYM.update({x["name"]: x for x in SYMBOLS})
    _EST_SPREAD, _GET_VALUES, _BUDGET = est_spread, get_values, budget_status


MAJORS = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD", "NZDUSD")


def cost_pct_for(name, price):
    """Round-trip cost (spread + fees) in % of price, using the same assumptions as the original Agent 45 script:
    EURUSD 0.006%, gold 0.02%, crypto 0.08%. Other pairs scale from those (majors ~0.7 pip, other forex ~1.5 pips)."""
    if not price: return 0.0
    if name.startswith("XAU"): return 0.012
    if name.startswith("XAG"): return 0.04
    if name[:3] in ("XTI", "XBR"): return 0.04
    if name[:3] in CRYPTO: return 0.08
    if name in INDICES: return 0.01
    pip = 0.01 if name.endswith("JPY") else 0.0001
    pips = 0.7 if name in MAJORS else 1.5
    return pips * pip / price * 100.0


def _engine_holidays():
    try:
        import smc_trading_engine_v24 as _e; return _e.MARKET_HOLIDAYS
    except Exception: return {"12-25", "01-01"}


def market_open(name, now):
    if name[:3] in CRYPTO: return True
    d = datetime.fromtimestamp(now, UTC); wd = d.weekday(); h = d.hour + d.minute / 60.0
    if d.strftime("%m-%d") in _engine_holidays(): return False          # public holiday: no scalps on forex/gold/indices (crypto still trades)
    if wd == 5 or (wd == 4 and h >= 22) or (wd == 6 and h < 22): return False
    return True


P = dict(ema_fast=9, ema_slow=21, htf_fast=20, htf_slow=50, atr_len=14, rsi_len=14, pullback_atr=0.35, pullback_lookback=4,
         min_body_atr=0.35, rsi_long_min=45, rsi_long_max=72, rsi_short_min=28, rsi_short_max=55, swing_bars=4,
         sl_buffer_atr=0.15, min_risk_atr=1.5, max_risk_atr=3.0, rr=3.0, max_hold_bars=60, cooldown_bars=5,
         min_rvol=0.0, rvol_len=20, max_cost_frac=0.05)   # tuned on 3 months of real gold M1 data: only scalps where the spread is <=5% of the stop, wider stop, 3R target
RISK = dict(max_daily_loss_r=3.0, max_consecutive_losses=3, pause_minutes=30)
NEWS = dict(enabled=True, blackout_minutes=10, crypto_too=True)
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
SIGNAL_VALID_MIN = 3
MAX_JOURNAL = 4000

SESSION_HOURS_UTC = {"Asia": (0, 9), "London": (8, 17), "New York": (13, 22)}     # identical to Agent 35
ALL_SESSIONS = list(SESSION_HOURS_UTC)
# smooth (move-to-breakeven / lock profit) is OFF by default: on 3 months of gold M1 it cut the scalp edge from +11.1R to +3.9R (81 vs 86 trades); users can still switch it on
SIGNAL_HOOK = None   # set by app.py: called after each delivered signal so Auto-Trade can place it
DEFAULT_SETTINGS = {"enabled": False, "balance": 1000.0, "risk_pct": 1.0, "symbols": ["XAUUSD", "USDJPY"], "max_per_day": 20, "sessions": list(ALL_SESSIONS), "smooth": False, "wave_test": True}


def session_ok(us, now):
    hr = datetime.fromtimestamp(now, UTC).hour
    chosen = us.get("sessions") or ALL_SESSIONS
    return any(SESSION_HOURS_UTC[x][0] <= hr < SESSION_HOURS_UTC[x][1] for x in chosen if x in SESSION_HOURS_UTC)


# ═════════════════════════════ INDICATORS (pure python, same maths as pandas ewm(adjust=False)) ═════════════════════════════
def ema(vals, n):
    a = 2.0 / (n + 1); out = []; y = None
    for x in vals:
        y = x if y is None else a * x + (1 - a) * y
        out.append(y)
    return out


def _ewm_from(vals, alpha, start):
    """ewm(adjust=False) where the series only begins at index `start` (earlier values are NaN)."""
    out = [None] * len(vals); y = None
    for i in range(start, len(vals)):
        y = vals[i] if y is None else alpha * vals[i] + (1 - alpha) * y
        out[i] = y
    return out


def rsi(close, n=14):
    N = len(close)
    up = [0.0] * N; dn = [0.0] * N
    for i in range(1, N):
        d = close[i] - close[i - 1]; up[i] = max(d, 0.0); dn[i] = max(-d, 0.0)
    ua = _ewm_from(up, 1.0 / n, 1); da = _ewm_from(dn, 1.0 / n, 1)
    out = [50.0] * N
    for i in range(1, N):
        if da[i] == 0: out[i] = 100.0 if ua[i] > 0 else 50.0
        else: out[i] = 100 - 100 / (1 + ua[i] / da[i])
    return out


def atr(h, l, c, n=14):
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    return _ewm_from(tr, 1.0 / n, 0)


def htf_bias(ts, closes, p):
    """+1 / -1 / 0 per candle from the higher timeframe, using only COMPLETED higher candles."""
    step = BIAS_MIN * 60
    keys, cl = [], []
    for t, c in zip(ts, closes):
        k = int(t // step) * step
        if not keys or keys[-1] != k: keys.append(k); cl.append(c)
        else: cl[-1] = c
    f, s = ema(cl, p["htf_fast"]), ema(cl, p["htf_slow"])
    b = [1 if (f[i] > s[i] and cl[i] > s[i]) else (-1 if (f[i] < s[i] and cl[i] < s[i]) else 0) for i in range(len(cl))]
    ends = [k + step for k in keys]
    out = []; j = -1
    for t in ts:
        while j + 1 < len(ends) and ends[j + 1] <= t: j += 1
        out.append(b[j] if j >= 0 else 0)
    return out


def analyze(candles, cost_pct, p=None, only_last=True, bias_override=None):
    """candles: list of (t_epoch_s, open, high, low, close, volume), oldest first, closed candles only.
    Returns one dict per candle (or just the last): side (+1 buy, -1 sell, 0 none), entry, sl, tp, risk."""
    p = p or P
    N = len(candles)
    if N < 60: return [] if not only_last else None
    ts = [x[0] for x in candles]; o = [x[1] for x in candles]; h = [x[2] for x in candles]
    l = [x[3] for x in candles]; c = [x[4] for x in candles]; v = [x[5] for x in candles]
    ef, es = ema(c, p["ema_fast"]), ema(c, p["ema_slow"])
    a, r = atr(h, l, c, p["atr_len"]), rsi(c, p["rsi_len"])
    bias = htf_bias(ts, c, p)
    if bias_override in (1, -1): bias = [bias_override] * N        # wave test: pretend the 5-minute bias points the other way
    lb, sb = p["pullback_lookback"], p["swing_bars"]
    tl = [1 if l[i] <= es[i] + p["pullback_atr"] * a[i] else 0 for i in range(N)]
    ts_ = [1 if h[i] >= es[i] - p["pullback_atr"] * a[i] else 0 for i in range(N)]
    rows = []
    rng = [N - 1] if only_last else range(N)
    for i in rng:
        row = {"side": 0, "entry": c[i], "sl": None, "tp": None, "risk": None, "atr": a[i], "time": ts[i]}
        if i >= max(lb, sb, 1) and i >= lb - 1:
            body = abs(c[i] - o[i])
            rv_ok = True
            if p["min_rvol"] > 0:
                if i + 1 < p["rvol_len"]: rv_ok = False
                else:
                    avg = sum(v[i - p["rvol_len"] + 1:i + 1]) / p["rvol_len"]
                    rv_ok = avg > 0 and v[i] / avg >= p["min_rvol"]
            touch_l = max(tl[i - lb + 1:i + 1]) > 0 if i >= lb - 1 else False
            touch_s = max(ts_[i - lb + 1:i + 1]) > 0 if i >= lb - 1 else False
            cost = c[i] * cost_pct / 100.0
            min_r, max_r = p["min_risk_atr"] * a[i], p["max_risk_atr"] * a[i]
            if i >= sb - 1:
                lo_sw = min(l[i - sb + 1:i + 1]); hi_sw = max(h[i - sb + 1:i + 1])
                sl_l = min(lo_sw - p["sl_buffer_atr"] * a[i], c[i] - min_r)
                sl_s = max(hi_sw + p["sl_buffer_atr"] * a[i], c[i] + min_r)
                risk_l, risk_s = c[i] - sl_l, sl_s - c[i]
                long_ok = (bias[i] > 0 and ef[i] > es[i] and touch_l and c[i] > o[i] and c[i] > ef[i]
                           and body >= p["min_body_atr"] * a[i] and c[i] > h[i - 1]
                           and p["rsi_long_min"] <= r[i] <= p["rsi_long_max"] and rv_ok
                           and risk_l <= max_r and cost <= p["max_cost_frac"] * risk_l)
                short_ok = (bias[i] < 0 and ef[i] < es[i] and touch_s and c[i] < o[i] and c[i] < ef[i]
                            and body >= p["min_body_atr"] * a[i] and c[i] < l[i - 1]
                            and p["rsi_short_min"] <= r[i] <= p["rsi_short_max"] and rv_ok
                            and risk_s <= max_r and cost <= p["max_cost_frac"] * risk_s)
                if long_ok:
                    row.update(side=1, sl=sl_l, risk=risk_l, tp=c[i] + p["rr"] * risk_l)
                elif short_ok:
                    row.update(side=-1, sl=sl_s, risk=risk_s, tp=c[i] - p["rr"] * risk_s)
        rows.append(row)
    return rows[-1] if only_last else rows


def explain(candles, cost_pct, p=None):
    """Plain-language state of the LAST closed candle for the All Signals page: which check is the first one stopping a scalp."""
    p = p or P
    N = len(candles)
    if N < 60: return {"side": 0, "reason": "Not enough candles yet", "bias": 0, "trend": 0, "rsi": None, "cost_frac": None, "price": candles[-1][4] if N else None}
    o = [x[1] for x in candles]; h = [x[2] for x in candles]; l = [x[3] for x in candles]; c = [x[4] for x in candles]; ts = [x[0] for x in candles]
    ef, es = ema(c, p["ema_fast"]), ema(c, p["ema_slow"]); a, r = atr(h, l, c, p["atr_len"]), rsi(c, p["rsi_len"]); bias = htf_bias(ts, c, p)
    i = N - 1; lb = p["pullback_lookback"]; sb = p["swing_bars"]
    b = bias[i]; trend = 1 if ef[i] > es[i] else -1
    row = analyze(candles, cost_pct, p)
    out = {"side": 0, "bias": b, "trend": trend, "rsi": r[i], "price": c[i], "cost_frac": None, "reason": ""}
    side = b if b else 0
    if row and row["side"]:
        out.update(side=row["side"], reason="Setup ready - scalp signal fires on this candle", cost_frac=(c[i] * cost_pct / 100.0) / row["risk"]); return out
    if b == 0: out["reason"] = "5-minute trend is flat or mixed - waiting for a clear direction"; return out
    if trend != b: out["reason"] = "1-minute trend does not agree with the 5-minute trend yet"; return out
    touched = any((l[j] <= es[j] + p["pullback_atr"] * a[j]) if b > 0 else (h[j] >= es[j] - p["pullback_atr"] * a[j]) for j in range(i - lb + 1, i + 1))
    if not touched: out["reason"] = "Trend is clear but price has not pulled back to the average yet"; return out
    body = abs(c[i] - o[i])
    strong = (c[i] > o[i] and c[i] > ef[i] and c[i] > h[i - 1]) if b > 0 else (c[i] < o[i] and c[i] < ef[i] and c[i] < l[i - 1])
    if not strong or body < p["min_body_atr"] * a[i]: out["reason"] = "Pulled back - waiting for a strong candle back in the trend direction"; return out
    lo_r, hi_r = (p["rsi_long_min"], p["rsi_long_max"]) if b > 0 else (p["rsi_short_min"], p["rsi_short_max"])
    if not (lo_r <= r[i] <= hi_r): out["reason"] = f"Momentum (RSI {r[i]:.0f}) is outside the safe band {lo_r}-{hi_r}"; return out
    lo_sw = min(l[i - sb + 1:i + 1]); hi_sw = max(h[i - sb + 1:i + 1])
    risk = max(c[i] - (lo_sw - p["sl_buffer_atr"] * a[i]), p["min_risk_atr"] * a[i]) if b > 0 else max((hi_sw + p["sl_buffer_atr"] * a[i]) - c[i], p["min_risk_atr"] * a[i])
    out["cost_frac"] = (c[i] * cost_pct / 100.0) / risk if risk else None
    if risk > p["max_risk_atr"] * a[i]: out["reason"] = "Stop would be too wide for a scalp - skipped"; return out
    if out["cost_frac"] is not None and out["cost_frac"] > p["max_cost_frac"]: out["reason"] = f"Costs too high: spread would eat {out['cost_frac']*100:.0f}% of the stop (max {p['max_cost_frac']*100:.0f}%)"; return out
    out["reason"] = "Waiting for the next candle"; return out


def valid_fill(side, fill, sl, tp):
    return (sl < fill < tp) if side == 1 else (tp < fill < sl)


def check_exit(side, sl, tp, high, low, close, bars_held, max_hold):
    """(price, reason) or None. If SL and TP are both inside one candle, SL is assumed first."""
    hit_sl = low <= sl if side == 1 else high >= sl
    hit_tp = high >= tp if side == 1 else low <= tp
    if hit_sl: return sl, "SL"
    if hit_tp: return tp, "TP"
    if bars_held >= max_hold: return close, "TIME"
    return None


def calc_r(side, fill, exit_px, sl, cost_pct):
    risk = abs(fill - sl)
    if risk <= 0: return 0.0
    return (exit_px - fill) * side / risk - (fill * cost_pct / 100.0) / risk


# ═════════════════════════════ RISK GUARD (shared: the signal is the same for every user) ═════════════════════════════
class RiskGuard:
    def __init__(self, d=None):
        d = d or {}
        self.day = d.get("day"); self.day_r = d.get("day_r", 0.0); self.consec = d.get("consec", 0); self.pause_until = d.get("pause_until", 0.0)

    def to_dict(self):
        return {"day": self.day, "day_r": self.day_r, "consec": self.consec, "pause_until": self.pause_until}

    def _roll(self, ts):
        d = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        if d != self.day: self.day, self.day_r = d, 0.0

    def allow(self, ts):
        self._roll(ts)
        if self.day_r <= -RISK["max_daily_loss_r"]: return False
        return ts >= self.pause_until

    def record(self, ts, r):
        self._roll(ts)
        self.day_r += r
        self.consec = self.consec + 1 if r < 0 else 0
        if self.consec >= RISK["max_consecutive_losses"]:
            self.pause_until = ts + RISK["pause_minutes"] * 60; self.consec = 0


# ═════════════════════════════ DATA FEEDS ═════════════════════════════
def _get(url, params=None, headers=None, tries=2, timeout=12):
    last = None
    for k in range(tries):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code == 200: return resp.json()
            last = f"HTTP {resp.status_code}"
            if resp.status_code in (418, 429): time.sleep(1.5 * (k + 1)); continue
            break
        except requests.RequestException as e:
            last = str(e)[:120]; time.sleep(0.5)
    raise RuntimeError(last or "request failed")


def fetch_td(sc, limit=WARMUP):
    """1-minute candles from Twelve Data (via Agent 35's budget-guarded request). The still-forming candle is dropped."""
    if _GET_VALUES is None: raise RuntimeError("data feed not configured")
    cands, err = _GET_VALUES(sc["name"], "1min", limit)
    if not cands: raise RuntimeError(str((err or {}).get("message", "no data"))[:140])
    now = time.time(); out = []
    for c in cands:
        try: t = int(datetime.strptime(c["time"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp())
        except Exception: continue
        if t + 60 > now: continue
        out.append((t, c["open"], c["high"], c["low"], c["close"], c.get("volume", 0.0)))
    return out


def fetch_candles(sc):
    return fetch_td(sc)


# ═════════════════════════════ NEWS FILTER ═════════════════════════════
def refresh_news(st, now):
    n = st.setdefault("news", {"fetched": 0, "events": []})
    if not NEWS["enabled"] or now - n.get("fetched", 0) < 3 * 3600: return
    n["fetched"] = now
    try:
        raw = _get(NEWS_URL, headers={"User-Agent": "Mozilla/5.0"})
        ev = []
        for e in raw:
            if e.get("impact") == "High" and e.get("date"):
                ev.append([datetime.fromisoformat(e["date"]).timestamp(), e.get("country", ""), e.get("title", "")])
        n["events"] = ev
    except Exception as e:
        st["news_error"] = str(e)[:100]


def news_blocked(st, sc, now):
    if not NEWS["enabled"]: return None
    n = sc["name"]
    if len(n) == 6 and n[:3] not in METALS_ENERGY and n[:3] not in CRYPTO: ccy = {n[:3], n[3:]}
    else: ccy = {"USD"} if NEWS["crypto_too"] else set()
    for when, country, title in (st.get("news") or {}).get("events", []):
        if country in ccy and abs(now - when) <= NEWS["blackout_minutes"] * 60: return f"{country} {title}"
    return None


# ═════════════════════════════ POST-NEWS STUDY (records only, never sends a signal) ═════════════════════════════
SHADOW = dict(wait_bars=3, spike_atr=4.0, hold=30, resolve_after_min=45, max_age_min=170, keep_rows=300)


def _ccy_for(n):
    if len(n) == 6 and n[:3] not in METALS_ENERGY and n[:3] not in CRYPTO: return {n[:3], n[3:]}
    return {"USD"}


def shadow_news(st, n, cs, now, cost_pct):
    """After a high-impact release has had time to play out, replay three simple post-news trades on the 1-minute candles and add the
    results to a running tally: CONTINUE (trade the spike), FADE (trade against it), PULLBACK (re-enter the spike direction after a 40% retrace).
    Nothing is sent to anyone. It exists so we can see from real releases whether any of them earns money before one is ever offered."""
    sh = st.setdefault("nshadow", {"done": [], "rows": [], "tot": {}})
    ccy = _ccy_for(n); P0 = SHADOW
    ts = [c[0] for c in cs]
    for when, country, title in (st.get("news") or {}).get("events", []):
        key = f"{n}|{int(when)}"
        age = (now - when) / 60.0
        if country not in ccy or key in sh["done"] or age < P0["resolve_after_min"] or age > P0["max_age_min"]: continue
        sh["done"].append(key); del sh["done"][:-400]
        i0 = next((i for i, t in enumerate(ts) if t >= when), None)
        if i0 is None or i0 < 20 or i0 + P0["wait_bars"] + P0["hold"] + 20 >= len(cs): continue
        o = [c[1] for c in cs]; h = [c[2] for c in cs]; l = [c[3] for c in cs]; c_ = [c[4] for c in cs]
        A = atr(h[:i0], l[:i0], c_[:i0], 14)
        A = A[-1] if hasattr(A, "__getitem__") else A
        i = i0 + P0["wait_bars"] - 1; M = c_[i] - o[i0]
        if not A or abs(M) < P0["spike_atr"] * A: continue
        sgn = 1 if M > 0 else -1; ext = max(h[i0:i + 1]) if sgn == 1 else min(l[i0:i + 1]); price = c_[i]
        cost = price * cost_pct / 100.0
        def run(side, j, sl, tp):
            ep = o[j]; sd = abs(ep - sl)
            if sd <= 0: return None
            for q in range(j, j + P0["hold"]):
                if (side == 1 and l[q] <= sl) or (side == -1 and h[q] >= sl): return (-1.0 - cost / sd)
                if (side == 1 and h[q] >= tp) or (side == -1 and l[q] <= tp): return (abs(tp - ep) / sd - cost / sd)
            q = j + P0["hold"]; return (side * (c_[q] - ep) - cost) / sd
        res = {}
        sd0 = max(0.5 * abs(M), A); j = i + 1
        res["continue"] = run(sgn, j, o[j] - sgn * sd0, o[j] + sgn * 2.0 * sd0)
        res["fade"] = run(-sgn, j, ext + sgn * 0.5 * A, o[j] - sgn * 0.5 * abs(M))
        target = ext - sgn * 0.4 * abs(M); jj = None
        for k in range(i + 1, i + 16):
            if (sgn == 1 and l[k] <= target) or (sgn == -1 and h[k] >= target): jj = k + 1; break
        if jj is not None and jj + P0["hold"] + 1 < len(cs):
            sl = target - sgn * 0.3 * abs(M); sd = abs(o[jj] - sl)
            res["pullback"] = run(sgn, jj, sl, o[jj] + sgn * 1.5 * sd)
        for v, r in res.items():
            if r is None: continue
            t = sh["tot"].setdefault(v, {"n": 0, "wins": 0, "net_r": 0.0})
            t["n"] += 1; t["wins"] += 1 if r > 0 else 0; t["net_r"] = round(t["net_r"] + float(r), 3)
            sh["rows"].append({"sym": n, "event": f"{country} {title}", "at": datetime.fromtimestamp(when, UTC).isoformat(), "variant": v, "spike_atr": round(float(abs(M) / A), 1), "r": round(float(r), 2)})
        del sh["rows"][:-P0["keep_rows"]]


# ═════════════════════════════ MESSAGES ═════════════════════════════
def fp(x):
    return f"{x:,.2f}" if x >= 100 else (f"{x:.3f}" if x >= 10 else f"{x:.5f}")


WAVE_LINE = ("🧪 WAVE TEST - NOT A NORMAL SIGNAL: this scalp goes AGAINST the 5-minute trend, to see whether trading the market's small up-and-down waves improves results. "
             "In back-testing this kind of trade LOST money, so treat it as an experiment: risk is already halved, and you can SKIP it with no impact on your normal signals. Results are tracked separately and the test is removed if it does not work.")
WAVE_TEST_DAILY_MAX = 2
TAG_LINE = "🧪 Test tag: price is inside a live 1-minute order block. We are tracking whether tagged signals do better. It does not change the signal."


def signal_message(sc, side, entry, sl, tp, risk, balance, risk_pct, cost_pct=0.0, tag=False, wave=False):
    pct = lambda x: abs(x - entry) / entry * 100
    units = balance * risk_pct / 100 / risk
    cs = sc.get("contract_size", 1.0)
    size = f"{units / cs:.2f} lots" if cs > 1 else f"{units:.4f} units"
    cost_r = entry * cost_pct / 100 / risk
    chase = entry + side * 0.25 * risk
    return "\n".join([
        f"{'🟢 BUY' if side == 1 else '🔴 SELL'} {sc['name']}  ⚡ Agent 45 scalp (1m)" + ("  🧪 WAVE TEST" if wave else ""),
        f"Entry (market): {fp(entry)}",
        f"Stop loss:  {fp(sl)}  (-{pct(sl):.3f}%)",
        f"Take profit: {fp(tp)}  (+{pct(tp):.3f}%)  = {abs(tp - entry) / risk:.1f}R",
        f"Size @ {risk_pct:g}% of ${balance:,.0f}: {size}",
        f"Valid {SIGNAL_VALID_MIN} min. Skip if price is already {'above' if side == 1 else 'below'} {fp(chase)}.",
        f"Time exit: close at market after {P['max_hold_bars'] * TFM} min if neither level is hit.",
        f"Est. cost: {cost_r:.2f}R. Not an official signal - trade at your own risk.",
    ] + ([WAVE_LINE] if wave else []) + ([TAG_LINE] if tag else []) + [
        f"⏱ Tap TOOK ENTRY within {SIGNAL_VALID_MIN} minutes to have Agent 45 track this trade for you.",
    ])



def open_trades(ctx):
    """Every scalp a user has taken and that is still running: [{sid, email, chat_id, symbol, side, fill, px}]. Used by the pre-news warning."""
    st = ctx.load_json(ctx.STATE, dict) or {}; out = []
    for sid, t in (st.get("open") or {}).items():
        for em, tk in (t.get("takers") or {}).items():
            if tk.get("chat_id"):
                out.append({"sid": sid, "email": em, "chat_id": tk["chat_id"], "symbol": t.get("symbol"), "side": t.get("side"),
                            "fill": t.get("fill"), "px": (st.get("last_px") or {}).get(t.get("symbol"))})
    return out


def _last_sig(st):
    ls = st.get("last_signal")
    if not ls: return "none yet (gold gives about 1 scalp a day on average)"
    return f"{'BUY' if ls['side'] == 1 else 'SELL'} {ls['symbol']} at {str(ls['at'])[5:16].replace('T', ' ')} UTC, sent to {ls.get('sent_to', 0)}"


def gauge_html(side, entry, sl, tp, px, up="#10b981", down="#ef4444", track="#2d1f52"):
    """Percentage gauge for an open trade. Centre = entry. Right = target (+100%), left = stop (-100%). The bar fills from the centre to where price is now."""
    try:
        entry, sl, tp = float(entry), float(sl), float(tp); d = 1 if side in (1, "BUY", "BULLISH") else -1
        if px is None: return "<span style='color:#64748b;font-size:11px'>waiting for the first price check…</span>"
        px = float(px); prog = (px - entry) * d
        pct = prog / abs(tp - entry) * 100 if prog >= 0 else prog / abs(entry - sl) * 100
        pct = max(-100.0, min(100.0, pct)); w = abs(pct) / 2; left = 50 if pct >= 0 else 50 - w; col = up if pct >= 0 else down
        word = "to target" if pct >= 0 else "to stop"
        return (f"<div style='min-width:150px'><div style='display:flex;justify-content:space-between;align-items:baseline'><b style='font-size:15px;color:{col}'>{pct:+.0f}%</b>"
                f"<span style='font-size:10px;color:#94a3b8'>{word}</span></div>"
                f"<div style='position:relative;height:9px;background:{track};border-radius:6px;margin:3px 0;overflow:hidden'><div style='position:absolute;top:0;bottom:0;left:{left:.1f}%;width:{w:.1f}%;background:{col}'></div>"
                f"<div style='position:absolute;top:0;bottom:0;left:50%;width:2px;background:#e2e8f0;opacity:.7'></div></div>"
                f"<div style='display:flex;justify-content:space-between;font-size:9px;color:#64748b'><span>SL</span><span>Entry</span><span>TP</span></div></div>")
    except Exception:
        return ""


def signal_buttons(sid):
    return {"inline_keyboard": [[{"text": "✅ TOOK ENTRY", "callback_data": f"A45T_{sid}"}, {"text": "❌ SKIP", "callback_data": f"A45S_{sid}"}],
                                [{"text": "📊 Journal", "url": "https://agent-35-trading-bot.onrender.com/a45/journal"}]]}


def close_button(sid):
    return {"inline_keyboard": [[{"text": "🔒 I've closed this trade", "callback_data": f"A45C_{sid}"}]]}


def stage_buttons(sid):
    return {"inline_keyboard": [[{"text": "✅ I moved my stop", "callback_data": f"A45M_{sid}"}, {"text": "↩️ I kept my original stop", "callback_data": f"A45K_{sid}"}]]}


def stage_text(sym, side, fill, new_sl, trig, lock, tp):
    word = "BUY" if side == 1 else "SELL"
    if lock <= 0:
        return (f"🔒 Agent 45 · {sym} {word}: price reached +{trig:.1f}R.\nMove your stop loss to BREAKEVEN ({fp(new_sl)}) so this scalp can no longer lose. Target still {fp(tp)}.\n\nTell me what you did, so your journal matches your real trade:")
    return (f"🔒 Agent 45 · {sym} {word}: price reached +{trig:.1f}R, close to the target ({fp(tp)}).\nLock in profit: move your stop loss to {fp(new_sl)} (secures +{lock:g}R).\n\nTell me what you did, so your journal matches your real trade:")


def result_message(sym, side, fill, px, reason, r, pnl):
    icon = {"TP": "✅", "SL": "❌", "TIME": "⏱", "BE": "🟰", "LOCK": "✅", "CLOSED": "🔒"}.get(reason, "•")
    word = {"TP": "target hit", "SL": "stop hit", "TIME": "time exit", "BE": "stopped at breakeven", "LOCK": "stopped at locked profit", "CLOSED": "closed by you"}.get(reason, reason)
    return (f"{icon} Agent 45 · {sym} {'BUY' if side == 1 else 'SELL'} closed: {word}  {r:+.2f}R  (${pnl:+,.2f})\n{fp(fill)} -> {fp(px)}")


# ═════════════════════════════ STORAGE HELPERS (use Agent 35's storage, so Supabase persistence applies) ═════════════════════════════
class Ctx:
    """Everything agent45 needs from app.py, injected once."""
    def __init__(self, load_json, save_json, send, base_dir, tg_file):
        self.load_json, self.save_json, self.send = load_json, save_json, send
        self.SETTINGS = os.path.join(base_dir, "a45_settings.json")
        self.STATE = os.path.join(base_dir, "a45_state.json")
        self.JOURNAL = os.path.join(base_dir, "a45_journal.json")
        self.TG = tg_file
        self.ACTIONS = os.path.join(base_dir, "a45_actions.json")      # button taps queued by the Telegram webhook, applied by the next scan (so the webhook never races the scan)


def get_settings(ctx, email):
    s = (ctx.load_json(ctx.SETTINGS, dict) or {}).get(email) or {}
    out = {**DEFAULT_SETTINGS, **s}
    if LOCKED: out["enabled"] = False
    try: out["balance"] = max(10.0, float(out["balance"]))
    except (TypeError, ValueError): out["balance"] = 1000.0
    try: out["risk_pct"] = max(0.1, min(float(out["risk_pct"]), 5.0))
    except (TypeError, ValueError): out["risk_pct"] = 1.0
    try: out["max_per_day"] = max(1, min(int(out["max_per_day"]), 50))
    except (TypeError, ValueError): out["max_per_day"] = 20
    out["sessions"] = [x for x in (out.get("sessions") or []) if x in ALL_SESSIONS] or list(ALL_SESSIONS)
    out["smooth"] = bool(out.get("smooth"))
    out["symbols"] = ([x for x in (out.get("symbols") or []) if x in SYM][:A45_MAX_SYMBOLS_PER_USER]) or [x for x in DEFAULT_SETTINGS["symbols"] if x in SYM][:A45_MAX_SYMBOLS_PER_USER]
    return out


def save_settings(ctx, email, s):
    allv = ctx.load_json(ctx.SETTINGS, dict) or {}
    allv[email] = s; ctx.save_json(ctx.SETTINGS, allv)


def _recipients(ctx):
    """Enabled users with a linked Telegram chat: [(email, chat_id, settings)]."""
    if LOCKED: return []
    tg = ctx.load_json(ctx.TG, dict) or {}; sets = ctx.load_json(ctx.SETTINGS, dict) or {}
    out = []
    for email, s in sets.items():
        if not s.get("enabled"): continue
        cid = str((tg.get(email) or {}).get("chat_id", "") or "")
        if not cid: continue
        out.append((email, cid, get_settings(ctx, email)))
    return out


def _journal_add(ctx, rows):
    j = ctx.load_json(ctx.JOURNAL, list) or []
    j.extend(rows)
    ctx.save_json(ctx.JOURNAL, j[-MAX_JOURNAL:])


def user_journal(ctx, email):
    return [r for r in (ctx.load_json(ctx.JOURNAL, list) or []) if r.get("email") == email]


def row_class(r):
    """WIN / LOSS / BE for one journal row. A scalp stopped at break-even (or within 0.1R of it) is BE, never a loss - the small spread cost must not turn it red."""
    return "BE" if (r.get("reason") == "BE" or abs(r.get("r", 0)) < 0.1) else ("WIN" if r.get("r", 0) > 0 else "LOSS")


def _stats(rows):
    n = len(rows); w = sum(1 for r in rows if row_class(r) == "WIN"); b = sum(1 for r in rows if row_class(r) == "BE")
    return {"n": n, "wins": w, "be": b, "losses": n - w - b, "win": (100.0 * w / n if n else 0.0),
            "net_r": sum(r["r"] for r in rows), "pnl": sum(r["pnl"] for r in rows)}


# ═════════════════════════════ PER-USER TRADE TRACKING (TOOK / break-even / close / still-going) ═════════════════════════════
STILL_GOING_BARS = 30      # one "your scalp is still running" note after this many minutes


def _finish_taker(ctx, st, sid, t, email, tk, px, reason, ts, cost_pct):
    """Close ONE user's tracked scalp: journal row + Telegram result. BE / LOCK closes are remembered so a late 'I kept my original stop' tap can correct them."""
    side, fill, sl = t["side"], t["fill"], t["sl"]
    r = calc_r(side, fill, px, sl, cost_pct)
    if reason == "BE": r = 0.0                                  # stopped at the entry price: break-even, not a small loss
    pnl = r * tk["balance"] * tk["risk_pct"] / 100.0
    ctx.send(tk["chat_id"], result_message(t["symbol"], side, fill, px, reason, r, pnl))
    _journal_add(ctx, [{"email": email, "sid": sid, "symbol": t["symbol"], "side": side, "time": datetime.fromtimestamp(t["bar_time"], UTC).isoformat(),
                        "fill": fill, "exit": px, "reason": reason, "r": round(r, 3), "pnl": round(pnl, 2), "closed": datetime.fromtimestamp(ts, UTC).isoformat(), "tag": bool(t.get("tag")), "wave": bool(t.get("wave"))}])
    if reason in ("BE", "LOCK"):
        dn = st.setdefault("done", {})
        dn[f"{sid}|{email}"] = {"sid": sid, "email": email, "symbol": t["symbol"], "side": side, "fill": fill, "sl": sl, "tp": t["tp"], "bar_time": t["bar_time"], "cost_pct": cost_pct,
                                "taken_ts": tk["taken_ts"], "chat_id": tk["chat_id"], "balance": tk["balance"], "risk_pct": tk["risk_pct"], "at": ts}
        for k_ in sorted(dn, key=lambda k: dn[k].get("at", 0))[:-100]: dn.pop(k_, None)
    t["takers"].pop(email, None)


def _manage_takers(ctx, st, sid, t, b, k, bts, cost_pct, info):
    """One closed candle `b` for every user who TOOK this scalp: their stop (original or moved), the target, the time exit and the break-even stages."""
    side, fill, sl, tp = t["side"], t["fill"], t["sl"], t["tp"]
    risk = abs(fill - sl)
    if risk <= 0: return
    rules = tm.stage_rules(abs(tp - fill) / risk) if tm else []
    for em, tk in list(t["takers"].items()):
        if bts <= tk["taken_ts"]: continue                         # the candle had already closed when they tapped TOOK
        live = tk.get("sl_live"); kept = tk.get("kept")
        stop = sl if (live is None or kept) else live
        hit_sl = b[3] <= stop if side == 1 else b[2] >= stop
        hit_tp = b[2] >= tp if side == 1 else b[3] <= tp
        if hit_sl:
            reason = "SL" if stop == sl else ("BE" if abs(stop - fill) < 1e-9 else "LOCK")
            _finish_taker(ctx, st, sid, t, em, tk, stop, reason, bts, cost_pct); continue
        if hit_tp:
            _finish_taker(ctx, st, sid, t, em, tk, tp, "TP", bts, cost_pct); continue
        if k + 1 >= P["max_hold_bars"]:
            _finish_taker(ctx, st, sid, t, em, tk, b[4], "TIME", bts, cost_pct); continue
        if tk.get("smooth") and not kept and rules:                # stages only protect from the NEXT candle (same rule as Agent 35)
            fav = b[2] if side == 1 else b[3]; prog = (fav - fill) * side / risk
            while tk.get("stage", 0) < len(rules) and prog >= rules[tk.get("stage", 0)][0]:
                trig, lock = rules[tk.get("stage", 0)]
                tk["sl_live"] = fill + side * lock * risk; tk["stage"] = tk.get("stage", 0) + 1
                ctx.send(tk["chat_id"], stage_text(t["symbol"], side, fill, tk["sl_live"], trig, lock, tp), stage_buttons(sid))
        if k + 1 >= STILL_GOING_BARS and not tk.get("ping"):
            tk["ping"] = True
            cur = (b[4] - fill) * side / risk
            ctx.send(tk["chat_id"], f"🔄 Agent 45 · {t['symbol']} {'BUY' if side == 1 else 'SELL'} is still running - {cur:+.1f}R right now.\nIt closes by itself at the target, the stop, or at market after {P['max_hold_bars'] * TFM} minutes. Tap below if you have already closed it.", close_button(sid))


def _apply_action(ctx, st, a_, now, fetch):
    op, sid, email = a_.get("op"), a_.get("sid"), a_.get("email")
    t = (st.get("open") or {}).get(sid)
    if op == "took":
        if not t: return
        rc = next((r for r in t["recipients"] if r["email"] == email), None)
        if rc and email not in t.setdefault("takers", {}):
            t["takers"][email] = {"chat_id": rc["chat_id"], "balance": rc["balance"], "risk_pct": rc["risk_pct"], "smooth": rc.get("smooth", False),
                                  "taken_ts": a_.get("ts", now), "sl_live": None, "stage": 0, "kept": False, "ping": False}
        return
    tk = ((t or {}).get("takers") or {}).get(email)
    if op == "close":
        if not tk: return
        px = (st.get("last_px") or {}).get(t["symbol"]) or t.get("fill") or t["entry"]
        _finish_taker(ctx, st, sid, t, email, tk, px, "CLOSED", now, t.get("cost_pct", 0.0)); return
    if op == "moved":
        if tk: tk["kept"] = False
        return
    if op == "kept":
        if tk: tk["kept"] = True; return
        dn = (st.get("done") or {}).get(f"{sid}|{email}")
        if dn: _reopen_kept(ctx, st, dn, now, fetch)


def _reopen_kept(ctx, st, dn, now, fetch):
    """Late 'I kept my original stop': the scalp was already closed at the moved stop. Replay it on the ORIGINAL stop and target and fix the journal."""
    sym = dn["symbol"]; sc = SYM.get(sym)
    if not sc: return
    cs = fetch(sc)
    after = [c for c in cs if c[0] > dn["bar_time"]]
    res = None
    for k, b in enumerate(after):
        if b[0] + TFM * 60 <= dn["taken_ts"]: continue
        res = check_exit(dn["side"], dn["sl"], dn["tp"], b[2], b[3], b[4], k + 1, P["max_hold_bars"])
        if res: ts = b[0] + TFM * 60; break
    j = ctx.load_json(ctx.JOURNAL, list) or []
    row = next((x for x in reversed(j) if x.get("sid") == dn["sid"] and x.get("email") == dn["email"]), None)
    if row is None: return
    if res:
        px, reason = res; r = calc_r(dn["side"], dn["fill"], px, dn["sl"], dn["cost_pct"]); pnl = r * dn["balance"] * dn["risk_pct"] / 100.0
        row.update({"exit": px, "reason": reason, "r": round(r, 3), "pnl": round(pnl, 2), "closed": datetime.fromtimestamp(ts, UTC).isoformat()})
        ctx.save_json(ctx.JOURNAL, j)
        ctx.send(dn["chat_id"], f"↩️ Corrected - with your original stop this scalp was a {reason} ({r:+.2f}R, ${pnl:+,.2f}). Your journal now shows that.")
        st["done"].pop(f"{dn['sid']}|{dn['email']}", None)
    else:
        t = (st.get("open") or {}).get(dn["sid"])
        if t is not None:
            j.remove(row); ctx.save_json(ctx.JOURNAL, j)
            t.setdefault("takers", {})[dn["email"]] = {"chat_id": dn["chat_id"], "balance": dn["balance"], "risk_pct": dn["risk_pct"], "smooth": False,
                                                       "taken_ts": dn["taken_ts"], "sl_live": None, "stage": 0, "kept": True, "ping": True}
            st["done"].pop(f"{dn['sid']}|{dn['email']}", None)
            ctx.send(dn["chat_id"], f"↩️ Corrected - price has not hit your original stop or target yet, so {sym} is open again on the original levels.")


def handle_callback(ctx, data, chat_id, email):
    """Telegram button taps for Agent 45 (callback_data A45T_/A45S_/A45C_/A45M_/A45K_ + signal id). Returns (text, reply_markup or None).
    The tap is validated here (read-only) and queued; the next scan applies it, so this never races the scan that is saving state."""
    kind = data[3]; sid = data[5:]
    if not email: return "I can't match this chat to a login - link Telegram in your settings.", None
    if sid.startswith("TEST"):
        return {"T": "✅ Test: TOOK pressed - on a real signal Agent 45 would now track this scalp for you.", "S": "SKIP (test signal - nothing tracked).", "C": "🔒 Test: close pressed - nothing tracked.",
                "M": "✅ Test: stop moved - nothing tracked.", "K": "↩️ Test: kept original stop - nothing tracked."}.get(kind, "OK"), None
    st = ctx.load_json(ctx.STATE, dict) or {}
    t = (st.get("open") or {}).get(sid); now = time.time()
    tk = ((t or {}).get("takers") or {}).get(email)
    queued = lambda op: any(a.get("sid") == sid and a.get("email") == email and a.get("op") == op for a in (ctx.load_json(ctx.ACTIONS, list) or []))
    def q(op):
        acts = ctx.load_json(ctx.ACTIONS, list) or []; acts.append({"op": op, "sid": sid, "email": email, "ts": now}); ctx.save_json(ctx.ACTIONS, acts[-200:])
    if kind == "S": return f"SKIP {sid.split('-')[0]}", None
    if kind == "T":
        if not t: return "This scalp has already closed or expired.", None
        if not any(r["email"] == email and str(r["chat_id"]) == str(chat_id) for r in t["recipients"]): return "This signal isn't yours to action.", None
        if tk or queued("took"): return "You are already tracking this scalp.", None
        if now - t.get("created", 0) > SIGNAL_VALID_MIN * 60 + 30: return f"⌛ Too late - this signal is more than {SIGNAL_VALID_MIN} minutes old and the market has moved.", None
        q("took")
        return (f"✅ TOOK {t['symbol']} {'BUY' if t['side'] == 1 else 'SELL'} - Agent 45 is tracking it.\nStop {fp(t['sl'])}  Target {fp(t['tp'])}  Time exit {P['max_hold_bars'] * TFM} min.\nYou'll get a message at the result (and at +1R if Smooth is on in Agent 45 settings)."), close_button(sid)
    if kind == "C":
        if not (tk or queued("took")): return "That scalp is no longer open.", None
        q("close"); return "🔒 Closing it at the latest price - your result will arrive within a minute.", None
    if kind in "MK":
        if not (tk or (st.get("done") or {}).get(f"{sid}|{email}")): return "That scalp is no longer open.", None
        q("moved" if kind == "M" else "kept")
        return ("✅ Got it - tracked with your moved stop." if kind == "M" else "↩️ Got it - your journal will follow your ORIGINAL stop and target for this scalp."), None
    return "OK", None


# ═════════════════════════════ THE SCAN (called every minute by cron-job.org) ═════════════════════════════
def scan(ctx, fetch=None, now=None, force=False):
    fetch = fetch or fetch_candles
    now = now if now is not None else time.time()
    if LOCKED and not force: return {"skipped": "Agent 45 is locked while it is being tested"}
    st = ctx.load_json(ctx.STATE, dict) or {}
    if not force and now - st.get("scan_lock", 0) < 40:
        return {"skipped": "another scan is still running"}
    st["scan_lock"] = now
    ctx.save_json(ctx.STATE, st)
    info = {"signals": 0, "closed": 0, "errors": {}, "symbols": []}
    users = _recipients(ctx)
    openp = st.setdefault("open", {})
    day0 = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
    cu = st.setdefault("calls", {}); [cu.pop(k) for k in [k for k in cu if k != day0]]
    used_today = cu.get(day0, 0)
    bs = _BUDGET() if _BUDGET else {"per_minute_limit": 8, "daily_limit": 800}
    min_cap = max(1, int(bs.get("per_minute_limit", 8) * A45_MIN_SHARE))
    # Pace the daily share across the whole day. Before this, Agent 45 spent its credits as fast as it could from 00:00 UTC (02:00 SAST) and
    # was out of data by mid-day, so signals only came in the early hours. Allow what a straight line through the day would have used, plus a small head start.
    share_total = int(bs.get("daily_limit", 800) * A45_DAILY_SHARE)
    secs_today = now % 86400
    day_left = min(share_total, int(share_total * (secs_today / 86400.0) + max(10, share_total * 0.03))) - used_today
    open_syms = [o["symbol"] for o in openp.values()]
    pop = {}
    for _e, _c, us in users:
        for x in us["symbols"]: pop[x] = pop.get(x, 0) + 1
    new_syms = [n for n in sorted(pop, key=lambda k: (-pop[k], k)) if n in SYM and n not in open_syms and market_open(n, now)
                and any(session_ok(us, now) and n in us["symbols"] for _e, _c, us in users)]      # no credits for a pair nobody can receive right now
    if new_syms:                                  # when credits are tight, take turns so every pair gets scanned
        r0 = int(now // 60) % len(new_syms); new_syms = new_syms[r0:] + new_syms[:r0]
    names = [n for n in dict.fromkeys(open_syms) if n in SYM]
    room = max(0, min(min_cap - len(names), day_left - len(names)))
    names += new_syms[:room]
    if len(new_syms) > room: info["budget_limited"] = f"{len(new_syms) - room} pair(s) skipped this minute to protect Agent 35's data credits"
    if day_left <= 0: info["budget"] = "Agent 45 is keeping to its pace for today's data credits (open scalps are still tracked)"
    info["credits_today"] = f"{used_today} of {share_total}"
    info["symbols"] = names
    cu[day0] = used_today + len(names)
    data = {}
    def _one(n):
        try: return n, fetch(SYM[n]), None
        except Exception as e: return n, None, str(e)[:140]
    with ThreadPoolExecutor(max_workers=4) as ex:
        for n, d, err in ex.map(_one, names):
            if err: info["errors"][n] = err
            else: data[n] = d
    guard = RiskGuard(st.get("guard"))
    day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
    if st.get("day") and st["day"] != day:
        _daily_summary(ctx, users, st["day"])
    st["day"] = day

    # 0) button taps queued by the Telegram webhook (TOOK / close / moved / kept)
    acts = ctx.load_json(ctx.ACTIONS, list) or []
    if acts: ctx.save_json(ctx.ACTIONS, [])
    st.setdefault("last_px", {})
    for n_, cs_ in data.items():
        if cs_: st["last_px"][n_] = cs_[-1][4]
    for a_ in acts:
        try: _apply_action(ctx, st, a_, now, fetch)
        except Exception as e: info["errors"]["action"] = str(e)[:100]

    # 1) resolve open signals (the signal itself, for the guard + the all-signals log) and every user's own tracked trade on it
    for sid, t in list(openp.items()):
        cs = data.get(t["symbol"])
        if not cs: continue
        sc = SYM[t["symbol"]]; cost_pct = t.get("cost_pct", 0.0)
        after = [c for c in cs if c[0] > t["bar_time"]]
        if not after: continue
        side, sl, tp, fill = t["side"], t["sl"], t["tp"], t.get("fill")
        takers = t.setdefault("takers", {})
        if fill is None:                                   # simulated fill = open of the next candle
            fill = after[0][1]
            if not valid_fill(side, fill, sl, tp):
                for rc in t["recipients"]:
                    ctx.send(rc["chat_id"], f"⚪ Agent 45 · {t['symbol']} signal void: price had already moved past the stop/target at the next open.")
                openp.pop(sid); continue
            t["fill"] = fill
        done = False
        for k in range(t.get("bars_held", 0), len(after)):
            b = after[k]; bts = b[0] + TFM * 60
            res = check_exit(side, sl, tp, b[2], b[3], b[4], k + 1, P["max_hold_bars"])
            _manage_takers(ctx, st, sid, t, b, k, bts, cost_pct, info)
            if res:
                px, reason = res
                r = calc_r(side, fill, px, sl, cost_pct)
                ts = bts
                if not t.get("wave"): guard.record(ts, r)            # wave tests never count toward the daily-loss / loss-streak pause
                for em_, tk_ in list(t["takers"].items()):          # anyone still holding (should be nobody) leaves with the signal
                    _finish_taker(ctx, st, sid, t, em_, tk_, px, reason, ts, cost_pct)
                sl_log = st.setdefault("signal_log", [])
                sl_log.append({"sid": sid, "symbol": t["symbol"], "side": side, "time": datetime.fromtimestamp(t["bar_time"], UTC).isoformat(), "fill": fill, "exit": px, "reason": reason, "r": round(r, 3), "tag": bool(t.get("tag")), "wave": bool(t.get("wave"))})
                del sl_log[:-500]
                st.setdefault("last_exit", {})[t["symbol"]] = ts
                openp.pop(sid); info["closed"] += 1; done = True
                break
        if not done: t["bars_held"] = len(after)

    # 2) look for new signals
    refresh_news(st, now)
    sent_today = st.setdefault("sent_today", {})
    for k in [k for k in sent_today if k != day]: sent_today.pop(k)
    counts = sent_today.setdefault(day, {})
    for n in names:                       # post-news study: record only, never sends anything
        try:
            _cs = data.get(n)
            if _cs and len(_cs) >= 250: shadow_news(st, n, _cs, now, cost_pct_for(n, _cs[-1][4]))
        except Exception as e: info.setdefault("shadow_error", str(e)[:80])
    for n in names:
        cs = data.get(n)
        if not cs or len(cs) < 250 or any(o["symbol"] == n for o in openp.values()): continue
        sc = SYM[n]; cost_pct = cost_pct_for(n, cs[-1][4])
        row = analyze(cs, cost_pct)
        wave = False                                   # WAVE TEST: no normal signal -> look for a scalp AGAINST the 5-minute trend (labelled, half risk, tracked separately)
        if row and row["side"] == 0:
            try:
                cb = htf_bias([x[0] for x in cs], [x[4] for x in cs], P)[-1]
                if cb:
                    crow = analyze(cs, cost_pct, P, bias_override=-cb)
                    if crow and crow["side"] == -cb: row = crow; wave = True
            except Exception as e: info.setdefault("wave_error", str(e)[:80])
        if not row or row["side"] == 0: continue
        bar = row["time"]
        if st.setdefault("last_bar", {}).get(n) == bar: continue           # already handled this candle
        if now - (bar + TFM * 60) > 2 * TFM * 60: continue                 # stale candle
        le = (st.get("last_exit") or {}).get(n)
        if le is not None and bar <= le + P["cooldown_bars"] * TFM * 60: continue
        if news_blocked(st, sc, now): info.setdefault("news_skips", []).append(n); continue
        if not guard.allow(now): info["guard"] = "paused (daily loss limit or loss streak)"; continue
        rcs = []
        tag = False                                    # test tag: only a label, never blocks a signal
        if _TAGS is not None:
            try: tag = bool(_TAGS.a45_in_order_block(cs, row["side"], row["entry"], row["risk"]))
            except Exception as e: info.setdefault("tag_error", str(e)[:80])
        wcounts = st.setdefault("wave_sent", {}).setdefault(day, {})
        for k_ in [k_ for k_ in st["wave_sent"] if k_ != day]: st["wave_sent"].pop(k_)
        for email, cid, us in users:
            if n not in us["symbols"] or counts.get(email, 0) >= us["max_per_day"] or not session_ok(us, now): continue
            if wave and (not us.get("wave_test", True) or wcounts.get(email, 0) >= WAVE_TEST_DAILY_MAX): continue
            sid = f"{n}-{bar}"
            rp = us["risk_pct"] * 0.5 if wave else us["risk_pct"]          # wave tests always run at half the user's normal risk
            msg = signal_message(sc, row["side"], row["entry"], row["sl"], row["tp"], row["risk"], us["balance"], rp, cost_pct, tag, wave)
            if ctx.send(cid, msg, signal_buttons(sid)):
                counts[email] = counts.get(email, 0) + 1
                if wave: wcounts[email] = wcounts.get(email, 0) + 1
                rcs.append({"email": email, "chat_id": cid, "balance": us["balance"], "risk_pct": rp, "smooth": us["smooth"]})
                if SIGNAL_HOOK:                                  # Auto-Trade (autotrade.py): place it on the user's connected MT5 account if they switched that on
                    try: SIGNAL_HOOK(email, sid, n, row["side"], row["entry"], row["sl"], row["tp"], wave)
                    except Exception as e: info.setdefault("autotrade_error", str(e)[:80])
        st["last_bar"][n] = bar
        if rcs:
            sid = f"{n}-{bar}"
            openp[sid] = {"symbol": n, "side": row["side"], "bar_time": bar, "entry": row["entry"], "sl": row["sl"], "tp": row["tp"], "risk": row["risk"],
                          "fill": None, "bars_held": 0, "cost_pct": cost_pct, "recipients": rcs, "takers": {}, "created": now, "tag": tag, "wave": wave}
            info["signals"] += 1
            st["last_signal"] = {"symbol": n, "side": row["side"], "at": datetime.fromtimestamp(now, UTC).isoformat(), "sent_to": len(rcs)}
    st["guard"] = guard.to_dict()
    st["scan_lock"] = 0
    st["last_scan"] = datetime.fromtimestamp(now, UTC).isoformat()
    st["last_info"] = {k: v for k, v in info.items()}
    ctx.save_json(ctx.STATE, st)
    return info


def _daily_summary(ctx, users, day):
    j = ctx.load_json(ctx.JOURNAL, list) or []
    for email, cid, us in users:
        rows = [r for r in j if r.get("email") == email and str(r.get("closed", ""))[:10] == day]
        if not rows: continue
        s = _stats(rows)
        ctx.send(cid, f"📊 Agent 45 summary {day} (UTC)\nScalps {s['n']} ({s['wins']} won, {s['be']} break-even, {s['losses']} lost) | Win rate {s['win']:.0f}% | Net {s['net_r']:+.2f}R (${s['pnl']:+,.2f})")


# ═════════════════════════════ WEB PAGES ═════════════════════════════
def register(app, ctx, layout, alert, cron_secret_ok, is_logged_in):
    from flask import request, session, redirect, jsonify
    esc = _html.escape

    def _me(): return session.get("user")

    @app.route("/cron/a45-news-study")
    def cron_a45_news_study():
        if not cron_secret_ok(): return jsonify({"error": "bad secret"}), 403
        sh = (ctx.load_json(ctx.STATE, dict) or {}).get("nshadow") or {}
        tot = {v: {**t, "win_pct": round(100.0 * t["wins"] / t["n"], 0) if t["n"] else 0, "avg_r": round(t["net_r"] / t["n"], 2) if t["n"] else 0} for v, t in (sh.get("tot") or {}).items()}
        return jsonify({"totals": tot, "last_rows": (sh.get("rows") or [])[-20:]})

    @app.route("/cron/a45-scan")
    def cron_a45_scan():
        if not cron_secret_ok(): return jsonify({"error": "bad secret - add ?secret=YOUR_CRON_SECRET to the cron-job.org URL"}), 403      # a real error code, so cron-job.org shows the job as FAILED
        try: return jsonify({"ok": True, **scan(ctx)})
        except Exception as e:
            print(f"[A45 SCAN] {e}", flush=True)
            st = ctx.load_json(ctx.STATE, dict) or {}; st["scan_lock"] = 0; ctx.save_json(ctx.STATE, st)
            return jsonify({"ok": False, "error": str(e)[:200]})

    @app.route("/cron/a45-tags")
    def cron_a45_tags():
        """Test tag results: every signal Agent 45 sent since the tag was switched on, tagged vs not tagged (signal level, plain stop/target)."""
        if not cron_secret_ok(): return jsonify({"error": "bad secret"}), 403
        st = ctx.load_json(ctx.STATE, dict) or {}
        rows = [x for x in (st.get("signal_log") or []) if "tag" in x]
        def agg(rs):
            n = len(rs); w = sum(1 for x in rs if x["r"] >= 0.1); b = sum(1 for x in rs if abs(x["r"]) < 0.1); net = sum(x["r"] for x in rs)
            return {"signals": n, "won": w, "break_even": b, "lost": n - w - b, "win_pct": round(100.0 * w / n, 1) if n else None, "net_R": round(net, 2), "avg_R": round(net / n, 3) if n else None}
        a = agg([x for x in rows if x["tag"]]); b = agg([x for x in rows if not x["tag"]])
        verdict = "not enough signals yet (aim for 30+ tagged and 30+ untagged)" if min(a["signals"], b["signals"]) < 30 else (
            "tagged signals are doing better" if (a["avg_R"] or 0) > (b["avg_R"] or 0) + 0.1 else "no clear difference - consider removing the tag")
        return jsonify({"ok": True, "tag": "inside a live 1-minute order block", "tagged": a, "untagged": b, "verdict": verdict,
                        "backtest_reference": "tagged +0.48R vs untagged +0.01R per signal (gold + USDJPY, Aug-Dec 2026, 118 signals)"})

    @app.route("/cron/a45-wave")
    def cron_a45_wave():
        """Wave test results: signals sent AGAINST the 5-minute trend vs normal signals (signal level, plain stop/target)."""
        if not cron_secret_ok(): return jsonify({"error": "bad secret"}), 403
        st = ctx.load_json(ctx.STATE, dict) or {}
        rows = [x for x in (st.get("signal_log") or []) if "wave" in x]
        def agg(rs):
            n = len(rs); w = sum(1 for x in rs if x["r"] >= 0.1); b = sum(1 for x in rs if abs(x["r"]) < 0.1); net = sum(x["r"] for x in rs)
            return {"signals": n, "won": w, "break_even": b, "lost": n - w - b, "win_pct": round(100.0 * w / n, 1) if n else None, "net_R": round(net, 2), "avg_R": round(net / n, 3) if n else None}
        a = agg([x for x in rows if x["wave"]]); b = agg([x for x in rows if not x["wave"]])
        verdict = "not enough wave signals yet (aim for 30+)" if a["signals"] < 30 else ("wave tests are not worse than normal signals - keep testing" if (a["avg_R"] or 0) >= (b["avg_R"] or 0) - 0.05 and (a["avg_R"] or 0) > 0 else "wave tests are losing - remove them")
        return jsonify({"ok": True, "wave_test": a, "normal": b, "verdict": verdict, "backtest_reference": "against-trend scalps -0.20R per trade (71 trades, gold/USDJPY/others, Aug-Dec 2026) vs +0.14R for normal signals"})

    @app.route("/cron/a45-status")
    def cron_a45_status():
        """Read-only: what the last scan did. Never runs a scan, so it can't collide with the cron job."""
        if not cron_secret_ok(): return jsonify({"error": "bad secret"}), 403
        st = ctx.load_json(ctx.STATE, dict) or {}
        now = time.time(); day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
        users = _recipients(ctx)
        return jsonify({"ok": True, "now_utc": datetime.fromtimestamp(now, UTC).isoformat(), "last_scan": st.get("last_scan"),
                        "last_scan_info": st.get("last_info"), "last_signal": st.get("last_signal"), "guard": st.get("guard"),
                        "sent_today": (st.get("sent_today") or {}).get(day, {}), "open_scalps": len(st.get("open") or {}),
                        "credits_today": (st.get("calls") or {}).get(day, 0),
                        "enabled_users": [{"pairs": us["symbols"], "sessions": us["sessions"], "session_open_now": session_ok(us, now)} for _e, _c, us in users]})

    def _feed_note():
        st = ctx.load_json(ctx.STATE, dict) or {}
        used = (st.get("calls") or {}).get(datetime.now(UTC).strftime("%Y-%m-%d"), 0)
        bs = _BUDGET() if _BUDGET else {}
        share = int(bs.get("daily_limit", 800) * A45_DAILY_SHARE)
        return f"Data: Twelve Data 1-minute candles (same feed as Agent 35). Data credits used by Agent 45 today: {used} of {share}."

    def _periods(jr):
        n = datetime.now(UTC); today = n.strftime("%Y-%m-%d"); wk = (n - timedelta(days=n.weekday())).strftime("%Y-%m-%d")
        mo = n.strftime("%Y-%m"); yr = n.strftime("%Y"); out = {"today": 0.0, "week": 0.0, "month": 0.0, "year": 0.0}
        for r in jr:
            d = str(r.get("closed", ""))[:10]; v = float(r.get("pnl", 0) or 0)
            if d == today: out["today"] += v
            if d >= wk: out["week"] += v
            if d.startswith(mo): out["month"] += v
            if d.startswith(yr): out["year"] += v
        return out

    def _money(x): return f"${x:+,.2f}"
    def _col(x): return "#10b981" if x >= 0 else "#ef4444"

    @app.route("/a45")
    def a45_dashboard():
        if not _me(): return redirect("/login")
        email = _me(); us = get_settings(ctx, email); st = ctx.load_json(ctx.STATE, dict) or {}
        tg = (ctx.load_json(ctx.TG, dict) or {}).get(email, {}).get("chat_id")
        jr = user_journal(ctx, email); s_all = _stats(jr); per = _periods(jr)
        wins = s_all["wins"]; losses = s_all["losses"]; bes = s_all["be"]
        opn = [o for o in (st.get("open") or {}).values() if email in (o.get("takers") or {})]
        waiting = [o for o in (st.get("open") or {}).values() if any(r["email"] == email for r in o["recipients"]) and email not in (o.get("takers") or {}) and time.time() - o.get("created", 0) <= SIGNAL_VALID_MIN * 60 + 30]
        lastpx = st.get("last_px") or {}
        opn_html = "".join(f"<tr><td style='font-weight:700'>{esc(o['symbol'])}</td><td>{'BUY' if o['side']==1 else 'SELL'}</td><td>{fp(o.get('fill') or o['entry'])}</td><td>{fp(o['sl'])}</td><td>{fp(o['tp'])}</td><td>{gauge_html(o['side'], o.get('fill') or o['entry'], o['sl'], o['tp'], lastpx.get(o['symbol']), track='#2d1f52')}</td></tr>" for o in opn) or "<tr><td colspan=6 style='color:#7c6fa3;text-align:center;padding:14px'>No open scalps.</td></tr>"
        rows = "".join(f"<tr><td style='color:#b4a7d6'>{esc(str(r.get('closed',''))[5:16].replace('T',' '))}</td><td style='font-weight:700'>{esc(r['symbol'])}</td><td>{'BUY' if r['side']==1 else 'SELL'}</td><td><span class='pill {'pill-took' if row_class(r)=='BE' else ('pill-win' if r['r']>0 else 'pill-loss')}'>{esc(r['reason'])}</span></td><td>{r['r']:+.2f}R</td><td style='font-weight:700;color:{_col(r['pnl'])}'>{_money(r['pnl'])}</td></tr>" for r in reversed(jr[-8:])) or "<tr><td colspan=6 style='color:#7c6fa3;text-align:center;padding:20px'>No scalps yet.</td></tr>"
        last = st.get("last_scan"); g = st.get("guard") or {}
        paused = g.get("pause_until", 0) > time.time()
        status = "🔒 Still testing" if LOCKED else ("🟢 ON" if us["enabled"] else "⚪ OFF")
        warn = "" if tg else alert("Your Telegram is not linked yet - <a href='/link-telegram' style='color:#d8b4fe'>link it</a> to receive scalps.", "error")
        pw = "<div style='color:#fbbf24;font-size:11px;margin-top:6px'>🛑 Protection pause: the bot is holding back new scalps after a losing run.</div>" if paused else ""
        is_admin = email == "admin@agent35.com"
        admin_link = "<a href='/creator' class='btn-secondary' style='background:#f59e0b;color:white;font-weight:700;border-color:#f59e0b'>👑 Creator Panel</a>" if is_admin else ""
        pc = lambda t, v: f"<div><div style='font-size:9px;color:#7c6fa3'>{t}</div><div style='font-weight:700;font-size:12px;color:{_col(v)}'>{_money(v)}</div></div>"
        content = f"""<div style='max-width:1600px;margin:0 auto;padding:14px 14px 0'>{warn}</div>
<div class='main'>
<div class='card'><div class='card-title'>Total Profit & Loss</div><div class='card-value' style='color:{_col(s_all['pnl'])}'>{_money(s_all['pnl'])}</div><div style='background:#0e0820;border-radius:10px;padding:10px;margin-top:10px;display:grid;grid-template-columns:1fr 1fr;gap:8px'>{pc('TODAY', per['today'])}{pc('WEEK', per['week'])}{pc('MONTH', per['month'])}{pc('YEAR', per['year'])}</div><div class='card-sub'>Net result: {s_all['net_r']:+.2f}R</div></div>
<div class='card'><div class='card-title'>Performance</div><div class='card-value'>{s_all['n']} Trades • {s_all['win']:.0f}% WR</div><div class='card-sub'>✅ Wins: {wins} 🟰 BE: {bes} ❌ Losses: {losses}<br><br>Telegram: {'✅ Connected' if tg else '⚠️ Not linked'}<br>Open scalps: {len(opn)}{(' • ' + str(len(waiting)) + ' awaiting your TOOK/SKIP') if waiting else ''}</div>{pw}</div>
<div class='card'><div class='card-title'>Account Overview</div><div class='card-value'>${us['balance']:,.0f}</div><div class='card-sub'>Risk: {us['risk_pct']:g}% per scalp • Max {us['max_per_day']} signals/day<br>Pairs: {esc(', '.join(us['symbols']))}<br>Sessions: {esc(', '.join(us['sessions']))} • Smooth: {'on' if us['smooth'] else 'off'}<br><a href='/a45/settings' style='color:#c084fc;text-decoration:none;font-weight:700'>Edit Settings →</a></div></div>
<div class='card'><div class='card-title'>Quick Actions</div><div style='display:flex;flex-direction:column;gap:2px;margin-top:8px'><a href='/a45/signals' onclick="this.querySelector('button').innerHTML='⏳ Scanning...'; this.querySelector('button').disabled=true;"><button class='btn-primary'>🔍 Scan Market Now</button></a><a href='/a45/test' class='btn-secondary' style='border-color:#a855f7;color:#d8b4fe'>🧪 Test Agent 45 Signal</a><a href='/a45/export' class='btn-secondary'>📥 Export Journal CSV</a><a href='/a45/clear' class='btn-secondary' style='color:#ef4444'>Clear Open Scalps ({len(opn)})</a>{admin_link}</div></div>
</div>
<div style='max-width:1600px;margin:0 auto;padding:0 14px 14px'>
<div class='table-card'><h3 style='margin:0 0 10px;font-size:14px;font-weight:800'>Open scalps</h3><table><tr><th>Pair</th><th>Side</th><th>Entry</th><th>SL</th><th>TP</th><th>Progress</th></tr>{opn_html}</table></div>
<div class='table-card' style='margin-top:12px'><div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:12px'><h3 style='margin:0;font-size:14px;font-weight:800'>Recent Activity</h3><span style='font-size:11px;color:#b4a7d6;background:#0e0820;padding:5px 10px;border-radius:20px'>{wins}W / {losses}L • {s_all['win']:.0f}% WR</span></div><table><tr><th>Closed (UTC)</th><th>Pair</th><th>Side</th><th>Exit</th><th>R</th><th>P/L</th></tr>{rows}</table></div>
</div>"""
        return layout(content, "A45 Dashboard")

    @app.route("/a45/journal")
    def a45_journal():
        if not _me(): return redirect("/login")
        jr = user_journal(ctx, _me()); period = request.args.get("period", "all"); n = datetime.now(UTC)
        today = n.strftime("%Y-%m-%d"); wk = (n - timedelta(days=n.weekday())).strftime("%Y-%m-%d")
        def keep(r):
            d = str(r.get("closed", ""))[:10]
            return (period == "today" and d == today) or (period == "week" and d >= wk) or (period == "month" and d.startswith(n.strftime("%Y-%m"))) or (period == "year" and d.startswith(n.strftime("%Y"))) or period not in ("today", "week", "month", "year")
        fl = [r for r in jr if keep(r)]; s = _stats(fl); per = _periods(jr)
        rows = "".join(f"<tr><td style='color:#b4a7d6'>{esc(str(r.get('closed',''))[:16].replace('T',' '))}</td><td style='font-weight:700'>{esc(r['symbol'])}</td><td>{'BUY' if r['side']==1 else 'SELL'}</td><td>{fp(r['fill'])}</td><td>{fp(r['exit'])}</td><td><span class='pill {'pill-took' if row_class(r)=='BE' else ('pill-win' if r['r']>0 else 'pill-loss')}'>{esc(r['reason'])}</span></td><td>{r['r']:+.2f}R</td><td style='font-weight:700;color:{_col(r['pnl'])}'>{_money(r['pnl'])}</td></tr>" for r in reversed(fl[-300:])) or "<tr><td colspan=8 style='color:#7c6fa3;text-align:center;padding:20px'>No scalps yet.</td></tr>"
        def chip(k, label): return f"<a href='/a45/journal?period={k}' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{'background:var(--accent);color:white;border:1px solid var(--accent)' if period==k or (k=='all' and period not in ('today','week','month','year')) else 'background:var(--panel-2);border:1px solid var(--border);color:var(--muted-2)'}'>{label}</a>"
        card = lambda t, v, c=None: f"<div class='card'><div class='card-title'>{t}</div><div class='card-value' style='font-size:18px;{'color:'+c if c else ''}'>{v}</div></div>"
        content = f"""<div style='max-width:1400px;margin:0 auto;padding:14px'>
<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px'><h1 style='font-size:20px;font-weight:900;margin:0'>⚡ Journal - Agent 45 scalps</h1><a href='/a45/export' class='btn-secondary' style='margin:0;display:inline-block'>Export CSV</a></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:14px 0'>{card('Today', _money(per['today']), _col(per['today']))}{card('This Week', _money(per['week']), _col(per['week']))}{card('This Month', _money(per['month']), _col(per['month']))}{card('Shown', f"{s['n']} • {s['win']:.0f}% WR • {s['net_r']:+.2f}R")}</div>
<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px'>{chip('all','All')}{chip('today','Today')}{chip('week','Week')}{chip('month','Month')}{chip('year','Year')}</div>
<div class='table-card'><table><tr><th>Closed (UTC)</th><th>Pair</th><th>Side</th><th>Fill</th><th>Exit</th><th>Result</th><th>R</th><th>P/L</th></tr>{rows}</table></div></div>"""
        return layout(content, "A45 Journal")

    @app.route("/a45/export")
    def a45_export():
        if not _me(): return redirect("/login")
        import io, csv
        from flask import Response
        out = io.StringIO(); w = csv.writer(out); w.writerow(["Closed (UTC)", "Symbol", "Side", "Fill", "Exit", "Result", "R", "PnL"])
        for r in user_journal(ctx, _me()): w.writerow([str(r.get("closed", ""))[:16].replace("T", " "), r["symbol"], "BUY" if r["side"] == 1 else "SELL", r["fill"], r["exit"], r["reason"], r["r"], r["pnl"]])
        return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment;filename=agent45_journal.csv"})

    @app.route("/a45/test")
    def a45_test():
        if not _me(): return redirect("/login")
        email = _me(); chat = str((ctx.load_json(ctx.TG, dict) or {}).get(email, {}).get("chat_id", "") or "")
        if not chat: return redirect("/a45/settings?test=nolink")
        st = ctx.load_json(ctx.STATE, dict) or {}; us = get_settings(ctx, email)
        px = float((st.get("last_px") or {}).get("XAUUSD") or 3700.0); risk = round(px * 0.0008, 2)
        sc = SYM.get("XAUUSD") or {"name": "XAUUSD", "contract_size": 100.0}
        sid = f"TEST-{int(time.time())}"
        msg = "🧪 TEST SIGNAL - not a real trade\n" + signal_message(sc, 1, px, round(px - risk, 2), round(px + 3 * risk, 2), risk, us["balance"], us["risk_pct"], cost_pct_for("XAUUSD", px))
        ok = ctx.send(chat, msg, signal_buttons(sid))
        return redirect("/a45/settings?test=" + ("ok" if ok else "fail"))

    @app.route("/a45/clear")
    def a45_clear():
        if not _me(): return redirect("/login")
        email = _me(); st = ctx.load_json(ctx.STATE, dict) or {}; n = 0
        for sid, o in list((st.get("open") or {}).items()):
            (o.get("takers") or {}).pop(email, None)
            keep = [r for r in o["recipients"] if r["email"] != email]
            if len(keep) != len(o["recipients"]): n += 1
            if keep: o["recipients"] = keep
            else: st["open"].pop(sid, None)
        ctx.save_json(ctx.STATE, st)
        return redirect("/a45")

    _SIG_CACHE = {}
    @app.route("/a45/signals")
    def a45_signals():
        if not _me(): return redirect("/login")
        email = _me(); us = get_settings(ctx, email); st = ctx.load_json(ctx.STATE, dict) or {}; now = time.time()
        rows = ""; used_credit = 0
        bs = _BUDGET() if _BUDGET else {}
        day0 = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d"); calls = st.setdefault("calls", {})
        day_left = int(bs.get("daily_limit", 800) * A45_DAILY_SHARE) - calls.get(day0, 0)
        for n in us["symbols"]:
            sc = SYM.get(n)
            if not sc: continue
            if not market_open(n, now):
                rows += f"<tr><td style='font-weight:700'>{esc(n)}</td><td colspan=5 style='color:#7c6fa3'>Market closed - Agent 45 scans again when it opens</td></tr>"; continue
            hit = _SIG_CACHE.get(n)
            if hit and now - hit[0] < 60: cs = hit[1]; err = None
            elif day_left - used_credit <= 0: cs, err = (hit[1] if hit else None), "Agent 45's share of today's data credits is used"
            else:
                try: cs = fetch_candles(sc); _SIG_CACHE[n] = (now, cs); used_credit += 1; err = None
                except Exception as e: cs, err = (hit[1] if hit else None), str(e)[:90]
            if not cs or len(cs) < 60:
                rows += f"<tr><td style='font-weight:700'>{esc(n)}</td><td colspan=5 style='color:#fbbf24'>No data right now{(' - ' + esc(err)) if err else ''}</td></tr>"; continue
            ex = explain(cs, cost_pct_for(n, cs[-1][4]))
            blk = news_blocked(st, sc, now)
            bias = {1: "🟢 Up", -1: "🔴 Down", 0: "⚪ Flat"}[ex["bias"]]; trend = "🟢 Up" if ex["trend"] > 0 else "🔴 Down"
            rsi_txt = "-" if ex["rsi"] is None else f"{ex['rsi']:.0f}"
            cf = f"{ex['cost_frac']*100:.0f}% of stop" if ex["cost_frac"] is not None else "-"
            if blk: act = f"<span style='color:#fbbf24;font-size:11px'>📰 News pause: {esc(blk)}</span>"
            elif ex["side"]: act = f"<span class='pill pill-win'>✅ {'BUY' if ex['side']==1 else 'SELL'} ready</span>"
            else: act = f"<span style='color:#7c6fa3;font-size:11px;white-space:normal;display:inline-block;max-width:380px;line-height:1.35'>{esc(ex['reason'])}</span>"
            rows += f"<tr><td style='font-weight:700'>{esc(n)}<div style='font-size:9px;color:#7c6fa3'>{fp(ex['price'])}</div></td><td>{bias}</td><td>{trend}</td><td>{rsi_txt}</td><td>{cf}</td><td>{act}</td></tr>"
        if used_credit:
            calls[day0] = calls.get(day0, 0) + used_credit; ctx.save_json(ctx.STATE, st)
        note = alert("🔒 Agent 45 is still being tested - this page shows what it sees right now, but it will not send you signals yet.", "info") if LOCKED else ""
        content = f"""<div style='max-width:1600px;margin:0 auto;padding:14px'>{note}
<div class='table-card'><div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px'><div><h2 style='font-size:16px;font-weight:800;margin:0'>⚡ Scalp Scan - your Agent 45 pairs</h2></div><a href='/a45/signals' style='background:var(--panel-2);border:1px solid var(--border);color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-size:11px'>↻ Refresh</a></div>
<table><tr><th>Pair</th><th>5m trend</th><th>1m trend</th><th>RSI</th><th>Cost</th><th>Status</th></tr>{rows or "<tr><td colspan=6 style='color:#7c6fa3;text-align:center;padding:20px'>Pick pairs in A45 Settings.</td></tr>"}</table>
</div></div>"""
        return layout(content, "A45 All Signals")

    @app.route("/a45/settings", methods=["GET", "POST"])
    def a45_settings():
        if not _me(): return redirect("/login")
        email = _me(); msg = ""
        if request.method == "POST" and not LOCKED:
            ns = {"enabled": request.form.get("enabled") == "yes", "balance": request.form.get("balance", 1000), "risk_pct": request.form.get("risk_pct", 1),
                  "max_per_day": request.form.get("max_per_day", 20), "symbols": [x for x in request.form.getlist("symbols") if x in SYM],
                  "sessions": [x for x in request.form.getlist("sessions") if x in ALL_SESSIONS] or list(ALL_SESSIONS), "smooth": request.form.get("smooth") == "yes", "wave_test": request.form.get("wave_test") != "no"}
            tmp = {**DEFAULT_SETTINGS, **ns}
            try: tmp["balance"] = max(10.0, float(tmp["balance"]))
            except (TypeError, ValueError): tmp["balance"] = 1000.0
            try: tmp["risk_pct"] = max(0.1, min(float(tmp["risk_pct"]), 5.0))
            except (TypeError, ValueError): tmp["risk_pct"] = 1.0
            try: tmp["max_per_day"] = max(1, min(int(float(tmp["max_per_day"])), 50))
            except (TypeError, ValueError): tmp["max_per_day"] = 20
            tmp["symbols"] = tmp["symbols"][:A45_MAX_SYMBOLS_PER_USER] or list(DEFAULT_SETTINGS["symbols"])
            save_settings(ctx, email, tmp); msg = alert("Saved ✅ (these settings only affect Agent 45 - your Agent 35 settings are untouched).", "success")
        tq = request.args.get("test")
        if tq == "ok": msg = alert("🧪 Test signal sent to your Telegram - press TOOK ENTRY on it to see how the buttons work (nothing is tracked).", "success")
        elif tq == "fail": msg = alert("The test could not be sent - check your Telegram link.", "error")
        elif tq == "nolink": msg = alert("Link your Telegram first (Agent 35 settings), then press Test again.", "error")
        us = get_settings(ctx, email)
        if LOCKED: msg = alert("🔒 Agent 45 is still being tested and tuned, so it cannot be switched on yet. Your Agent 35 signals are not affected.", "error")
        boxes = "".join(f"<label style='display:flex;gap:8px;align-items:center;margin:6px 0'><input type='checkbox' name='symbols' value='{s['name']}' {'checked' if s['name'] in us['symbols'] else ''}> {esc(s['label'])}</label>" for s in SYMBOLS)
        inp = "width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0e0820;color:white;border:1px solid #2d1f52;box-sizing:border-box"
        content = f"""<div style='max-width:640px;margin:0 auto;padding:14px'>{msg}
<form method='POST'><fieldset {'disabled' if LOCKED else ''} style='border:0;padding:0;margin:0;opacity:{0.5 if LOCKED else 1}'>
<div class='card'><div class='card-title'>Agent 45 scalping</div><select name='enabled' style='{inp}'><option value='no' {'selected' if not us['enabled'] else ''}>⚪ Off</option><option value='yes' {'selected' if us['enabled'] else ''}>⚡ On - send me scalps on Telegram</option></select></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Scalp account size (USD)</div><input name='balance' type='number' step='1' min='10' value='{us['balance']:g}' style='{inp}'></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Risk per scalp (%)</div><input name='risk_pct' type='number' step='0.1' min='0.1' max='5' value='{us['risk_pct']:g}' style='{inp}'></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Max scalp signals per day</div><input name='max_per_day' type='number' min='1' max='50' value='{us['max_per_day']}' style='{inp}'></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Pairs (up to {A45_MAX_SYMBOLS_PER_USER})</div><div style='display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:2px 10px'>{boxes}</div></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Sessions</div><div style='display:flex;flex-direction:column;gap:8px;margin-top:10px'>{"".join(f"<label style='display:flex;align-items:center;gap:8px;background:#0e0820;border:1px solid #2d1f52;padding:10px 12px;border-radius:10px;font-size:12px'><input type='checkbox' name='sessions' value='{nm}' {'checked' if nm in us['sessions'] else ''}> <b>{nm}</b> <span style='color:#7c6fa3'>{(SESSION_HOURS_UTC[nm][0]+2)%24:02d}:00-{(SESSION_HOURS_UTC[nm][1]+2)%24:02d}:00 SAST</span></label>" for nm in ALL_SESSIONS)}</div></div>
<div class='card' style='margin-top:12px'><div class='card-title'>🧪 Wave test signals</div><select name='wave_test' style='{inp}'><option value='yes' {'selected' if us.get('wave_test', True) else ''}>🧪 On - send up to 2 labelled test scalps a day against the 5-minute trend (half risk)</option><option value='no' {'selected' if not us.get('wave_test', True) else ''}>⚪ Off - normal signals only</option></select></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Smooth mode</div><select name='smooth' style='{inp}'><option value='no' {'selected' if not us['smooth'] else ''}>⚪ Off (recommended)</option><option value='yes' {'selected' if us['smooth'] else ''}>🔒 On - tell me when to move my stop</option></select></div>
<button type='submit' style='width:100%;padding:14px;border:0;border-radius:12px;background:linear-gradient(135deg,var(--accent),var(--accent-2));color:white;font-weight:800;margin-top:12px'>Save Agent 45 settings</button></fieldset></form>
<a href='/a45/test' style='display:block;text-align:center;padding:13px;border-radius:12px;border:1px solid #a855f7;color:#d8b4fe;text-decoration:none;font-weight:700;margin-top:12px'>🧪 Send me a test signal</a>
</div>"""
        return layout(content, "A45 Settings")
