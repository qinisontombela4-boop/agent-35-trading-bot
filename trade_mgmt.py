"""
SMOOTH MODE - profit-protection logic for a tracked trade (pure functions, no I/O, unit-testable).

A user who turns Smooth mode on is told when to tighten the stop, in stages that depend on how far the take-profit is:
    * +1R reached        -> move the stop to BREAKEVEN (entry)                    (only if the target is >= 1.8R away)
    * 80% of the way     -> LOCK profit: move the stop to 40% of the way to the target   (only if the target is >= 1.5R away)
        target 2R   : alert at +1.6R, lock +0.8R
        target 2.5R : alert at +2.0R, lock +1.0R
        target 3R   : alert at +2.4R, lock +1.2R
Backtest (293 trades, 8 pairs): losses 61% -> 45%, worst drawdown 17.6R -> 9.5R, total profit +39.6R -> +33.7R.

The same function re-plays the candles to decide the trade's result, assuming the user followed the alerts, so the journal shows
what really happened to a trade managed this way:  WIN (target hit) / LOCKED (stopped at a locked profit) / BE (stopped at entry) / LOSS.
A candle that touches the live stop AND the target is counted as a stop (worst case); a stage reached on a candle only protects the
NEXT candle (we cannot know the order inside one candle).
"""

BE_TRIGGER_R = 1.0
BE_MIN_TARGET_R = 1.8
LOCK_MIN_TARGET_R = 1.5
LOCK_TRIGGER_FRAC = 0.8     # alert when price is 80% of the way to the target...
LOCK_LEVEL_FRAC = 0.4       # ...and move the stop to 40% of the way (it leaves room for a normal pullback before the move continues)


def stage_rules(tp_r):
    """[(trigger_R, lock_R), ...] in the order they trigger. Empty when the target is too close to manage."""
    rules = []
    if tp_r >= BE_MIN_TARGET_R:
        rules.append((BE_TRIGGER_R, 0.0))
    trig = LOCK_TRIGGER_FRAC * tp_r
    if tp_r >= LOCK_MIN_TARGET_R and trig > (rules[-1][0] + 0.05 if rules else 1.05):
        rules.append((round(trig, 2), round(LOCK_LEVEL_FRAC * tp_r, 2)))
    return rules


def manage(entry, sl, tp, is_bull, candles, opened, to_dt, smooth=True):
    """Replay `candles` (oldest first) from `opened`.
    Returns {"outcome": None|"WIN"|"LOSS"|"BE"|"LOCKED", "price": exit price or None, "stage": stages reached,
             "live_sl": current protective stop, "lock_r": R locked at the exit (LOCKED only), "rules": [...]}."""
    entry, sl, tp = float(entry), float(sl), float(tp)
    risk = abs(entry - sl)
    res = {"outcome": None, "price": None, "stage": 0, "live_sl": sl, "lock_r": 0.0, "rules": []}
    if risk <= 0:
        return res
    d = 1.0 if is_bull else -1.0
    tp_r = abs(tp - entry) / risk
    rules = stage_rules(tp_r) if smooth else []
    res["rules"] = rules
    live_sl, stage = sl, 0
    for k in candles:
        kt = to_dt(k)
        if opened and kt and kt < opened:
            continue
        hi, lo = float(k["high"]), float(k["low"])
        hit_sl = (lo <= live_sl) if is_bull else (hi >= live_sl)
        hit_tp = (hi >= tp) if is_bull else (lo <= tp)
        if hit_sl:
            res.update(price=live_sl, stage=stage, live_sl=live_sl)
            if stage == 0:
                res["outcome"] = "LOSS"
            else:
                lock = rules[stage - 1][1]
                res["outcome"] = "LOCKED" if lock > 0 else "BE"
                res["lock_r"] = lock
            return res
        if hit_tp:
            res.update(outcome="WIN", price=tp, stage=stage, live_sl=live_sl)
            return res
        fav = hi if is_bull else lo
        prog = (fav - entry) * d / risk
        while stage < len(rules) and prog >= rules[stage][0]:
            lock = rules[stage][1]
            live_sl = entry + d * lock * risk
            stage += 1
    res["stage"] = stage
    res["live_sl"] = live_sl
    return res


def stage_message(symbol, is_bull, entry, live_sl, trigger_r, lock_r, tp, dp):
    """Telegram text for a newly reached stage."""
    side = "BUY" if is_bull else "SELL"
    if lock_r <= 0:
        return (f"🔒 {symbol} {side}: price has reached +{trigger_r:.1f}R.\n"
                f"Move your stop loss to BREAKEVEN ({live_sl:.{dp}f}) so this trade can no longer lose.\nTarget still {tp:.{dp}f}.")
    return (f"🔒 {symbol} {side}: price has reached +{trigger_r:.1f}R, close to your target ({tp:.{dp}f}).\n"
            f"Lock in profit: move your stop loss to {live_sl:.{dp}f} (that secures +{lock_r:g}R even if price turns around).")


# ---------------------------------------------------------------------------------------------------------------------
# MARKET-SHIFT GUARD - "the trade was nearly at target and then the market turned (news, reversal)".
# Armed once the trade has run 70% of the way to the target (at least +1R). If price then gives back 85% of that peak profit
# the bot tells the trader to close at market while there is still something left to secure.
# Backtest (266 shipped trades, 11 pairs): win rate 41% -> 47%, total +57.5R -> +58.4R (unchanged), worst drawdown 11.8% -> 15.9%.
# ---------------------------------------------------------------------------------------------------------------------
SHIFT_ARM_FRAC = 0.70
SHIFT_MIN_ARM_R = 1.0
SHIFT_GIVEBACK = 0.85
# Per market type (arm = share of the way to the target the trade must have reached, give-back = share of the peak profit handed back before the alert).
# Re-tested 1 Jan 2027 on 495 trades / 14 pairs: on FOREX an earlier alert (arm at 50% of target, alert after 60% give-back) added +18.6R against +7.0R for the old
# setting and was positive in both halves of the data. On gold and indices ANY earlier alert cost profit (-12R to -15R: their winners often dip and still reach the target)
# so they keep the late setting. Crypto gained too little from earlier to change.
SHIFT_PROFILES = {"forex": (0.50, 0.60), "gold": (0.70, 0.85), "index": (0.70, 0.85), "crypto": (0.70, 0.85)}


def shift_check(entry, sl, tp, is_bull, candles, opened, to_dt, symbol=None):
    """Replay `candles` (oldest first, from `opened`). Returns None, or {"peak_r", "cur_r", "price"} when the guard fires on the
    latest candle's close. Call it only for a trade whose stop/target have NOT been hit."""
    entry, sl, tp = float(entry), float(sl), float(tp)
    risk = abs(entry - sl)
    if risk <= 0:
        return None
    d = 1.0 if is_bull else -1.0
    frac, give = SHIFT_PROFILES.get(asset_class(symbol), (SHIFT_ARM_FRAC, SHIFT_GIVEBACK)) if symbol else (SHIFT_ARM_FRAC, SHIFT_GIVEBACK)
    arm = max(SHIFT_MIN_ARM_R, frac * abs(tp - entry) / risk)
    peak, last = 0.0, None
    for k in candles:
        kt = to_dt(k)
        if opened and kt and kt < opened:
            continue
        fav = float(k["high"]) if is_bull else float(k["low"])
        peak = max(peak, (fav - entry) * d / risk)
        last = k
    if last is None or peak < arm:
        return None
    close = float(last["close"]); cur = (close - entry) * d / risk
    if cur <= peak * (1 - give):
        return {"peak_r": round(peak, 2), "cur_r": round(cur, 2), "price": close}
    return None


# ---------------------------------------------------------------------------------------------------------------------
# SMART PROFIT-LOCK TIPS - advice only. For a trade whose stop is still the ORIGINAL one (Smooth mode off, or the user kept the original stop),
# tell the trader when a profit is big enough that a tighter stop is worth considering. It never changes the journal or the stop.
# Forex arm lowered from 1.5R to 1.0R on 1 Jan 2027 (forex-only re-test: +26.6R vs +19.8R, positive in both halves). Levels differ by market type. Backtest (495 trades, 14 pairs): a forced trailing lock cost profit on gold, indices and crypto (their winners often
# pull back and still reach the target) and helped on forex, so those get a loose lock and forex a tighter one.
#   (arm_R = profit at which the tip starts, give_back = share of the peak profit the suggested stop leaves room for)
# ---------------------------------------------------------------------------------------------------------------------
LOCK_PROFILES = {"forex": (1.0, 0.30), "gold": (2.0, 0.35), "index": (2.0, 0.35), "crypto": (2.0, 0.50)}
LOCK_MIN_STEP_R = 0.3        # a new tip is only sent when the suggested stop improves by at least this much
_INDICES = ("SPX500", "US30", "NAS100", "GER40", "UK100", "FRA40", "ESP35", "ITA40", "JPN225", "AUS200", "USOIL", "UKOIL")
_CRYPTO_T = ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "DOT", "AVAX", "LINK", "MATIC", "LTC")


def asset_class(symbol):
    s = str(symbol).upper()
    if s.startswith("XAU") or s.startswith("XAG"): return "gold"
    if any(s.startswith(c) for c in _CRYPTO_T): return "crypto"
    if s in _INDICES: return "index"
    return "forex"


def smart_lock_tip(symbol, entry, sl, is_bull, candles, opened, to_dt, last_tip_r=0.0):
    """Replay `candles` from `opened` (the trade must still be open). Returns None, or
    {"peak_r", "cur_r", "lock_r", "lock_price"}: a stop level worth considering. Only when the profit passed the arm level for this
    market type, the price is still above the suggested stop, and the suggestion is at least LOCK_MIN_STEP_R better than the last tip."""
    entry, sl = float(entry), float(sl)
    risk = abs(entry - sl)
    if risk <= 0: return None
    arm, give = LOCK_PROFILES[asset_class(symbol)]
    d = 1.0 if is_bull else -1.0
    peak, last = 0.0, None
    for k in candles:
        kt = to_dt(k)
        if opened and kt and kt < opened: continue
        fav = float(k["high"]) if is_bull else float(k["low"])
        peak = max(peak, (fav - entry) * d / risk); last = k
    if last is None or peak < arm: return None
    lock_r = round(peak * (1 - give), 2)
    cur = (float(last["close"]) - entry) * d / risk
    if lock_r < float(last_tip_r or 0) + LOCK_MIN_STEP_R or cur <= lock_r: return None
    return {"peak_r": round(peak, 2), "cur_r": round(cur, 2), "lock_r": lock_r, "lock_price": entry + d * lock_r * risk}


def lock_tip_message(symbol, is_bull, tip, dp):
    side = "BUY" if is_bull else "SELL"
    return (f"💡 PROFIT-LOCK TIP - {symbol} {side}: your trade reached +{tip['peak_r']:.1f}R (now {tip['cur_r']:+.1f}R).\n"
            f"If you want to protect it, a stop around {tip['lock_price']:.{dp}f} would secure about +{tip['lock_r']:.1f}R and still leave room for a normal pullback.\n"
            f"This is a suggestion only. Your original stop and target stay valid, and the bot's journal keeps following them.")


# ---------------------------------------------------------------------------------------------------------------------
# CONTRADICTING TRADES - a new signal that bets against an open trade that is in profit (e.g. BTCUSD SELL open, then EURUSD BUY).
# Each trade is a bet on currencies: BUY EURUSD = +EUR -USD. Two trades contradict when they take opposite sides of the same currency.
# ---------------------------------------------------------------------------------------------------------------------
_FX = {"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "ZAR"}


def exposure(symbol, is_bull):
    """{currency: +1/-1}. Empty for markets this check does not cover (indices, oil)."""
    s = str(symbol).upper(); sg = 1 if is_bull else -1
    if len(s) == 6 and s[:3] in _FX and s[3:] in _FX: return {s[:3]: sg, s[3:]: -sg}
    if s.endswith("USD") and (s.startswith("XAU") or s.startswith("XAG") or any(s.startswith(c) for c in _CRYPTO_T)):
        return {"USD": -sg}
    return {}


def contradiction(sym_open, bull_open, sym_new, bull_new):
    """None, or {"ccy", "weak"}: the currency the two trades disagree on. weak=True when the link is only through USD vs crypto/gold."""
    a, b = exposure(sym_open, bull_open), exposure(sym_new, bull_new)
    for c in a:
        if c in b and a[c] != b[c]:
            weak = asset_class(sym_open) in ("crypto",) or asset_class(sym_new) in ("crypto",)
            return {"ccy": c, "weak": weak}
    return None


def contradiction_message(sym_open, bull_open, cur_r, lock_r, lock_price, sym_new, bull_new, c, dp):
    so, sn = ("BUY" if bull_open else "SELL"), ("BUY" if bull_new else "SELL")
    wk = "\n(The link between crypto and the dollar is looser than between two currency pairs, so treat this as a lighter warning.)" if c["weak"] else ""
    return (f"⚠️ HEADS-UP: the new {sym_new} {sn} signal leans the opposite way on the {c['ccy']} from your open {sym_open} {so}, which is in profit ({cur_r:+.1f}R).\n"
            f"If the market is turning on the {c['ccy']}, that profit could slip away. Consider locking some of it: a stop near {lock_price:.{dp}f} would secure about +{lock_r:.1f}R.{wk}\n"
            f"Suggestion only - nothing is changed for you.")
