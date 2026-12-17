"""
smc_tags.py - two small, read-only "test tags" for the signals. They NEVER block or change a signal; they only add a label
that is shown in Telegram and saved in the journal, so live results can be compared (tagged vs not tagged).

  Agent 45 : "inside a live 1-minute order block"
  Agent 35 : "4-hour swing structure agrees with the trade direction"

Both use standard smart-money-concepts building blocks (swing pivots, a close beyond the last swing = a structure break,
the order block = the lowest/highest candle between that swing and the break, mitigated when price wicks through it).
Everything is causal: a value at bar i only uses bars <= i.
"""
import math

NAN = float("nan")


def _atr_rma(h, l, c, n):
    """Wilder ATR; NaN until n bars exist."""
    out = [NAN] * len(c)
    if len(c) < n: return out
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    a = sum(tr[:n]) / n; out[n - 1] = a
    for i in range(n, len(c)):
        a = (a * (n - 1) + tr[i]) / n; out[i] = a
    return out


def _roll(vals, size, fn):
    """fn over the last `size` values ending at each index (NaN until full)."""
    out = [NAN] * len(vals)
    for i in range(size - 1, len(vals)): out[i] = fn(vals[i - size + 1:i + 1])
    return out


class _Pivot:
    __slots__ = ("cur", "crossed", "bar")

    def __init__(self): self.cur = NAN; self.crossed = False; self.bar = -1


def analyse(o, h, l, c, swing_len=50, internal_len=5, atr_len=200, want_zones=True):
    """Returns (swing_trend_per_bar, zones). zones = list of dicts {bias, hi, lo, born, dead} for INTERNAL order blocks
    (dead = bar index where price wicked through it, or None while it is still live)."""
    n = len(c)
    atr = _atr_rma(h, l, c, atr_len)
    big = [(not math.isnan(atr[i])) and (h[i] - l[i]) >= 2 * atr[i] for i in range(n)]
    ph = [l[i] if big[i] else h[i] for i in range(n)]        # high-volatility candles are flipped so a spike never becomes the block
    pl = [h[i] if big[i] else l[i] for i in range(n)]
    hi_ = {s: _roll(h, s, max) for s in (swing_len, internal_len)}
    lo_ = {s: _roll(l, s, min) for s in (swing_len, internal_len)}
    leg = {swing_len: 0, internal_len: 0}
    piv = {("s", "h"): _Pivot(), ("s", "l"): _Pivot(), ("i", "h"): _Pivot(), ("i", "l"): _Pivot()}
    trend = {"s": 0, "i": 0}
    prev_level = {k: NAN for k in piv}
    swing_trend = [0] * n
    zones = []; live = []
    for i in range(n):
        for kind, size in (("s", swing_len), ("i", internal_len)):
            if i < size: continue
            new_high = h[i - size] > hi_[size][i]
            new_low = l[i - size] < lo_[size][i]
            old = leg[size]
            if new_high: leg[size] = 0
            elif new_low: leg[size] = 1
            if leg[size] != old:
                if leg[size] == 1: p = piv[(kind, "l")]; p.cur = l[i - size]
                else: p = piv[(kind, "h")]; p.cur = h[i - size]
                p.crossed = False; p.bar = i - size
        for kind in ("i", "s"):
            ph_p, pl_p = piv[(kind, "h")], piv[(kind, "l")]
            # an internal break only counts when its level differs from the matching swing level
            ok_up = (ph_p.cur != piv[("s", "h")].cur) if kind == "i" else True
            ok_dn = (pl_p.cur != piv[("s", "l")].cur) if kind == "i" else True
            pv = prev_level[(kind, "h")]
            if (not math.isnan(ph_p.cur)) and (not math.isnan(pv)) and c[i] > ph_p.cur and c[i - 1] <= pv and not ph_p.crossed and ok_up:
                ph_p.crossed = True; trend[kind] = 1
                if kind == "i" and want_zones and ph_p.bar >= 0 and i > ph_p.bar:
                    seg = pl[ph_p.bar:i]; k = ph_p.bar + seg.index(min(seg))
                    z = {"bias": 1, "hi": ph[k], "lo": pl[k], "born": i, "dead": None}; zones.append(z); live.append(z)
            pv = prev_level[(kind, "l")]
            if (not math.isnan(pl_p.cur)) and (not math.isnan(pv)) and c[i] < pl_p.cur and c[i - 1] >= pv and not pl_p.crossed and ok_dn:
                pl_p.crossed = True; trend[kind] = -1
                if kind == "i" and want_zones and pl_p.bar >= 0 and i > pl_p.bar:
                    seg = ph[pl_p.bar:i]; k = pl_p.bar + seg.index(max(seg))
                    z = {"bias": -1, "hi": ph[k], "lo": pl[k], "born": i, "dead": None}; zones.append(z); live.append(z)
        if live:
            keep = []
            for z in live:
                gone = (h[i] > z["hi"]) if z["bias"] == -1 else (l[i] < z["lo"])
                if gone: z["dead"] = i
                else: keep.append(z)
            live = keep
        prev_level = {k: p.cur for k, p in piv.items()}
        swing_trend[i] = trend["s"]
    return swing_trend, zones


# ---------------------------------------------------------------- Agent 45
def a45_in_order_block(candles, side, price, tol):
    """candles: [(t, o, h, l, c, v), ...] closed 1-minute candles. True when a live order block that points the same way as the
    trade (bullish block for a BUY, bearish for a SELL) sits within `tol` (price units) of `price`."""
    if len(candles) < 260: return False
    o = [x[1] for x in candles]; h = [x[2] for x in candles]; l = [x[3] for x in candles]; c = [x[4] for x in candles]
    _t, zones = analyse(o, h, l, c, 50, 5, 200, True)
    for z in zones:
        if z["dead"] is None and z["bias"] == side and z["lo"] - tol <= price <= z["hi"] + tol: return True
    return False


# ---------------------------------------------------------------- Agent 35
def h4_swing_trend(h4):
    """h4: list of dicts with open/high/low/close, oldest first, CLOSED candles only. +1 / -1 / 0 (unknown)."""
    if not h4 or len(h4) < 120: return 0
    o = [float(x["open"]) for x in h4]; h = [float(x["high"]) for x in h4]; l = [float(x["low"]) for x in h4]; c = [float(x["close"]) for x in h4]
    t, _z = analyse(o, h, l, c, 50, 5, 200, False)
    return t[-1]
