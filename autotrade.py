"""
AUTO-TRADE (demo-first): lets a user connect an MT5 account so Agent 35 / Agent 45 signals are placed automatically.

How it fits the existing site
  * Nothing here changes how signals are found or sent. app.py and agent45.py call on_signal() AFTER a signal was delivered to the user's Telegram.
  * Broker link = MetaApi (metaapi.cloud). The trading password is sent to MetaApi ONCE when the account is created and is NEVER stored by us
    (we keep only the MetaApi account id, login number and server name).
  * Real (live) accounts stay blocked until the site owner sets AUTOTRADE_LIVE=1. Demo accounts work straight away.
  * AUTOTRADE_PROVIDER=paper runs a built-in simulator instead of MetaApi (for testing the screens/logic with no account and no token).

Environment:  METAAPI_TOKEN (required for real MetaApi use), METAAPI_REGION (default new-york), AUTOTRADE_LIVE (default 0), AUTOTRADE_PROVIDER (metaapi|paper)
Cron:         /cron/autotrade-tick?secret=CRON_SECRET  every minute (trailing stops, daily limits, status refresh)
"""
import os, json, time, math, re
from datetime import datetime, timezone
import requests
from flask import request, session, redirect, jsonify

FILE = "autotrade.json"
PROV_HOST = "https://mt-provisioning-api-v1.agiliumtrade.agiliumtrade.ai"
LOG_MAX = 60

DEFAULTS = {
    "enabled": False,            # master switch: bot may open new trades
    "paused": False,             # "Pause new entries" - open trades keep being managed
    "agent35": True, "agent45": True, "include_wave": False,   # wave tests are experiments that lost in back-tests: never auto-traded unless the user opts in
    "lot_mode": "fixed",         # fixed = the lot you set per pair | risk = lot sized from your real balance and the risk % below
    "lot_default": 0.01, "lots": {},   # per-pair lots, e.g. {"XAUUSD": 0.01}
    "risk_pct": 1.0,
    "tp_split": 1,               # 1 = one position to the full target | 2 or 3 = that many positions at spaced targets, last one at the full target
    "trail": False,              # off by default: in testing, forced trailing cut profit on gold, so it is the user's choice
    "daily_loss_usd": 0.0, "daily_profit_usd": 0.0,   # 0 = no limit
    "max_open": 4,
    "max_slip": 0.25,            # skip the trade if price already moved more than this share of the stop distance from the signal price
    "suffix": "",                # broker symbol suffix, e.g. ".m" or "+"
}
SYM_ALIASES = {"BTCUSD": ["BTCUSD", "BTCUSDT"], "ETHUSD": ["ETHUSD"], "NAS100": ["NAS100", "USTEC", "US100"], "SPX500": ["SPX500", "US500"], "US30": ["US30", "DJ30"], "USOIL": ["USOIL", "WTI", "XTIUSD"]}


def _now(): return datetime.now(timezone.utc)
def _day(): return _now().strftime("%Y-%m-%d")


# ───────────────────────────── brokers ─────────────────────────────
class BrokerError(Exception): pass


class MetaApiBroker:
    """Thin REST client for one MetaApi account (docs: metaapi.cloud/docs/client)."""
    name = "metaapi"

    def __init__(self, token, account_id, region="new-york"):
        self.t, self.id = token, account_id
        self.base = f"https://mt-client-api-v1.{region}.agiliumtrade.ai/users/current/accounts/{account_id}"
        self.h = {"auth-token": token, "Content-Type": "application/json", "Accept": "application/json"}

    def _req(self, method, path, body=None, timeout=15):
        try:
            r = requests.request(method, self.base + path, headers=self.h, json=body, timeout=timeout)
        except requests.RequestException as e:
            raise BrokerError(f"cannot reach MetaApi: {type(e).__name__}")
        if r.status_code in (401, 403): raise BrokerError("MetaApi rejected the token")
        if r.status_code == 404: raise BrokerError("account not found or not deployed yet")
        if r.status_code >= 400:
            try: msg = r.json().get("message", r.text[:120])
            except Exception: msg = r.text[:120]
            raise BrokerError(f"MetaApi {r.status_code}: {msg}")
        try: return r.json()
        except Exception: return {}

    def info(self): return self._req("GET", "/account-information")
    def positions(self): return self._req("GET", "/positions") or []
    def spec(self, sym): return self._req("GET", f"/symbols/{sym}/specification")
    def price(self, sym): return self._req("GET", f"/symbols/{sym}/current-price")
    def symbols(self): return self._req("GET", "/symbols") or []

    def trade(self, body):
        res = self._req("POST", "/trade", body, timeout=25)
        code = res.get("stringCode") or ""
        if code not in ("TRADE_RETCODE_DONE", "TRADE_RETCODE_PLACED", "ERR_NO_ERROR", "TRADE_RETCODE_DONE_PARTIAL", ""):
            raise BrokerError(f"{code}: {res.get('message', '')}"[:160])
        return res

    def open(self, sym, side, vol, sl, tp, comment):
        return self.trade({"actionType": "ORDER_TYPE_BUY" if side == 1 else "ORDER_TYPE_SELL", "symbol": sym, "volume": vol, "stopLoss": sl, "takeProfit": tp, "comment": comment[:26]})

    def modify(self, pid, sl=None, tp=None):
        b = {"actionType": "POSITION_MODIFY", "positionId": str(pid)}
        if sl is not None: b["stopLoss"] = sl
        if tp is not None: b["takeProfit"] = tp
        return self.trade(b)

    def close(self, pid): return self.trade({"actionType": "POSITION_CLOSE_ID", "positionId": str(pid)})


class PaperBroker:
    """In-memory simulator with the same interface (state kept per account id in a module dict). Prices come from set_price()."""
    name = "paper"
    STATE = {}

    def __init__(self, account_id):
        self.s = PaperBroker.STATE.setdefault(account_id, {"balance": 10000.0, "px": {}, "pos": [], "n": 0, "realised": 0.0})

    @classmethod
    def set_price(cls, account_id, sym, bid, ask=None):
        s = cls.STATE.setdefault(account_id, {"balance": 10000.0, "px": {}, "pos": [], "n": 0, "realised": 0.0}); s["px"][sym] = (bid, ask if ask is not None else bid)
        for p in list(s["pos"]):                     # stops/targets fire on price updates
            if p["symbol"] != sym: continue
            px = bid if p["type"] == "POSITION_TYPE_BUY" else (ask if ask is not None else bid); d = 1 if p["type"] == "POSITION_TYPE_BUY" else -1
            hit_sl = p["stopLoss"] and ((px <= p["stopLoss"]) if d == 1 else (px >= p["stopLoss"]))
            hit_tp = p["takeProfit"] and ((px >= p["takeProfit"]) if d == 1 else (px <= p["takeProfit"]))
            if hit_sl or hit_tp:
                ex = p["stopLoss"] if hit_sl else p["takeProfit"]
                s["balance"] += (ex - p["openPrice"]) * d * p["volume"] * 100; s["realised"] += (ex - p["openPrice"]) * d * p["volume"] * 100; s["pos"].remove(p)
            else: p["currentPrice"] = px; p["profit"] = (px - p["openPrice"]) * d * p["volume"] * 100

    def info(self):
        fl = sum(p.get("profit", 0) for p in self.s["pos"]); return {"balance": self.s["balance"], "equity": self.s["balance"] + fl, "currency": "USD", "tradeMode": "ACCOUNT_TRADE_MODE_DEMO", "login": 0}
    def positions(self): return [dict(p) for p in self.s["pos"]]
    def spec(self, sym): return {"minVolume": 0.01, "maxVolume": 50, "volumeStep": 0.01, "contractSize": 100 if sym.startswith("XAU") else 100000, "digits": 3 if "JPY" in sym else 2 if sym.startswith("XAU") else 5}
    def symbols(self): return list(self.s["px"].keys())
    def price(self, sym):
        if sym not in self.s["px"]: raise BrokerError("no price")
        b, a = self.s["px"][sym]; return {"bid": b, "ask": a}
    def open(self, sym, side, vol, sl, tp, comment):
        b, a = self.price(sym).values(); px = a if side == 1 else b; self.s["n"] += 1
        self.s["pos"].append({"id": str(self.s["n"]), "symbol": sym, "type": "POSITION_TYPE_BUY" if side == 1 else "POSITION_TYPE_SELL", "volume": vol, "openPrice": px, "stopLoss": sl, "takeProfit": tp, "comment": comment, "currentPrice": px, "profit": 0.0})
        return {"stringCode": "TRADE_RETCODE_DONE", "positionId": str(self.s["n"])}
    def modify(self, pid, sl=None, tp=None):
        for p in self.s["pos"]:
            if p["id"] == str(pid):
                if sl is not None: p["stopLoss"] = sl
                if tp is not None: p["takeProfit"] = tp
                return {"stringCode": "TRADE_RETCODE_DONE"}
        raise BrokerError("position not found")
    def close(self, pid):
        for p in list(self.s["pos"]):
            if p["id"] == str(pid):
                d = 1 if p["type"] == "POSITION_TYPE_BUY" else -1; x = p.get("currentPrice", p["openPrice"]); pnl = (x - p["openPrice"]) * d * p["volume"] * 100
                self.s["balance"] += pnl; self.s["realised"] += pnl; self.s["pos"].remove(p); return {"stringCode": "TRADE_RETCODE_DONE"}
        raise BrokerError("position not found")


def unlocked(email=None):
    """Auto-Trade is LOCKED for everyone (coming soon, $200/month add-on) until the owner sets AUTOTRADE_UNLOCKED=1. The admin account can always open it for testing."""
    return os.getenv("AUTOTRADE_UNLOCKED", "0") == "1" or email == "admin@agent35.com"


def provider(): return (os.getenv("AUTOTRADE_PROVIDER") or "metaapi").lower()
def live_allowed(): return os.getenv("AUTOTRADE_LIVE", "0") == "1"


def get_broker(cfg):
    if provider() == "paper": return PaperBroker(cfg.get("account_id") or "paper")
    tok = os.getenv("METAAPI_TOKEN")
    if not tok: raise BrokerError("the site owner has not added METAAPI_TOKEN yet")
    return MetaApiBroker(tok, cfg["account_id"], cfg.get("region") or os.getenv("METAAPI_REGION") or "new-york")


def provision(name, login, password, server):
    """Create the MT5 account at MetaApi. The password goes to MetaApi only and is not kept by us. Returns (account_id, region)."""
    if provider() == "paper": return f"paper-{login}", "paper"
    tok = os.getenv("METAAPI_TOKEN")
    if not tok: raise BrokerError("the site owner has not added METAAPI_TOKEN yet")
    body = {"name": name[:60] or f"A35-{login}", "type": "cloud-g2", "login": str(login), "password": password, "server": server, "platform": "mt5", "magic": 35045, "application": "MetaApi"}
    try:
        r = requests.post(PROV_HOST + "/users/current/accounts", headers={"auth-token": tok, "Content-Type": "application/json"}, json=body, timeout=30)
    except requests.RequestException as e:
        raise BrokerError(f"cannot reach MetaApi: {type(e).__name__}")
    if r.status_code >= 400:
        try: j = r.json(); msg = j.get("message", "") + " " + "; ".join(str(d.get("message", "")) for d in (j.get("details") or []) if isinstance(d, dict))
        except Exception: msg = r.text[:150]
        raise BrokerError(f"MetaApi could not add the account ({r.status_code}): {msg.strip()[:200]}")
    j = r.json(); return j.get("id"), (j.get("region") or os.getenv("METAAPI_REGION") or "new-york")


def provision_status(account_id):
    if provider() == "paper": return {"state": "DEPLOYED", "connectionStatus": "CONNECTED"}
    tok = os.getenv("METAAPI_TOKEN")
    try:
        r = requests.get(f"{PROV_HOST}/users/current/accounts/{account_id}", headers={"auth-token": tok}, timeout=15)
        j = r.json() if r.status_code < 400 else {}
        return {"state": j.get("state", "?"), "connectionStatus": j.get("connectionStatus", "?"), "region": j.get("region")}
    except Exception: return {"state": "?", "connectionStatus": "?"}


def remove_account(account_id):
    if provider() == "paper": return True
    tok = os.getenv("METAAPI_TOKEN")
    try: return requests.delete(f"{PROV_HOST}/users/current/accounts/{account_id}", headers={"auth-token": tok}, timeout=20).status_code < 400
    except Exception: return False


# ───────────────────────────── helpers ─────────────────────────────
def _round_vol(v, spec):
    step = float(spec.get("volumeStep") or 0.01); mn = float(spec.get("minVolume") or 0.01); mx = float(spec.get("maxVolume") or 100)
    v = math.floor(v / step + 1e-9) * step; v = max(mn, min(mx, v)); return round(v, 8 if step < 1e-4 else 4)


def _digits(spec, price):
    d = spec.get("digits")
    if isinstance(d, int): return d
    return 5 if price < 20 else 3 if price < 500 else 2


def resolve_symbol(broker, sym, suffix=""):
    """Broker symbol for one of our names: tries NAME+suffix, NAME, aliases, then any broker symbol starting with the name."""
    try: allsyms = [s if isinstance(s, str) else s.get("symbol", "") for s in broker.symbols()]
    except Exception: allsyms = []
    names = SYM_ALIASES.get(sym, [sym])
    cands = [n + suffix for n in names] + names
    for c in cands:
        if c in allsyms: return c
    for n in names:
        for s in allsyms:
            if s.upper().startswith(n.upper()): return s
    return (sym + suffix) if not allsyms else None


def risk_lot(sym, entry, sl, balance, risk_pct, spec, currency="USD"):
    """Lot from the real balance: loss at the stop = balance x risk%. Supports USD-quoted pairs/metals/crypto and USDxxx pairs; others return None (fixed lot is used)."""
    if currency != "USD": return None
    cs = float(spec.get("contractSize") or 0)
    if not cs: return None
    dist = abs(entry - sl)
    if dist <= 0: return None
    s = sym.upper()
    if s.endswith("USD") or s.startswith("XAU") or s.startswith("XAG") or s.endswith("USDT"): per_lot = dist * cs
    elif s.startswith("USD"): per_lot = dist * cs / entry
    else: return None
    return (balance * risk_pct / 100.0) / per_lot if per_lot > 0 else None


class Store:
    def __init__(self, load_json, save_json, base_dir):
        self.lj, self.sj, self.path = load_json, save_json, os.path.join(base_dir, FILE)
    def all(self): return self.lj(self.path, dict) or {}
    def get(self, email):
        a = self.all().get(email)
        return a
    def put(self, email, cfg):
        d = self.all(); d[email] = cfg; self.sj(self.path, d)


def log(cfg, msg):
    cfg.setdefault("log", []).append({"t": _now().strftime("%m-%d %H:%M"), "m": msg}); del cfg["log"][:-LOG_MAX]


# ───────────────────────────── engine ─────────────────────────────
def day_state(cfg, info):
    """Start-of-day balance (UTC) used for the daily loss limit / profit target."""
    d = cfg.get("day") or {}
    if d.get("date") != _day():
        d = {"date": _day(), "start_balance": float(info.get("balance", 0)), "halt": ""}
        cfg["day"] = d
    return d


def check_limits(cfg, info):
    """Returns '' if new trades are allowed, else the reason. Daily loss counts floating loss too (equity), the profit target counts only closed profit (balance)."""
    d = day_state(cfg, info)
    loss = d["start_balance"] - float(info.get("equity", info.get("balance", 0)))
    gain = float(info.get("balance", 0)) - d["start_balance"]
    if cfg.get("daily_loss_usd", 0) > 0 and loss >= cfg["daily_loss_usd"]: d["halt"] = f"daily loss limit reached (-${loss:,.2f})"
    elif cfg.get("daily_profit_usd", 0) > 0 and gain >= cfg["daily_profit_usd"]: d["halt"] = f"daily profit target reached (+${gain:,.2f})"
    return d.get("halt", "")


def plan_positions(side, entry, sl, tp, vol_total, n, spec):
    """Split into up to n positions; targets at equal steps of the reward, the last one at the full signal target. Falls back to fewer positions if the lot is too small to split."""
    mn = float(spec.get("minVolume") or 0.01); step = float(spec.get("volumeStep") or 0.01)
    n = max(1, min(3, int(n)))
    while n > 1 and vol_total / n < mn - 1e-9: n -= 1
    base = _round_vol(vol_total / n, spec); vols = [base] * n
    reward = tp - entry
    return [{"vol": vols[k], "tp": entry + reward * (k + 1) / n, "k": k + 1} for k in range(n)]


def on_signal(ctx, email, source, signal_id, sym, side, entry, sl, tp, plan_lot=None, wave=False):
    """Called by app.py / agent45.py right after a signal was delivered. Returns a short status string (also saved to the user's log). Never raises."""
    try:
        cfg = ctx.store.get(email)
        if not unlocked(email): return "locked"
        if not cfg or not cfg.get("account_id") or not cfg.get("enabled"): return "off"
        if cfg.get("paused"): return "paused"
        if source == "A35" and not cfg.get("agent35", True): return "agent35 off"
        if source == "A45" and not cfg.get("agent45", True): return "agent45 off"
        if wave and not cfg.get("include_wave", False): return "wave test not auto-traded"
        if not cfg.get("demo", True) and not live_allowed(): return "live blocked"
        br = get_broker(cfg); info = br.info()
        halt = check_limits(cfg, info)
        if halt:
            log(cfg, f"{sym}: skipped, {halt}"); ctx.store.put(email, cfg); return halt
        pos = [p for p in br.positions() if str(p.get("comment", "")).startswith(("A35", "A45"))]
        if len({str(p.get("comment", ""))[:12] for p in pos}) >= int(cfg.get("max_open", 4)): log(cfg, f"{sym}: skipped, max open trades reached"); ctx.store.put(email, cfg); return "max open"
        bsym = resolve_symbol(br, sym, cfg.get("suffix", ""))
        if not bsym: log(cfg, f"{sym}: not found at your broker (set the symbol suffix)"); ctx.store.put(email, cfg); return "no symbol"
        if any(p.get("symbol") == bsym and (1 if p.get("type") == "POSITION_TYPE_BUY" else -1) == side and str(p.get("comment", "")).startswith(("A35", "A45")) for p in pos):
            log(cfg, f"{sym}: skipped, you already hold this trade"); ctx.store.put(email, cfg); return "duplicate"
        spec = br.spec(bsym); px = br.price(bsym); cur = float(px["ask"] if side == 1 else px["bid"])
        risk = abs(entry - sl)
        if risk <= 0 or ((sl >= cur) if side == 1 else (sl <= cur)): log(cfg, f"{sym}: skipped, price already past the stop"); ctx.store.put(email, cfg); return "past stop"
        if abs(cur - entry) > cfg.get("max_slip", 0.25) * risk or (((tp - cur) * side) <= 0):
            log(cfg, f"{sym}: skipped, price moved {abs(cur-entry):.5g} away from the signal price (limit {cfg.get('max_slip',0.25)*risk:.5g})")
            ctx.store.put(email, cfg); return "slippage"
        vol = None
        if cfg.get("lot_mode") == "risk": vol = risk_lot(sym, cur, sl, float(info.get("balance", 0)), float(cfg.get("risk_pct", 1)), spec, info.get("currency", "USD"))
        if vol is None: vol = float((cfg.get("lots") or {}).get(sym, cfg.get("lot_default", 0.01)))
        vol = _round_vol(vol, spec)
        dg = _digits(spec, cur)
        legs = plan_positions(side, cur, sl, tp, vol, cfg.get("tp_split", 1), spec)
        tag = ("A35" if source == "A35" else "A45")
        opened = []
        for lg in legs:
            res = br.open(bsym, side, lg["vol"], round(sl, dg), round(lg["tp"], dg), f"{tag}-{str(signal_id)[-8:]}-{lg['k']}")
            opened.append({"pid": str(res.get("positionId") or res.get("orderId") or ""), "k": lg["k"], "vol": lg["vol"]})
        cfg.setdefault("trades", []).append({"sid": str(signal_id), "src": source, "sym": sym, "bsym": bsym, "side": side, "entry": cur, "sl": sl, "risk": abs(cur - sl), "tp": tp, "legs": opened, "stage": 0, "at": _now().isoformat()})
        del cfg["trades"][:-80]
        msg = f"{'BUY' if side == 1 else 'SELL'} {bsym} {sum(x['vol'] for x in legs):g} lots in {len(legs)} position{'s' if len(legs) > 1 else ''} @ ~{cur:.5g}, SL {sl:.5g}, TP {tp:.5g}"
        log(cfg, msg); ctx.store.put(email, cfg)
        if ctx.notify: ctx.notify(email, f"🤖 Auto-trade placed: {msg}" + (" (demo account)" if cfg.get("demo", True) else ""))
        return "placed"
    except BrokerError as e:
        try:
            cfg = ctx.store.get(email) or {}; log(cfg, f"{sym}: could not trade - {e}"); ctx.store.put(email, cfg)
            if ctx.notify: ctx.notify(email, f"⚠️ Auto-trade could not place {sym}: {e}")
        except Exception: pass
        return f"error: {e}"
    except Exception as e:
        print(f"[AUTOTRADE] on_signal {type(e).__name__}: {e}")
        return f"error: {type(e).__name__}"


def manage(ctx, email, cfg):
    """One tick for one user: refresh daily state, enforce limits, trail stops. Returns a small dict for the status page / cron."""
    br = get_broker(cfg); info = br.info()
    out = {"balance": info.get("balance"), "equity": info.get("equity"), "moved": 0}
    halt = check_limits(cfg, info)
    if halt and not cfg["day"].get("told"):
        cfg["day"]["told"] = True; log(cfg, f"New trades paused for today: {halt}")
        if ctx.notify: ctx.notify(email, f"⏸ Auto-trade: {halt}. No new trades until tomorrow (UTC). Open trades keep running.")
    if cfg.get("trail"):
        pos = {str(p.get("id")): p for p in br.positions()}
        for tr in cfg.get("trades", []):
            r = tr.get("risk") or 0
            if r <= 0: continue
            s = tr["side"]
            for lg in tr["legs"]:
                p = pos.get(lg["pid"])
                if not p: continue
                cur = float(p.get("currentPrice") or 0)
                if not cur: continue
                prog = (cur - tr["entry"]) * s / r                    # profit in R
                want = None
                if prog >= 2.0 and lg.get("st", 0) < 2: want, st = tr["entry"] + s * 1.0 * r, 2
                elif prog >= 1.0 and lg.get("st", 0) < 1: want, st = tr["entry"] + s * 0.05 * r, 1
                if want is None: continue
                cur_sl = float(p.get("stopLoss") or 0)
                if cur_sl and ((want <= cur_sl) if s == 1 else (want >= cur_sl)): lg["st"] = st; continue
                try:
                    dg = 5 if cur < 20 else 3 if cur < 500 else 2
                    br.modify(lg["pid"], sl=round(want, dg)); lg["st"] = st; out["moved"] += 1
                    log(cfg, f"{tr['sym']}: stop moved to {'breakeven' if st == 1 else '+1R'}")
                except BrokerError as e: log(cfg, f"{tr['sym']}: could not move stop - {e}")
    return out


def emergency_stop(ctx, email, cfg):
    br = get_broker(cfg); n = 0
    for p in br.positions():
        if str(p.get("comment", "")).startswith(("A35", "A45")):
            try: br.close(p["id"]); n += 1
            except BrokerError as e: log(cfg, f"close failed: {e}")
    cfg["enabled"] = False; cfg["paused"] = False; log(cfg, f"EMERGENCY STOP: closed {n} bot position(s) and switched the bot off")
    return n


# ───────────────────────────── web ─────────────────────────────
class Ctx:
    def __init__(self, load_json, save_json, base_dir, notify=None):
        self.store = Store(load_json, save_json, base_dir); self.notify = notify


def _esc(s):
    import html; return html.escape(str(s), quote=True)


def _f(form, k, d, lo=None, hi=None):
    try: v = float(form.get(k, d))
    except Exception: v = d
    if lo is not None: v = max(lo, v)
    if hi is not None: v = min(hi, v)
    return v


def register(app, ctx, layout, cron_ok, symbols=("XAUUSD", "USDJPY", "EURUSD", "GBPUSD", "BTCUSD")):
    S = ctx.store

    def me(): return session.get("user")

    @app.route("/autotrade")
    @app.route("/auto-trade")
    def autotrade_page():
        if not me(): return redirect("/login")
        email = me(); cfg = S.get(email) or {}; msg = request.args.get("m", "")
        if not unlocked(email): return layout(_locked_html(), "Auto-Trade", is_admin=False)
        body = _page_html(cfg, msg, email, symbols)
        return layout(body, "Auto-Trade", is_admin=(email == "admin@agent35.com"))

    @app.route("/autotrade/connect", methods=["POST"])
    def autotrade_connect():
        if not me(): return redirect("/login")
        if not unlocked(me()): return redirect("/autotrade")
        email = me(); f = request.form
        login = re.sub(r"\D", "", f.get("login", "")); server = f.get("server", "").strip(); pw = f.get("password", "")
        kind = f.get("kind", "demo")
        if not login or not server or not pw: return redirect("/autotrade?m=Fill+in+account+number,+server+and+password")
        if kind == "live" and not live_allowed(): return redirect("/autotrade?m=Live+accounts+are+not+switched+on+yet.+Please+connect+a+DEMO+account+first")
        old = S.get(email) or {}
        if old.get("account_id"):
            try: remove_account(old["account_id"])
            except Exception: pass
        try: aid, region = provision(f.get("nickname") or f"A35 {email.split('@')[0]}", login, pw, server)
        except BrokerError as e: return redirect("/autotrade?m=" + requests.utils.quote(str(e)))
        pw = None
        cfg = {**DEFAULTS, **{k: v for k, v in old.items() if k in DEFAULTS}}
        cfg.update(account_id=aid, region=region, login=login, server=server, demo=(kind != "live"), nickname=f.get("nickname", "")[:30], connected_at=_now().isoformat(), trades=[], log=[], enabled=False)
        log(cfg, "Account added. Waiting for the connection (can take a minute or two)."); S.put(email, cfg)
        return redirect("/autotrade?m=Account+added.+Wait+for+Connected,+then+press+Start")

    @app.route("/autotrade/save", methods=["POST"])
    def autotrade_save():
        if not me(): return redirect("/login")
        if not unlocked(me()): return redirect("/autotrade")
        email = me(); cfg = S.get(email)
        if not cfg: return redirect("/autotrade")
        f = request.form
        cfg["agent35"] = f.get("agent35") == "on"; cfg["agent45"] = f.get("agent45") == "on"; cfg["include_wave"] = f.get("include_wave") == "on"; cfg["trail"] = f.get("trail") == "on"
        cfg["lot_mode"] = "risk" if f.get("lot_mode") == "risk" else "fixed"
        cfg["lot_default"] = _f(f, "lot_default", 0.01, 0.01, 5.0); cfg["risk_pct"] = _f(f, "risk_pct", 1.0, 0.1, 5.0)
        cfg["lots"] = {s: _f(f, "lot_" + s, cfg["lot_default"], 0.01, 5.0) for s in symbols}
        cfg["tp_split"] = int(_f(f, "tp_split", 1, 1, 3)); cfg["max_open"] = int(_f(f, "max_open", 4, 1, 10))
        cfg["daily_loss_usd"] = _f(f, "daily_loss_usd", 0, 0, 1e6); cfg["daily_profit_usd"] = _f(f, "daily_profit_usd", 0, 0, 1e6)
        cfg["max_slip"] = _f(f, "max_slip", 0.25, 0.05, 1.0); cfg["suffix"] = re.sub(r"[^A-Za-z0-9._+#-]", "", f.get("suffix", ""))[:8]
        if cfg.get("day"): cfg["day"]["halt"] = ""; cfg["day"]["told"] = False        # new limits apply straight away
        S.put(email, cfg); return redirect("/autotrade?m=Settings+saved")

    @app.route("/autotrade/action", methods=["POST"])
    def autotrade_action():
        if not me(): return redirect("/login")
        if not unlocked(me()): return redirect("/autotrade")
        email = me(); cfg = S.get(email)
        if not cfg: return redirect("/autotrade")
        a = request.form.get("a", ""); m = "Done"
        try:
            if a == "start":
                st = provision_status(cfg["account_id"])
                if st.get("connectionStatus") != "CONNECTED": m = "Not connected yet (" + str(st.get("connectionStatus")) + "). Try again in a minute"
                else:
                    info = get_broker(cfg).info(); mode = str(info.get("tradeMode", "")).upper()
                    if "REAL" in mode and not live_allowed(): m = "This looks like a REAL account. Live trading is not switched on yet - use a demo account"
                    elif "DEMO" not in mode and mode and cfg.get("demo", True) and "REAL" in mode: m = "Account type mismatch"
                    else:
                        cfg["demo"] = "REAL" not in mode; cfg["enabled"] = True; cfg["paused"] = False; log(cfg, "Bot started"); m = "Bot started"
            elif a == "stop": cfg["enabled"] = False; log(cfg, "Bot stopped (open trades are left running)"); m = "Bot stopped. Trades already open were left running"
            elif a == "pause": cfg["paused"] = True; log(cfg, "New entries paused"); m = "New entries paused"
            elif a == "resume": cfg["paused"] = False; log(cfg, "New entries resumed"); m = "Resumed"
            elif a == "emergency": n = emergency_stop(ctx, email, cfg); m = f"Emergency stop: {n} position(s) closed, bot is off"
            elif a == "disconnect":
                try: emergency_stop(ctx, email, cfg)
                except Exception: pass
                remove_account(cfg["account_id"]); S.put(email, {k: v for k, v in cfg.items() if k in DEFAULTS}); return redirect("/autotrade?m=Account+disconnected")
        except BrokerError as e: m = f"Could not do that: {e}"
        S.put(email, cfg); return redirect("/autotrade?m=" + requests.utils.quote(m))

    @app.route("/autotrade/status")
    def autotrade_status():
        if not me(): return jsonify({"error": "login"}), 401
        if not unlocked(me()): return jsonify({"connected": False, "locked": True})
        cfg = S.get(me())
        if not cfg or not cfg.get("account_id"): return jsonify({"connected": False})
        out = {"connected": True, "enabled": cfg.get("enabled"), "paused": cfg.get("paused"), "demo": cfg.get("demo", True), "halt": (cfg.get("day") or {}).get("halt", ""), "conn": provision_status(cfg["account_id"]).get("connectionStatus")}
        if out["conn"] == "CONNECTED":
            try:
                br = get_broker(cfg); i = br.info()
                out.update(balance=i.get("balance"), equity=i.get("equity"), currency=i.get("currency"))
                out["positions"] = [{"sym": p.get("symbol"), "type": "BUY" if "BUY" in str(p.get("type")) else "SELL", "vol": p.get("volume"), "open": p.get("openPrice"), "sl": p.get("stopLoss"), "tp": p.get("takeProfit"), "pnl": p.get("profit")}
                                    for p in br.positions() if str(p.get("comment", "")).startswith(("A35", "A45"))]
            except BrokerError as e: out["error"] = str(e)
        return jsonify(out)

    @app.route("/cron/autotrade-tick")
    def autotrade_tick():
        if not cron_ok(): return jsonify({"error": "bad secret"}), 403
        res = {}
        for email, cfg in list(S.all().items()):
            if not cfg.get("account_id") or not (cfg.get("enabled") or cfg.get("trades")): continue
            try: res[email] = manage(ctx, email, cfg); S.put(email, cfg)
            except BrokerError as e: res[email] = {"error": str(e)}
            except Exception as e: res[email] = {"error": type(e).__name__}
        return jsonify({"users": len(res), "detail": res})


def _locked_html():
    return """<div style='max-width:620px;margin:40px auto;padding:14px;text-align:center'>
<div style='background:#111a2b;border:1px solid #f59e0b55;border-radius:16px;padding:28px 20px'>
<div style='font-size:40px'>🔒</div><h2 style='margin:8px 0'>Auto-Trade is coming soon</h2>
<div style='color:#94a3b8;font-size:13px;line-height:1.7;margin-bottom:14px'>Connect your MT5 account and let Agent 35 and Agent 45 place their signals for you automatically, with daily loss limits, split take-profits, trailing stops and a one-tap emergency stop.</div>
<div style='font-size:26px;font-weight:900;color:#fbbf24'>$200 <span style='font-size:13px;color:#94a3b8;font-weight:500'>/ month add-on</span></div>
<div style='font-size:12px;color:#64748b;margin:8px 0 16px'>Currently in private testing on demo accounts.</div>
<a href='/plans' class='btn-secondary' style='display:inline-block'>See plans</a></div></div>"""


def _page_html(cfg, msg, email, symbols):
    e = _esc
    banner = f"<div style='background:#10b98122;border:1px solid #10b981;border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13px'>{e(msg)}</div>" if msg else ""
    live_note = "" if live_allowed() else "<div style='font-size:12px;color:#f59e0b;margin-top:6px'>Demo accounts only for now. Live accounts open after the demo test period.</div>"
    sim = "<div style='background:#f59e0b22;border:1px solid #f59e0b;border-radius:10px;padding:8px 12px;margin-bottom:12px;font-size:12px'>SIMULATION MODE: no real broker is connected, trades are paper trades.</div>" if provider() == "paper" else ""
    inp = "width:100%;padding:9px;border-radius:8px;border:1px solid #334155;background:#0b1220;color:#e2e8f0;margin:4px 0 10px;box-sizing:border-box"
    card = "background:#111a2b;border:1px solid #1e293b;border-radius:14px;padding:16px;margin-bottom:14px"
    why = ("<div style='font-size:12px;color:#94a3b8;line-height:1.5'>Your trading password is passed to the broker-link service (MetaApi) once and is not saved on this site. "
           "Tip: use a demo account. Never share a password for an account holding money you cannot afford to lose. Auto-trading is experimental - the signals are still being proven.</div>")
    if not cfg.get("account_id"):
        body = f"""<div style='max-width:760px;margin:0 auto;padding:14px'>{banner}{sim}
<h2 style='margin:4px 0 4px'>Auto-Trade</h2><div style='color:#94a3b8;font-size:13px;margin-bottom:14px'>Connect your MT5 account and Agent 35 / Agent 45 will place their signals for you automatically.</div>
<div style='{card}'><b>Step 1 - Connect MT5</b>
<form method='post' action='/autotrade/connect' style='margin-top:10px'>
<label style='font-size:12px'>Account number</label><input name='login' inputmode='numeric' placeholder='e.g. 12345678' style='{inp}' required>
<label style='font-size:12px'>Broker server</label><input name='server' placeholder='e.g. ICMarkets-Demo' style='{inp}' required>
<label style='font-size:12px'>Trading password</label><input name='password' type='password' autocomplete='off' style='{inp}' required>
<label style='font-size:12px'>Account type</label><select name='kind' style='{inp}'><option value='demo'>Demo</option><option value='live'>Live (not open yet)</option></select>
<label style='font-size:12px'>Nickname (optional)</label><input name='nickname' maxlength='30' style='{inp}'>
<button class='btn-primary' style='width:100%'>Connect</button></form>{live_note}<div style='margin-top:10px'>{why}</div></div></div>"""
        return body
    # connected
    lots = cfg.get("lots") or {}
    lot_rows = "".join(f"<div><label style='font-size:11px;color:#94a3b8'>{s}</label><input name='lot_{s}' value='{lots.get(s, cfg.get('lot_default', 0.01))}' inputmode='decimal' style='{inp}'></div>" for s in symbols)
    chk = lambda k, d=False: "checked" if cfg.get(k, d) else ""
    sel = lambda k, v, d=None: "selected" if str(cfg.get(k, d)) == str(v) else ""
    st_txt = "Running" if cfg.get("enabled") and not cfg.get("paused") else "Paused (no new entries)" if cfg.get("enabled") else "Stopped"
    logs = "".join(f"<div style='font-size:12px;color:#94a3b8;padding:3px 0;border-bottom:1px solid #1e293b'><span style='color:#64748b'>{e(x['t'])}</span> {e(x['m'])}</div>" for x in reversed(cfg.get("log", [])[-15:])) or "<div style='font-size:12px;color:#64748b'>Nothing yet.</div>"
    act = lambda a, label, cls="btn-secondary", extra="": f"<form method='post' action='/autotrade/action' style='display:inline'><input type='hidden' name='a' value='{a}'><button class='{cls}' style='margin:3px;{extra}'>{label}</button></form>"
    buttons = (act("stop", "Stop bot") + act("pause", "Pause new entries") if cfg.get("enabled") and not cfg.get("paused") else
               act("resume", "Resume entries", "btn-primary") + act("stop", "Stop bot") if cfg.get("enabled") else act("start", "Start bot", "btn-primary"))
    buttons += act("emergency", "EMERGENCY STOP", "btn-secondary", "background:#ef4444;color:white;border-color:#ef4444;font-weight:800")
    return f"""<div style='max-width:900px;margin:0 auto;padding:14px'>{banner}{sim}
<h2 style='margin:4px 0 12px'>Auto-Trade</h2>
<div style='{card}'><div style='display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px'><div><b>{e(cfg.get('nickname') or 'MT5 account')}</b> <span style='color:#94a3b8;font-size:12px'>#{e(cfg.get('login'))} · {e(cfg.get('server'))} · {'DEMO' if cfg.get('demo', True) else 'LIVE'}</span></div><div id='at-state' style='font-weight:800'>{st_txt}</div></div>
<div id='at-live' style='margin-top:10px;font-size:13px;color:#94a3b8'>Checking connection...</div><div style='margin-top:10px'>{buttons}</div></div>
<div style='{card}'><b>Open bot trades</b><div id='at-pos' style='margin-top:8px;font-size:13px;color:#94a3b8'>-</div></div>
<form method='post' action='/autotrade/save'><div style='{card}'><b>Which agents</b><div style='margin:8px 0;font-size:13px'>
<label><input type='checkbox' name='agent35' {chk('agent35', True)}> Agent 35</label> &nbsp; <label><input type='checkbox' name='agent45' {chk('agent45', True)}> Agent 45</label> &nbsp;
<label><input type='checkbox' name='include_wave' {chk('include_wave')}> Also trade the experimental wave tests (not recommended)</label></div></div>
<div style='{card}'><b>Trade size</b>
<div style='display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px'><div><label style='font-size:12px'>Sizing</label><select name='lot_mode' style='{inp}'><option value='fixed' {sel('lot_mode','fixed','fixed')}>Fixed lot per pair</option><option value='risk' {sel('lot_mode','risk')}>% of my balance at risk</option></select></div>
<div><label style='font-size:12px'>Risk % (when using % mode)</label><input name='risk_pct' value='{cfg.get('risk_pct', 1.0)}' inputmode='decimal' style='{inp}'></div></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px'><div><label style='font-size:11px;color:#94a3b8'>Default lot</label><input name='lot_default' value='{cfg.get('lot_default', 0.01)}' inputmode='decimal' style='{inp}'></div>{lot_rows}</div>
<div style='font-size:11px;color:#64748b'>0.01 is the smallest lot. Gold (XAUUSD) risks roughly $40-65 per trade at 0.01 on Agent 35 signals, so use a cent account or a bigger balance for gold.</div></div>
<div style='{card}'><b>Take-profit and trade management</b>
<div style='display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px'><div><label style='font-size:12px'>Positions per signal</label><select name='tp_split' style='{inp}'><option value='1' {sel('tp_split',1,1)}>1 - full target</option><option value='2' {sel('tp_split',2)}>2 - split targets</option><option value='3' {sel('tp_split',3)}>3 - split targets</option></select></div>
<div><label style='font-size:12px'>Max open trades</label><input name='max_open' value='{cfg.get('max_open', 4)}' inputmode='numeric' style='{inp}'></div></div>
<label style='font-size:13px'><input type='checkbox' name='trail' {chk('trail')}> Trail profits (stop to breakeven at +1R, then +1R at +2R)</label>
<div style='font-size:11px;color:#64748b;margin-top:4px'>Off by default: in our gold tests forced trailing cut total profit. Try it on demo before using it.</div></div>
<div style='{card}'><b>Daily limits (UTC day, USD)</b>
<div style='display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px'><div><label style='font-size:12px'>Daily loss limit (0 = none)</label><input name='daily_loss_usd' value='{cfg.get('daily_loss_usd', 0)}' inputmode='decimal' style='{inp}'></div>
<div><label style='font-size:12px'>Daily profit target (0 = none)</label><input name='daily_profit_usd' value='{cfg.get('daily_profit_usd', 0)}' inputmode='decimal' style='{inp}'></div></div>
<div style='font-size:11px;color:#64748b'>When reached, no new trades open until tomorrow. Trades already open keep running.</div></div>
<div style='{card}'><b>Advanced</b>
<div style='display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px'><div><label style='font-size:12px'>Broker symbol suffix (e.g. .m)</label><input name='suffix' value='{e(cfg.get('suffix', ''))}' style='{inp}'></div>
<div><label style='font-size:12px'>Skip if price moved more than (share of stop)</label><input name='max_slip' value='{cfg.get('max_slip', 0.25)}' inputmode='decimal' style='{inp}'></div></div></div>
<button class='btn-primary' style='width:100%;margin-bottom:14px'>Save settings</button></form>
<div style='{card}'><b>Activity</b><div style='margin-top:8px'>{logs}</div></div>
<div style='{card}'>{act('disconnect', 'Disconnect this account', 'btn-secondary', 'color:#ef4444')}<div style='font-size:11px;color:#64748b'>Closes the bot's open positions and removes the connection.</div></div></div>
<script>
async function atTick(){{try{{const r=await fetch('/autotrade/status');const j=await r.json();const L=document.getElementById('at-live');
if(!j.connected)return;let t='Connection: '+(j.conn||'?');if(j.balance!=null)t+=' · Balance '+Number(j.balance).toFixed(2)+' · Equity '+Number(j.equity).toFixed(2)+' '+(j.currency||'');if(j.halt)t+=' · '+j.halt;if(j.error)t+=' · '+j.error;L.textContent=t;
const P=document.getElementById('at-pos');const ps=j.positions||[];P.innerHTML=ps.length?ps.map(p=>'<div style="padding:4px 0;border-bottom:1px solid #1e293b">'+p.type+' '+p.sym+' '+p.vol+' lots @ '+p.open+' · SL '+(p.sl||'-')+' · TP '+(p.tp||'-')+' · P&L '+Number(p.pnl||0).toFixed(2)+'</div>').join(''):'No open bot trades.';}}catch(e){{}}}}
atTick();setInterval(atTick,15000);
</script>"""
