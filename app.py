from flask import Flask, request, jsonify, session, redirect, Response
import os, json, hashlib, requests, random, string, csv, io, sys, secrets, smtplib, re, time
import html as _html
from email.mime.text import MIMEText
from urllib.parse import quote
from dotenv import load_dotenv
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()
app = Flask(__name__)

# --- FLASK_SECRET is required, no fallback. A predictable/hardcoded session
# secret lets anyone forge a login session cookie for any user, including admin.
if not os.getenv("FLASK_SECRET"):
    raise RuntimeError(
        "FLASK_SECRET environment variable is not set. "
        "Set it to a long random string before starting the app."
    )
app.secret_key = os.environ["FLASK_SECRET"]

# --- CREATOR_SECRET replaces the old hardcoded "ADMIN35" bypass string.
# If it's not set, the query-param admin bypass is simply disabled — the
# admin can still always get in via normal login as admin@agent35.com.
CREATOR_SECRET = os.getenv("CREATOR_SECRET", "")
if not CREATOR_SECRET:
    print("[WARN] CREATOR_SECRET is not set. The /creator?secret=... bypass "
          "is disabled until you set it (admin login still works normally).",
          file=sys.stderr)

import time
import trading_engine as eng

# Version guard: app.py and the engine file are deployed separately, and a half-updated deploy (new app.py, old engine)
# used to crash every /cron/scan with "no attribute td_budget_status". These wrappers keep the app running if the engine
# file is older, and ENGINE_OUTDATED makes the System Check page say so plainly.
ENGINE_OUTDATED = not all(hasattr(eng, n) for n in ("td_budget_status", "td_budget_available", "cache_fresh"))
if ENGINE_OUTDATED:
    print("[STARTUP] WARNING: smc_trading_engine_v24.py is OLDER than app.py (no data-credit guard). Deploy both files together.", file=sys.stderr)
def td_status():
    if hasattr(eng, "td_budget_status"): return eng.td_budget_status()
    return {"day_utc": None, "calls_today": 0, "daily_limit": 800, "calls_last_minute": 0, "per_minute_limit": 8, "keys": len(getattr(eng, "KEYS", [])),
            "paused": False, "paused_reason": "", "quota_hits_today": 0, "errors_today": 0, "last_error": "engine file is outdated - credits are not being counted"}
def td_available(): return eng.td_budget_available() if hasattr(eng, "td_budget_available") else True
def td_cache_fresh(interval, stored_at, now_ts):
    if hasattr(eng, "cache_fresh"): return eng.cache_fresh(interval, stored_at, now_ts)
    return now_ts - stored_at < {"1h": 3600, "15min": 900}.get(interval, 300)
import news_calendar as nc
try: import trade_mgmt as tm          # Smooth mode (profit-lock alerts) - new file in v25
except Exception as _e: tm = None; print(f"[STARTUP] trade_mgmt.py missing - Smooth mode disabled: {_e}", file=sys.stderr)
try: import pair_learning as pl       # per-pair learning - new file in v25
except Exception as _e: pl = None; print(f"[STARTUP] pair_learning.py missing - pair learning disabled: {_e}", file=sys.stderr)
LEARNING_ON = os.getenv("PAIR_LEARNING", "on").lower() != "off"
# TEST PERIOD: with PAIR_LEARNING_BLOCKS off (the default) pair learning never holds a signal back - every setup is sent (with a "test period" note when the
# bot's record would normally have held it) and the bot learns from the results. Every held-back setup is still tracked as a paper trade and scored.
# Set PAIR_LEARNING_BLOCKS=on to switch the holding back on again once enough results have been gathered.
LEARNING_BLOCKS = os.getenv("PAIR_LEARNING_BLOCKS", "off").lower() == "on"

if not os.getenv("CRON_SECRET"):
    print("[WARN] CRON_SECRET is not set — the /cron/* endpoints (scan, news-check, "
          "daily-reset…) accept requests from anyone. Set CRON_SECRET and put the "
          "same value in your external scheduler's URLs (?secret=...).", file=sys.stderr)

# app.py and news_calendar.py must be deployed TOGETHER. If only one of them
# was uploaded, this flags it loudly on /news and /health instead of failing
# in confusing ways (a stale "Not Configured" page, missing news, etc.).
BUILD_ID = "2026-10-15-lean"
NEWS_MODULE_OK = getattr(nc, "BUILD_ID", None) == BUILD_ID
if not NEWS_MODULE_OK:
    print(f"[WARN] news_calendar.py build is {getattr(nc,'BUILD_ID',None)!r} but app.py expects {BUILD_ID!r} — "
          "upload BOTH app.py and news_calendar.py from the same delivery.", file=sys.stderr)

# FIXED: the UI (settings, dashboard, scan page, journal, pricing, user
# guide, even the Telegram "link your chat" message) hardcoded "Score 5+
# sends" in ~13 separate places. When min_score was lowered to 2 in the
# engine, every one of those copies went stale — the app was telling users
# a signal needs 5+ while actually sending at 2+, which is exactly the kind
# of thing that makes a system feel like it's lying to you. Reading it once
# here and formatting it into every UI string below means this can't drift
# out of sync with the engine again.
MIN_SCORE = eng.DEFAULT_WEIGHTS.get("min_score", 5)
REGULAR_MIN_SCORE = eng.DEFAULT_WEIGHTS.get("regular_min_score", 5)

# --- SUPABASE: persistent storage. Data lives in a Supabase Postgres
# table, entirely outside Render's ephemeral disk, so it survives every
# redeploy automatically — no backup/restore dance needed anymore.
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")

# FIXED: create_client() validates the key's FORMAT client-side and raises
# SupabaseException immediately if it looks malformed — before this file
# even finishes importing. Uncaught, that took the ENTIRE app down (every
# route, every user, a flat 502) just from one bad/truncated/whitespace-
# mangled env var value on the host, even though a working local-file
# fallback already exists for "Supabase not configured at all". A bad
# credential should degrade to that same fallback, loudly, not crash-loop
# the whole service until someone notices and fixes the host's dashboard.
class _SupabaseREST:
    """Talks to Supabase's REST API (PostgREST) directly with `requests`, instead of
    the supabase-py client. That client checks the key's FORMAT before it sends
    anything, and old versions reject Supabase's newer `sb_secret_...` keys as
    "Invalid API key" even though the key is perfectly valid — which is what was
    silently switching this app back to wiped-on-redeploy local files."""
    def __init__(self, url, key):
        url = url.strip().strip('"').strip("'").rstrip("/")
        for tail in ("/rest/v1", "/rest"):
            if url.endswith(tail): url = url[: -len(tail)]
        self.base = url + "/rest/v1/app_data"
        key = key.strip().strip('"').strip("'")
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):  # legacy JWT keys also go in the Authorization header; sb_secret_ keys must NOT
            self.headers["Authorization"] = f"Bearer {key}"

    def get(self, filename):
        """(found, content). Raises on any HTTP/network failure."""
        r = requests.get(self.base, headers=self.headers, params={"select": "content", "filename": f"eq.{filename}"}, timeout=15)
        if r.status_code != 200: raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        rows = r.json()
        return (True, rows[0]["content"]) if rows else (False, None)

    def put(self, filename, content):
        h = {**self.headers, "Prefer": "resolution=merge-duplicates,return=minimal"}
        r = requests.post(self.base, headers=h, params={"on_conflict": "filename"}, data=json.dumps({"filename": filename, "content": content}), timeout=15)
        if r.status_code not in (200, 201, 204): raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")

supabase = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        _sb = _SupabaseREST(SUPABASE_URL, SUPABASE_KEY)
        requests.get(_sb.base, headers=_sb.headers, params={"select": "filename", "limit": "1"}, timeout=15).raise_for_status()
        supabase = _sb
    except Exception as e:
        detail = str(e)
        if "401" in detail or "403" in detail: detail += " — the key was refused: use the secret/service_role key (not the publishable/anon one) from Supabase > Project Settings > API Keys"
        elif "404" in detail: detail += " — the app_data table doesn't exist (run supabase_setup.sql in the Supabase SQL editor) or SUPABASE_URL is wrong"
        print(f"[STARTUP] CRITICAL: Supabase check failed ({detail}). Falling back to local files — "
              "NO persistence across redeploys until this is fixed.", file=sys.stderr)

# Local-file fallback dir, used if Supabase isn't configured OR its
# credentials were rejected above (see the try/except). Once a valid
# SUPABASE_URL and SUPABASE_SERVICE_KEY are in place, this path is never
# touched.
BASE_DIR = "/data" if os.path.exists("/data") else "."

if supabase:
    print("[STARTUP] Supabase storage active — data persists across redeploys.", file=sys.stderr)
else:
    print("[STARTUP] WARNING: Supabase not active — "
          f"falling back to local files under {BASE_DIR}, which will NOT "
          "survive a redeploy on most hosts.", file=sys.stderr)

SCALP_LOCKED = True   # scalp mode is locked while it is being tested (set False to open it again)
MAX_TRACKED = 6  # now PER-USER: how many taken/tracked trades one user can have open at once
MAX_SIGNALS_PER_DAY = 20  # PER-USER cap, resets via /cron/daily-reset or the date rollover
TRADE_EXPIRY_HOURS = {"scalp": 6, "regular": 168}  # per-mode max time a TAKEN trade can sit unresolved
TOOK_WINDOW_MINUTES = 15   # a signal can only be TAKEN within this long after it was sent (after that the market has moved - too late)
PENDING_EXPIRY_HOURS = TOOK_WINDOW_MINUTES / 60.0   # cron clean-up of un-actioned signals (the TOOK button itself enforces the window instantly)
LATE_TOOK_MIN_REWARD = 0.75   # refuse a late TOOK if, from the live price, the reward is under 0.75x the risk (the move already happened)
LATE_TOOK_MIN_STOP_FRAC = 0.5  # ...or if price already travelled over half the way to the stop (entry would be right next to the stop)

AUTH_FILE = os.path.join(BASE_DIR, "auth_users.json")
USERS_FILE = os.path.join(BASE_DIR, "users_data.json")
REFERRAL_FILE = os.path.join(BASE_DIR, "referrals.json")
REF_CODE_FILE = os.path.join(BASE_DIR, "ref_codes.json")
JOURNAL_FILE = os.path.join(BASE_DIR, "journal.json")
TRACK_FILE = os.path.join(BASE_DIR, "tracked_trades.json")  # now keyed by signal_id, each entry owned by one user's email
PENDING_FILE = os.path.join(BASE_DIR, "pending_signals.json")  # sent-but-not-yet-TOOK'd signals, keyed by signal_id
SYSTEM_FILE = os.path.join(BASE_DIR, "system_status.json")
SETTINGS_FILE = os.path.join(BASE_DIR, "user_settings.json")
TG_FILE = os.path.join(BASE_DIR, "telegram_users.json")
TEMP_CHAT_FILE = os.path.join(BASE_DIR, "temp_chats.json")
NEWS_ALERTED_FILE = os.path.join(BASE_DIR, "news_alerted.json")  # event ids already Telegram-alerted, so we don't repeat
DAILY_COUNT_FILE = os.path.join(BASE_DIR, "daily_signal_count.json")
NEWS_CACHE_FILE = os.path.join(BASE_DIR, "news_calendar_cache.json")  # last good calendar, survives restarts
NEWS_CALLS_FILE = os.path.join(BASE_DIR, "news_calls.json")           # every news lean logged + its scored outcome
HEADSUP_FILE = os.path.join(BASE_DIR, "headsup_sent.json")            # "price is approaching an order block" heads-ups already sent (one per setup per day)
SHADOW_FILE = os.path.join(BASE_DIR, "shadow_trades.json")            # private "paper" copies of every engine signal, used only to learn how each pair behaves
PAIR_STATS_FILE = os.path.join(BASE_DIR, "pair_stats.json")           # what the bot has learned per pair (resolved shadow results, in R)
WEEKLOG_FILE = os.path.join(BASE_DIR, "weekly_log.json")              # per user, this week's sent signals and the setups the bot looked at but held back (for the Friday summary)
SMOOTH_DONE_FILE = os.path.join(BASE_DIR, "smooth_resolved.json")      # trades the tracker closed at a moved stop (BE / locked profit): lets a late "I kept my original stop" tap correct the journal
AUTO_DONE_FILE = os.path.join(BASE_DIR, "auto_done.json")     # recent auto-detected results, so "my trade is still open" can undo a false one
REOPEN_LOG_FILE = os.path.join(BASE_DIR, "reopen_log.json")   # audit trail of every undo (shown in reviews so results stay honest)
TG_LINK_FILE = os.path.join(BASE_DIR, "tg_link_tokens.json")          # one-tap Telegram link tokens (30 min, single use)

ALL_SYMBOLS = ["EURUSD","GBPUSD","USDJPY","USDCHF","AUDUSD","USDCAD","NZDUSD","EURJPY","GBPJPY","EURGBP","AUDJPY","CADJPY","CHFJPY","EURCHF","GBPCHF","EURAUD","GBPAUD","EURCAD","GBPCAD","EURNZD","GBPNZD","AUDNZD","AUDCAD","NZDCAD","AUDCHF","NZDJPY","XAUUSD","XAGUSD","XTIUSD","XBRUSD","US30","NAS100","SPX500","GER40","UK100","FRA40","ESP35","ITA40","JPN225","AUS200","BTCUSD","ETHUSD","SOLUSD","BNBUSD","XRPUSD","ADAUSD","DOGEUSD","DOTUSD","AVAXUSD","LINKUSD","MATICUSD","LTCUSD"]
DEFAULT_WATCHLIST = [s for s in ("XAUUSD","SPX500","US30","NAS100","BTCUSD") if s in ALL_SYMBOLS] or ALL_SYMBOLS[:5]   # new-user default: the pairs that make the profit in the backtests (gold + US indices carry it; EURUSD is left out because it loses)
CURRENCY_MAP = {"ZAR":{"symbol":"R","name":"Rand"},"USD":{"symbol":"$","name":"Dollar"},"EUR":{"symbol":"€","name":"Euro"},"GBP":{"symbol":"£","name":"Pound"}}

# ================= STORAGE =================
# Same function names/signatures as before (load_json/save_json), so
# every route elsewhere in this file is untouched. Only the storage
# backend changed: Supabase when configured, local JSON files as a
# fallback for local development without Supabase env vars set.

JOURNAL_RESULTS_PER_USER = 2000     # finished trades (WIN / LOSS / BE ...) kept per user
JOURNAL_NOTES_PER_USER = 150        # "took it", "missed", "expired" lines kept per user (they are only context, and there are 2-3 of them per trade)
_NOTE_STATUSES = ("TOOK", "MISS", "EXPIRED")
def _trim_journal(journal):
    """Keep each user's most recent finished trades, and a smaller number of the 'took / missed / expired' notes. The old rule kept only the last 100 rows of EVERYTHING per user,
    so every new 'took it' line pushed an old finished trade out and the trade count on the dashboard went DOWN (48 -> 46)."""
    rc, nc, keep = {}, {}, []
    for j in reversed(journal):
        e = j.get("email") or "_"; note = j.get("status") in _NOTE_STATUSES
        c, cap = (nc, JOURNAL_NOTES_PER_USER) if note else (rc, JOURNAL_RESULTS_PER_USER)
        c[e] = c.get(e, 0) + 1
        if c[e] <= cap: keep.append(j)
    keep.reverse(); return keep

def _filename(p):
    return os.path.basename(p)

def load_json(p, dt=dict):
    if supabase:
        try:
            try: found, content = supabase.get(_filename(p))
            except Exception: found, content = supabase.get(_filename(p))  # one retry on a transient failure
            return content if found else ({} if dt==dict else [])
        except Exception as e:
            print(f"[SUPABASE READ FAILED] {_filename(p)}: {e}", file=sys.stderr)
            return {} if dt==dict else []
    if not os.path.exists(p): return {} if dt==dict else []
    try:
        with open(p,"r") as f: return json.load(f)
    except: return {} if dt==dict else []

def save_json(p, data):
    if supabase:
        try:
            supabase.put(_filename(p), data)
        except Exception as e:
            print(f"[SUPABASE WRITE FAILED] {_filename(p)}: {e}", file=sys.stderr)
        return
    os.makedirs(os.path.dirname(p) if os.path.dirname(p) else ".", exist_ok=True)
    with open(p,"w") as f: json.dump(data,f,indent=2)

# ================= PASSWORD HASHING (salted, with legacy migration) =================

def hash_pwd_legacy(p): return hashlib.sha256(p.encode()).hexdigest()
def hash_pwd(p): return generate_password_hash(p)

def verify_and_maybe_upgrade_password(auth, email, plain_password):
    """Checks a password against the stored hash. Supports old unsalted
    SHA-256 hashes from before this fix and transparently upgrades them to
    a salted Werkzeug hash on successful login, so no one gets locked out."""
    user = auth.get(email)
    if not user: return False
    stored = user.get("password", "")
    if stored.startswith(("pbkdf2:", "scrypt:", "argon2:")):
        return check_password_hash(stored, plain_password)
    if stored and stored == hash_pwd_legacy(plain_password):
        user["password"] = hash_pwd(plain_password)
        save_json(AUTH_FILE, auth)
        return True
    return False

def ensure_files():
    # No remote_restore() needed anymore — Supabase IS the persistent
    # store, so there's nothing to "restore" on startup; load_json always
    # reads live from it. This just seeds first-run defaults if the row
    # doesn't exist yet (empty table on a brand-new Supabase project).
    # FIXED: checks go through load_json (Supabase-aware) instead of
    # os.path.exists (local-filesystem-only, meaningless once Supabase
    # is the active backend — these would never have seeded correctly).
    if not load_json(AUTH_FILE, dict):
        save_json(AUTH_FILE, {"admin@agent35.com":{"email":"admin@agent35.com","name":"Master Creator","password":hash_pwd("Agent35!"),"account_size":142.0,"total_profit":-1.42,"plan_status":"ACTIVE lifetime - CREATOR","referred_by":"","expires":(datetime.now()+timedelta(days=36500)).isoformat(),"created":datetime.now().isoformat(),"reset_token":None,"reset_token_expires":None,"ref_code":"ADMIN35"}})
    for fp in [USERS_FILE, REFERRAL_FILE, REF_CODE_FILE, SETTINGS_FILE, TG_FILE, TEMP_CHAT_FILE, NEWS_ALERTED_FILE, PENDING_FILE]:
        if not load_json(fp, dict): save_json(fp, {})
    pass   # daily counts are stored per user ({email: {date, count}}); the old global {"date","count"} seed broke /cron/daily-reset
    if not load_json(JOURNAL_FILE, list): save_json(JOURNAL_FILE, [])
    if not load_json(TRACK_FILE, dict): save_json(TRACK_FILE, {})
    if not load_json(SYSTEM_FILE, dict): save_json(SYSTEM_FILE, {"last_scan":None,"total_scans":0,"total_signals":0,"system_up_since":datetime.now().isoformat()})
ensure_files()

if NEWS_MODULE_OK:
    nc.set_persistence(lambda: load_json(NEWS_CACHE_FILE, dict), lambda d: save_json(NEWS_CACHE_FILE, d))

# ---- Ghost sessions after a data reset -------------------------------------
# A login is a signed browser cookie holding the email. If the server's data is
# wiped (redeploy on local-file storage, a reset database), the cookie keeps
# working for an account that no longer exists: the person looks logged in,
# can "link Telegram", but has no account, settings or plan behind it — the
# "it linked but I get nothing" state. Detect it and send them to re-register.
_KNOWN_EMAILS = {"t": 0.0, "emails": set()}

def _account_exists(email):
    now = time.time()
    if email in _KNOWN_EMAILS["emails"] and now - _KNOWN_EMAILS["t"] < 60:
        return True
    auth = load_json(AUTH_FILE, dict)
    if not auth:
        return True  # couldn't read the account list (storage hiccup) — never log everyone out on a failed read
    _KNOWN_EMAILS.update(t=now, emails=set(auth.keys()))
    return email in _KNOWN_EMAILS["emails"]

@app.before_request
def drop_ghost_sessions():
    if request.path.startswith(("/cron/", "/telegram/", "/health", "/static", "/login", "/register", "/forgot", "/reset")):
        return None
    email = session.get("user")
    if email and not _account_exists(email):
        session.clear()
        return redirect("/login?error=" + quote("Your account no longer exists on this server (its data was reset). Please register again, then re-link Telegram."))

# ================= ACCOUNT PROTECTION =================
# No strategy wins every trade; what stops a client "blowing" an account in a bad run is limiting how much any run can cost.
MAX_SYMBOLS_PER_USER = int(os.getenv("MAX_SYMBOLS_PER_USER", "6"))   # watchlist cap: every watched pair costs Twelve Data credits on each scan
SESSION_HOURS_UTC = {"Asia": (0, 9), "London": (8, 17), "New York": (13, 22)}
ALL_SESSIONS = list(SESSION_HOURS_UTC)
MAX_RISK_PERCENT = float(os.getenv("MAX_RISK_PERCENT", "25"))     # hard ceiling per trade
RECOMMENDED_RISK_PERCENT = 1.0                                      # what we tell users to use
MAX_LOSSES_PER_DAY = int(os.getenv("MAX_LOSSES_PER_DAY", "3"))    # after this many stop-outs in one day, no new signals until tomorrow (3: backtest +71% vs +64% at 2, same drawdown)
LOSS_STREAK_PAUSE = int(os.getenv("LOSS_STREAK_PAUSE", "3"))      # this many losses in a row ...
STREAK_COOLOFF_HOURS = int(os.getenv("STREAK_COOLOFF_HOURS", "12"))  # ... pauses new signals for this long after the last loss
SYMBOL_COOLDOWN_HOURS = int(os.getenv("SYMBOL_COOLDOWN_HOURS", "6")) # after a stop-out on a pair, that pair is skipped for this long (no re-entering the same failed setup)

def _journal_results(email):
    out = []
    for j in load_json(JOURNAL_FILE, list):
        if j.get("email") != email or j.get("status") not in ("WIN", "LOSS"): continue
        try: ts = datetime.strptime(f"{j.get('date')} {str(j.get('time', ''))[-5:]}", "%Y-%m-%d %H:%M")
        except Exception: continue
        out.append((ts, j))
    out.sort(key=lambda x: x[0]); return out

MAX_PAUSES_PER_24H = int(os.getenv("MAX_PAUSES_PER_24H", "1"))       # at most this many protection pauses may START in any rolling 24 hours (0 = no limit)
STREAK_WINDOW_HOURS = int(os.getenv("STREAK_WINDOW_HOURS", "24"))     # a "streak" is losses in a row that all fall within this many hours

def _pause_episodes(res):
    """Replay a user's closed trades in order and return every protection pause that would have started: [(start, end, reason)].
    Rules: (1) MAX_LOSSES_PER_DAY stop-outs on one calendar day -> paused until tomorrow; (2) LOSS_STREAK_PAUSE losses in a row, all within
    STREAK_WINDOW_HOURS of each other -> paused STREAK_COOLOFF_HOURS; (3) a pause resets the streak, so the same losses cannot trigger the next pause;
    (4) no more than MAX_PAUSES_PER_24H pauses may start in any rolling 24 hours."""
    eps, streak, per_day = [], [], {}
    for ts, j in res:
        if j.get("status") == "WIN":
            streak = []; continue
        streak = [t for t in streak if (ts - t).total_seconds() <= STREAK_WINDOW_HOURS * 3600] + [ts]
        per_day[ts.date()] = per_day.get(ts.date(), 0) + 1
        if any(s <= ts < e for s, e, _ in eps): continue                      # an open trade closing during a pause: already paused
        if MAX_PAUSES_PER_24H > 0 and sum(1 for s, _, _ in eps if (ts - s).total_seconds() < 86400) >= MAX_PAUSES_PER_24H: continue
        if per_day[ts.date()] >= MAX_LOSSES_PER_DAY:
            end = datetime.combine(ts.date() + timedelta(days=1), datetime.min.time())
            eps.append((ts, end, f"{per_day[ts.date()]} stop-outs today - new signals resume tomorrow")); streak = []
        elif len(streak) >= LOSS_STREAK_PAUSE:
            end = ts + timedelta(hours=STREAK_COOLOFF_HOURS)
            eps.append((ts, end, f"{len(streak)} losses in a row - cooling off until {end.strftime('%H:%M')} server time")); streak = []
    return eps

def protection_status(email, now=None):
    """(blocked, reason). Pauses NEW signals for a user after a bad run; open trades keep being tracked as normal."""
    now = now or datetime.now()
    for s, e, why in _pause_episodes(_journal_results(email)):
        if s <= now < e: return True, why
    return False, ""

def symbol_in_cooldown(email, symbol, now=None):
    now = now or datetime.now()
    return any(j.get("symbol") == symbol and j["status"] == "LOSS" and (now - ts).total_seconds() < SYMBOL_COOLDOWN_HOURS * 3600 for ts, j in _journal_results(email))

def maybe_send_pause_notice(email, chat_id, why):
    """One Telegram note per user per day explaining WHY signals stopped, so a pause never looks like a broken bot."""
    try:
        today = datetime.now().strftime("%Y-%m-%d"); sent = load_json(HEADSUP_FILE, dict); key = f"{email}|PAUSE|{today}"
        if key in sent: return False
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": f"🛑 PROTECTION PAUSE: {why}.\nThe bot is still running - it is deliberately holding back new signals so one bad run can't hurt your account. Your open trades are still tracked."})
        if res.get("ok"): sent[key] = datetime.now().isoformat(); save_json(HEADSUP_FILE, sent); return True
    except Exception as e:
        print(f"[PAUSE NOTICE] {email}: {e}", file=sys.stderr)
    return False

def get_user_settings(email):
    settings = load_json(SETTINGS_FILE, dict)
    default = {"account_size":142.0,"lot_size":0.01,"leverage":"1:500","sessions":list(ALL_SESSIONS),"symbols":DEFAULT_WATCHLIST[:MAX_SYMBOLS_PER_USER],"risk_percent":RECOMMENDED_RISK_PERCENT,"rr_ratio":2.0,"rr_v26":True,"pullback_v25":True,"trade_news":True,"spread_forex":0.7,"spread_gold":0.35,"spread_indices":2.0,"spread_crypto":10.0,"currency":"ZAR","trading_mode":"regular","pullback_trades":True,"smooth_mode":False,"shift_guard":True,"fast_trades":eng.FAST_TRADES_DEFAULT,"allow_over_risk":False,"one_per_group":True,"smart_sizing":True,"profit_lock_tips":True,"halfway_prompt":True,"wave_test":True}
    s = settings.get(email, default)
    if email in settings and "smart_sizing" not in s: s["smart_sizing"] = False      # existing users keep their exact risk until they opt in
    for k,v in default.items():
        if k not in s: s[k]=v
    if "trading_method" in s: s.pop("trading_method",None)
    if not s.get("pullback_v25"):          # one-time: backtests (733 trades, 8 pairs) showed pullbacks lose money -> switched off for everyone; users can turn them back on
        s["pullback_trades"] = False; s["pullback_v25"] = True
    if not s.get("rr_v26"):                # one-time: the tested setup uses 1:2 (backtest 11 pairs: 41% win / +58R with pair learning + pauses; 1:2.5 gave 36% / +41R)
        s["rr_ratio"] = 2.0; s["rr_v26"] = True
    syms = [x for x in (s.get("symbols") or []) if x in ALL_SYMBOLS][:MAX_SYMBOLS_PER_USER]
    s["symbols"] = syms or ALL_SYMBOLS[:MAX_SYMBOLS_PER_USER]          # existing users with a longer list are trimmed to the first 6
    if not s.get("sessions_set") or not [x for x in (s.get("sessions") or []) if x in ALL_SESSIONS]:
        s["sessions"] = list(ALL_SESSIONS)                               # never chose sessions -> signals at any time, as before
    try: s["risk_percent"] = max(0.1, min(float(s.get("risk_percent", 1) or 1), MAX_RISK_PERCENT))
    except (TypeError, ValueError): s["risk_percent"] = 1.0
    try:
        _ftp = float(eng.DEFAULT_WEIGHTS.get("fixed_tp_r") or 0)
    except Exception: _ftp = 0.0
    if SCALP_LOCKED: s["trading_mode"] = "regular"      # scalp is still being tested: nobody can run it for now
    if _ftp > 0:                           # second-bot profile (BOT_PROFILE=balanced|steady): fixed small target, regular mode only
        s["rr_ratio"] = _ftp; s["trading_mode"] = "regular"; s["pullback_trades"] = False
    return s

def get_currency_symbol(code): return CURRENCY_MAP.get(code, CURRENCY_MAP["ZAR"])["symbol"]
def save_user_settings(email, new_settings):
    s = load_json(SETTINGS_FILE, dict); s[email] = new_settings; save_json(SETTINGS_FILE, s)

def _safe_dt(iso_str):
    try: return datetime.fromisoformat(iso_str)
    except Exception: return None

def _all_telegram_chats():
    bot=os.getenv("TELEGRAM_BOT_TOKEN"); main_chat=os.getenv("TELEGRAM_CHAT_ID")
    tg_users=load_json(TG_FILE, dict); all_chats=[]
    if main_chat: all_chats.append(str(main_chat))
    for data in tg_users.values():
        cid=str(data.get("chat_id",""))
        if cid and cid not in all_chats: all_chats.append(cid)
    return bot, all_chats

def _tg_error_text(resp):
    """Turn a Telegram API failure into a message a human can act on."""
    code = resp.get("error_code"); desc = str(resp.get("description", "unknown error")); low = desc.lower()
    hint = ""
    if code == 401: hint = " — the bot token on the server is wrong or revoked (check TELEGRAM_BOT_TOKEN)"
    elif code == 403: hint = " — the bot was blocked or you never pressed Start; open the bot in Telegram and send /start"
    elif code == 400 and "chat not found" in low: hint = " — the linked Chat ID is wrong, or you never sent /start to THIS bot; re-link it"
    elif code == 429: hint = " — Telegram rate limit, try again in a moment"
    return f"Telegram rejected the message ({code}): {desc}{hint}"

def telegram_post(method, payload, timeout=10):
    """One place that talks to the Telegram Bot API. ALWAYS returns a dict:
    {"ok": True, ...telegram response...} on success, or
    {"ok": False, "error": "<readable reason>"} on ANY failure — including the
    case the old code missed, where Telegram answers HTTP 200/400 with
    {"ok": false, "description": ...} and no "error" key, which callers then
    mistook for a successful send."""
    bot = os.getenv("TELEGRAM_BOT_TOKEN")
    if not bot: return {"ok": False, "error": "TELEGRAM_BOT_TOKEN is not set on the server"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{bot}/{method}", json=payload, timeout=timeout)
    except Exception as e:
        return {"ok": False, "error": f"Could not reach Telegram: {e}"}
    try: data = r.json()
    except Exception: return {"ok": False, "error": f"Telegram returned a non-JSON reply (HTTP {r.status_code})"}
    if not isinstance(data, dict) or not data.get("ok"):
        return {"ok": False, "error": _tg_error_text(data if isinstance(data, dict) else {}), "telegram": data}
    return data

def telegram_diagnostics(chat_id):
    """Step-by-step health check of the whole Telegram path. Each entry is
    (label, ok, detail) so the page can show exactly which step breaks."""
    steps = []
    steps.append(("Data storage is persistent", bool(supabase),
                  "Supabase active — users, Telegram links and settings survive redeploys" if supabase else
                  "LOCAL FILES — every redeploy wipes users, Telegram links and settings (this is how links 'disappear'). Set SUPABASE_URL + SUPABASE_SERVICE_KEY"))
    token_set = bool(os.getenv("TELEGRAM_BOT_TOKEN"))
    steps.append(("Bot token set on server", token_set, "TELEGRAM_BOT_TOKEN present" if token_set else "Set TELEGRAM_BOT_TOKEN in Render > Environment"))
    if not token_set: return steps
    me = telegram_post("getMe", {})
    steps.append(("Bot token valid", bool(me.get("ok")), f"@{me['result'].get('username','?')}" if me.get("ok") else me.get("error", "")))
    wh = telegram_post("getWebhookInfo", {})
    if wh.get("ok"):
        info = wh.get("result", {}); url = info.get("url", "")
        detail = url or "NO WEBHOOK SET — /start replies and TOOK/SKIP buttons won't work"
        if info.get("last_error_message"): detail += f" | last Telegram→server error: {info['last_error_message']}"
        steps.append(("Webhook registered", bool(url) and not info.get("last_error_message"), detail))
    else:
        steps.append(("Webhook registered", False, wh.get("error", "")))
    if not chat_id:
        steps.append(("Chat linked", False, "No Chat ID linked to your account — use Link Telegram"))
        return steps
    steps.append(("Chat linked", True, f"Chat ID {chat_id}"))
    plain = telegram_post("sendMessage", {"chat_id": chat_id, "text": "✅ Agent 35 connection test — if you can read this, delivery to this chat works."})
    steps.append(("Plain message delivered", bool(plain.get("ok")), "check your Telegram now" if plain.get("ok") else plain.get("error", "")))
    return steps

_BOT_NAME = {"name": None, "t": 0.0}

def get_bot_username():
    """The bot's @username (needed for one-tap deep links). TELEGRAM_BOT_USERNAME
    overrides; otherwise asks Telegram once an hour."""
    env = os.getenv("TELEGRAM_BOT_USERNAME", "").lstrip("@").strip()
    if env: return env
    if _BOT_NAME["name"] and time.time() - _BOT_NAME["t"] < 3600: return _BOT_NAME["name"]
    me = telegram_post("getMe", {})
    if me.get("ok"):
        _BOT_NAME.update(name=me["result"].get("username"), t=time.time())
        return _BOT_NAME["name"]
    return None

def make_link_token(email):
    """One-time token for the 'Connect with one tap' button: t.me/<bot>?start=link_<token>.
    The webhook turns it into a verified link, so nobody copy-pastes a Chat ID wrong."""
    tokens = load_json(TG_LINK_FILE, dict); now = datetime.now()
    tokens = {k: v for k, v in tokens.items() if _safe_dt(v.get("expires")) and _safe_dt(v["expires"]) > now}
    tok = secrets.token_urlsafe(9)
    tokens[tok] = {"email": email, "expires": (now + timedelta(minutes=30)).isoformat()}
    save_json(TG_LINK_FILE, tokens)
    return tok

def consume_link_token(tok):
    tokens = load_json(TG_LINK_FILE, dict); v = tokens.get(tok)
    if not v: return None
    del tokens[tok]; save_json(TG_LINK_FILE, tokens)
    exp = _safe_dt(v.get("expires"))
    return v.get("email") if exp and exp > datetime.now() else None

def _diagnostics_html(steps):
    rows = "".join(f"<tr><td style='padding:6px 10px'>{'✅' if ok else '❌'}</td><td style='padding:6px 10px;font-weight:700'>{label}</td><td style='padding:6px 10px;color:{'#94a3b8' if ok else '#fca5a5'};font-size:12px;word-break:break-word'>{detail}</td></tr>" for label, ok, detail in steps)
    return f"<table style='width:100%;margin-top:12px;background:#0b1220;border:1px solid #1e293b;border-radius:10px'>{rows}</table>"

def broadcast_telegram(text):
    bot, chats = _all_telegram_chats()
    if not (bot and chats): return
    for chat_id in chats:
        try: requests.post(f"https://api.telegram.org/bot{bot}/sendMessage", json={"chat_id":chat_id,"text":text}, timeout=10)
        except Exception: pass

def get_daily_signal_count(email):
    # FIXED: now per-user. Was a single system-wide counter shared by every
    # user — one busy morning across a handful of users could exhaust the
    # whole day's budget by mid-morning, silencing everyone (including users
    # who personally sent zero signals) until midnight UTC. That was exactly
    # the "no signals after 10:30 SAST" bug.
    d = load_json(DAILY_COUNT_FILE, dict)
    user_entry = d.get(email, {})
    if not isinstance(user_entry, dict): user_entry = {}
    today = datetime.now().strftime("%Y-%m-%d")
    if user_entry.get("date") != today:
        return 0  # previous day's count — self-heals even if the reset cron missed a run
    return user_entry.get("count", 0)

def increment_daily_signal_count(email):
    d = load_json(DAILY_COUNT_FILE, dict)
    today = datetime.now().strftime("%Y-%m-%d")
    user_entry = d.get(email, {})
    if not isinstance(user_entry, dict) or user_entry.get("date") != today:
        user_entry = {"date": today, "count": 0}
    user_entry["count"] = user_entry.get("count", 0) + 1
    d[email] = user_entry
    save_json(DAILY_COUNT_FILE, d)

# ================= PER-USER SIGNAL DELIVERY =================
# A "pending" signal is one that's been sent to a specific user's Telegram
# but not yet acted on. It only becomes a real tracked trade (and therefore
# only starts generating SL/TP outcome notifications) once that SPECIFIC
# user presses "TOOK ENTRY" on THEIR OWN message. Nobody else sees it,
# nobody else's press affects it, and pressing SKIP (or letting it expire)
# means it's simply discarded for that user — nothing gets tracked.

def email_for_chat_id(chat_id):
    tg_users = load_json(TG_FILE, dict)
    for email, data in tg_users.items():
        if str(data.get("chat_id","")) == str(chat_id):
            return email
    return None

def chat_owner_conflict(chat_id, email):
    """If this Telegram chat is already linked to a DIFFERENT account, return that
    account's email (else None). One chat = one account: with two accounts on one
    chat, TOOK/SKIP presses, stop-loss alerts and tracked trades get attributed to
    whichever account is listed first — the other person's signals look 'sent'
    but are never theirs."""
    for other, data in load_json(TG_FILE, dict).items():
        if other != email and str(data.get("chat_id","")) == str(chat_id):
            return other
    return None

def _mask_email(e):
    n, _, d = (e or "").partition("@")
    return (n[:2] + "***@" + d) if d else "another account"

def get_user_chat_id(email):
    tg_users = load_json(TG_FILE, dict)
    return tg_users.get(email, {}).get("chat_id")

def user_tracked_count(email):
    tracked = load_json(TRACK_FILE, dict)
    return sum(1 for v in tracked.values() if v.get("email")==email)

def generate_signal_id():
    return secrets.token_urlsafe(6)

AUTOTRADE_HOOK = None      # set at the bottom of this file when autotrade.py is present

def dispatch_signal_to_user(email, chat_id, symbol, r, user_settings, is_test=False):
    """Sends one signal to one user's Telegram, and stores a pending record
    so the webhook can find it again when they press a button. Returns
    (ok: bool, info: dict) — info holds either the signal_id+telegram result
    or an error reason (e.g. daily cap reached, no valid entry).
    is_test: a connection-test signal — doesn't use up the daily cap, and
    pressing TOOK on it tracks nothing."""
    entry = r.get('entry', 0)
    if not entry or float(entry) == 0:
        return False, {"error": "no entry price"}
    if r.get("wave"):       # WAVE TEST: always half the user's normal risk, no smart sizing, and it does not use up the daily signal cap
        user_settings = {**user_settings, "risk_percent": round(float(user_settings.get("risk_percent", 1) or 1) * WAVE_RISK_MULT, 2), "smart_sizing": False}
    if not is_test and not r.get("wave") and get_daily_signal_count(email) >= MAX_SIGNALS_PER_DAY:
        return False, {"error": "daily signal cap reached"}

    size_note = ""
    if user_settings.get("smart_sizing") and not is_test:
        _base = float(user_settings.get("risk_percent", 1) or 1); _adj = smart_risk_percent(symbol, _base)
        if abs(_adj - _base) > 1e-9:
            user_settings = {**user_settings, "risk_percent": _adj}
            size_note = f"\n\n📐 Smart sizing: {symbol} risk is {_adj:g}% (your setting is {_base:g}%) because {'gold has been the strongest pair in testing' if _adj > _base else 'this pair has a thinner edge'}. Turn it off in Settings if you prefer a flat risk."
    rr = user_settings.get('rr_ratio', 2.0); risk_percent = user_settings.get('risk_percent', 1)
    lot = user_settings.get('lot_size', 0.01); lev = user_settings.get('leverage', '1:500')
    acc = user_settings.get('account_size', 142); curr_sym = get_currency_symbol(user_settings.get("currency","ZAR"))
    mode = user_settings.get("trading_mode", "regular")
    sl, tp, sl_dist, tp_dist, risk_amt, lev_info = build_trade_plan(symbol, r, user_settings)
    # A setup whose smallest lot (0.01) risks more than the user's limit is NO LONGER dropped: it is sent with a loud warning that shows the real
    # % at risk (see build_trade_plan), and the user decides (TOOK / SKIP).
    if lev_info.get('over_risk') and not is_test and not user_settings.get("allow_over_risk", False):
        # This trade would risk MORE than the user's risk % (even the smallest lot is too big for the stop) and they have not opted in to those.
        if r.get("wave"): return False, {"error": "wave test skipped: even the smallest lot would risk more than the (halved) risk setting", "over_risk": True}   # a test is never forced on anyone, and no 'too wide' notice for it
        maybe_send_toowide_notice(email, chat_id, symbol, lev_info.get("actual_risk_pct"), acc, curr_sym, risk_percent)
        return False, {"error": f"skipped: would risk {lev_info.get('actual_risk_pct')}% (your setting is {risk_percent}%) - 'Trades bigger than my risk' is off", "over_risk": True}
    if lev_info.get('structural'): lot = lev_info['effective_lot']; rr = lev_info.get('rr', rr)

    signal_id = generate_signal_id()
    smooth_on = bool(user_settings.get("smooth_mode")) and tm is not None
    footer = size_note
    if r.get("wave"): footer += "\n\n" + WAVE_NOTE.format(kind=r["wave"])
    if r.get("learn_note"): footer += f"\n\n{r['learn_note']}"
    if r.get("fast"): footer += "\n\n⚡ FAST 1:1 TRADE: this setup has little room to a bigger target, so it aims for just 1R. Quicker and wins more often, but each win is smaller. It does not follow your reward-ratio setting."
    if smooth_on:
        try:
            _rules = tm.stage_rules(float(rr))
            if _rules:
                _txt = "stop to breakeven at +1R" + (f", then lock +{_rules[-1][1]:g}R at +{_rules[-1][0]:.1f}R" if len(_rules) > 1 else "")
                footer += f"\n\n🔒 Smooth mode: I'll message you to move your {_txt}."
        except Exception: pass
    try:
        res = send_telegram_pro(chat_id, signal_id, symbol, r.get('score',0), r.get('bias',''), entry, sl, tp, sl_dist, tp_dist, rr, risk_amt, risk_percent, lot, lev, acc, r.get('confluence',''), curr_sym, mode, r.get('rationale',''), lev_info, footer)
    except Exception as e:
        return False, {"error": f"Could not build/send the message: {type(e).__name__}: {e}"}
    # Only a CONFIRMED Telegram delivery gets recorded — a failed send must
    # not leave a phantom pending signal or burn the user's daily cap.
    if not isinstance(res, dict) or res.get("error") or not res.get("ok"):
        return False, {"error": (res or {}).get("error", "Telegram send failed")}

    pending = load_json(PENDING_FILE, dict)
    pending[signal_id] = {
        "email": email, "chat_id": chat_id, "symbol": symbol,
        "bias": r.get('bias'), "score": r.get('score'), "entry": entry,
        "sl": sl, "tp": tp, "risk_amt": risk_amt, "rr": rr,
        "currency": user_settings.get("currency","ZAR"), "mode": mode, "smooth": smooth_on,
        "sent_at": datetime.now().isoformat(),
        "test": bool(is_test), "wave": r.get("wave"),
    }
    save_json(PENDING_FILE, pending)
    if not is_test and not r.get("wave"): increment_daily_signal_count(email)
    if not is_test and AUTOTRADE_HOOK:
        try: AUTOTRADE_HOOK(email, "A35", signal_id, symbol, 1 if "BULL" in str(r.get("bias", "")).upper() else -1, float(entry), float(sl), float(tp), None, bool(r.get("wave")))
        except Exception as _e: print(f"[AUTOTRADE] hook: {_e}", file=sys.stderr)
    return True, {"signal_id": signal_id, "telegram": {"ok": True, "message_id": (res.get("result") or {}).get("message_id")}}

def maybe_send_toowide_notice(email, chat_id, symbol, pct, acc, curr_sym, risk_percent=None):
    """Tell the user (max once per day) that a setup was skipped because it would risk more than their risk % - never silent."""
    try:
        now = datetime.utcnow(); today = now.strftime("%Y-%m-%d"); sent = load_json(HEADSUP_FILE, dict); key = f"{email}|TOOWIDE|{today}"
        if key in sent: return False
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": f"ℹ️ A {symbol} setup was found but skipped: its stop is so wide that even the smallest lot (0.01) would risk {pct}% of your {curr_sym}{acc} account, more than your {risk_percent}% setting.\nIf you want to receive trades like this (with a HIGH RISK warning), turn on 'Trades bigger than my risk' in Settings on the website. (Only one notice a day - other skipped trades are listed in your Friday summary.)"}, timeout=5)
        if res.get("ok"): sent[key] = now.isoformat(); save_json(HEADSUP_FILE, sent); return True
    except Exception as e: print(f"[TOOWIDE] {e}", file=sys.stderr)
    return False

def user_has_open_or_pending(email, symbol):
    tracked = load_json(TRACK_FILE, dict)
    if any(v.get("email")==email and v.get("symbol")==symbol for v in tracked.values()):
        return True
    pending = load_json(PENDING_FILE, dict)
    if any(v.get("email")==email and v.get("symbol")==symbol for v in pending.values()):
        return True
    return False

WAVE_RISK_MULT = 0.5; WAVE_DAILY_MAX = 2; WAVE_RR = 3.0; WAVE_FILE = os.path.join(BASE_DIR, "wave_sent.json")
WAVE_NOTE = ("🧪 WAVE TEST ({kind}) - NOT A NORMAL SIGNAL. While your earlier trade is still open, the bot is testing whether trading the market's small up-and-down waves "
             "improves results. In back-testing these extra trades LOST money overall, so this is an EXPERIMENT: your risk is already halved, it does not count toward your daily signal limit, "
             "and you can simply SKIP it. Results are tracked separately and the test is removed if it does not work. Take it only if you accept that risk.")

CORR_GROUPS = [{"SPX500","US30","NAS100","GER40","UK100","FRA40","ESP35","ITA40","JPN225","AUS200"}]   # the US/world indices move together: in the backtest 66 of 118 index trades overlapped another one

SMART_SIZE = {"XAUUSD": 1.5, "BTCUSD": 0.5}   # risk multiplier by pair, from the backtest edge per trade: gold +0.78R, SPX500/NAS100 +0.25R, US30 +0.06R, BTCUSD +0.07R (5-10x less than gold)
SMART_BOOST_CAP = 3.0                         # a boosted risk never goes above this % (and users already risking more than 2% get no boost)

def smart_risk_percent(symbol, base):
    m = SMART_SIZE.get(symbol, 1.0)
    if m > 1.0: return round(min(base * m, SMART_BOOST_CAP), 2) if base <= 2.0 else base
    return round(base * m, 2)

def correlated_open_trade(email, symbol):
    """If this user already has a TAKEN trade open in the same correlated group (e.g. SPX500 open -> a US30 signal), return that symbol."""
    grp = next((g for g in CORR_GROUPS if symbol in g), None)
    if not grp: return None
    for v in load_json(TRACK_FILE, dict).values():
        if v.get("email") == email and v.get("symbol") in grp and v.get("symbol") != symbol: return v.get("symbol")
    return None

def wave_test_check(email, chat_id, entry, sym, candles):
    """WAVE TEST (experiment): while a user's trade is open, look on the 15-minute chart for a scalp WITH the open trade (re-entry on a pullback) or AGAINST it (a counter-wave),
    using the Agent 45 scalp rules with the direction forced. Sent as a clearly labelled test at half risk, max WAVE_DAILY_MAX a day, outside the daily signal cap."""
    if a45 is None or not chat_id or entry.get("wave") or tm is None: return 0
    settings = get_user_settings(email)
    if not settings.get("wave_test", True) or not user_session_open(settings): return 0
    if not eng.is_market_open(sym)[0]: return 0
    cs = [(i, float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"]), 0.0) for i, k in enumerate(candles[:-1])]   # the newest candle may still be forming
    if len(cs) < 100: return 0
    bar = str(candles[-2].get("time", len(cs)))
    ws = load_json(WAVE_FILE, dict); today = datetime.utcnow().strftime("%Y-%m-%d")
    if ws.get("day") != today: ws = {"day": today, "count": {}, "sent": []}
    if ws["count"].get(email, 0) >= WAVE_DAILY_MAX: return 0
    D = 1 if "BULLISH" in str(entry.get("bias", "")).upper() else -1
    cost = a45.cost_pct_for(sym, cs[-1][4]); p = dict(a45.P); p["rr"] = WAVE_RR; n = 0
    for kind, side in (("WITH", D), ("AGAINST", -D)):
        key = f"{email}|{sym}|{kind}|{bar}"
        if key in ws["sent"] or ws["count"].get(email, 0) >= WAVE_DAILY_MAX: continue
        row = a45.analyze(cs, cost, p, True, bias_override=side)
        if not row or row.get("side") != side: continue
        r = {"entry": row["entry"], "bias": "BULLISH" if side == 1 else "BEARISH", "score": 5, "structural": True, "stop_loss": row["sl"], "take_profit": row["tp"],
             "tp_is_target": True, "confluence": f"WAVE TEST ({kind}): 15-minute scalp {'with' if kind == 'WITH' else 'against'} your open {sym} trade", "rationale": "", "wave": kind}
        ok, info = dispatch_signal_to_user(email, chat_id, sym, r, settings)
        ws["sent"].append(key); ws["sent"] = ws["sent"][-300:]
        if ok: ws["count"][email] = ws["count"].get(email, 0) + 1; n += 1
    save_json(WAVE_FILE, ws)
    return n

@app.route("/cron/wave-tests")
def cron_wave_tests():
    """Agent 35 wave-test results from the journal (only trades users actually took), split WITH / AGAINST the open trade."""
    if request.args.get("secret") != os.getenv("CRON_SECRET"): return jsonify({"error": "bad secret"}), 403
    rows = [x for x in load_json(JOURNAL_FILE, list) if x.get("wave") and x.get("status") in ("WIN", "LOSS", "BE", "LOCKED")]
    out = {}
    for kind in ("WITH", "AGAINST"):
        rs = [x for x in rows if x.get("wave") == kind]; rv = [x.get("wave_r") for x in rs if x.get("wave_r") is not None]
        out[kind] = {"trades": len(rs), "won": sum(1 for x in rs if x["status"] in ("WIN", "LOCKED")), "lost": sum(1 for x in rs if x["status"] == "LOSS"), "break_even": sum(1 for x in rs if x["status"] == "BE"),
                     "net_R": round(sum(rv), 2) if rv else None, "avg_R": round(sum(rv) / len(rv), 2) if rv else None}
    enough = min(out["WITH"]["trades"], out["AGAINST"]["trades"]) >= 30
    return jsonify({"ok": True, "results": out, "verdict": "judge each kind once it has 30+ taken trades" if not enough else "compare avg_R: keep a kind only if it is clearly positive",
                    "backtest_reference": "WITH the open trade -39R over 649 trades (gold alone +15R over 60); AGAINST -43R over 540 trades"})

def contradiction_heads_up(email, chat_id, sym, r, settings):
    """A new signal was just sent. If it leans the opposite way (on a shared currency) from one of this user's OPEN trades that is in profit,
    send a suggestion to lock some of that profit. Advice only; never blocks or changes anything."""
    if tm is None or not chat_id or not os.getenv("TELEGRAM_BOT_TOKEN") or not settings.get("profit_lock_tips", True): return 0
    bull_new = "BULLISH" in str(r.get("bias", "")).upper(); n = 0
    tracked = load_json(TRACK_FILE, dict); dirty = False
    for sid, v in tracked.items():
        if v.get("email") != email or v.get("symbol") == sym: continue
        try:
            e_, sl_, lp = float(v.get("entry")), float(v.get("sl")), float(v.get("last_px"))
        except (TypeError, ValueError): continue
        bull_o = "BULLISH" in str(v.get("bias", "")).upper(); risk = abs(e_ - sl_)
        if risk <= 0: continue
        d_ = 1.0 if bull_o else -1.0; cur_r = (lp - e_) * d_ / risk
        c = tm.contradiction(v.get("symbol"), bull_o, sym, bull_new)
        key = f"{sym}|{datetime.utcnow().strftime('%Y%m%d')}"
        if not c or cur_r < 0.5 or key in (v.get("contra_sent") or []): continue
        lock_r = max(0.1, round(cur_r * 0.5, 1)); lock_price = e_ + d_ * lock_r * risk
        telegram_post("sendMessage", {"chat_id": chat_id, "text": tm.contradiction_message(v.get("symbol"), bull_o, cur_r, lock_r, lock_price, sym, bull_new, c, eng.price_decimals(v.get("symbol")))})
        v.setdefault("contra_sent", []).append(key); dirty = True; n += 1
    if dirty: save_json(TRACK_FILE, tracked)
    return n

def generate_ref_code(email):
    code_file = load_json(REF_CODE_FILE, dict)
    if email in code_file: return code_file[email]
    base = "".join([c for c in email.upper().split('@')[0] if c.isalnum()])[:5]
    if len(base)<3: base="A35"+base
    code = f"{base}{random.randint(10,99)}"
    while code in code_file: code = f"{base}{random.randint(10,99)}"
    code_file[email]=code; code_file[code]=email; save_json(REF_CODE_FILE, code_file); return code

def paid_referee_emails():
    """Emails with at least one payment that the ADMIN APPROVED (USERS_FILE record status "active" on a paid plan).
    A plan_status of "ACTIVE ..." alone is not proof of payment - it is also what a free referral reward, a creator
    grant or a manual edit looks like - so the referral count never relies on it."""
    out = set()
    for rec in load_json(USERS_FILE, dict).values():
        if isinstance(rec, dict) and rec.get("status") == "active" and rec.get("plan") in ("yearly", "lifetime") and rec.get("user"):
            out.add(rec["user"])
    return out

def referees_of(code, referrer_email, auth):
    return [e for e, info in auth.items() if e != referrer_email and str(info.get("referred_by", "")).upper() == str(code).upper() and code]

def get_ref_count_and_auto_upgrade(referrer_email):
    auth = load_json(AUTH_FILE); ref_codes = load_json(REF_CODE_FILE, dict)
    referrer_code = ref_codes.get(referrer_email,"")
    if not referrer_code: return 0
    paid = paid_referee_emails()
    count = sum(1 for e in referees_of(referrer_code, referrer_email, auth) if e in paid)
    if count>=10 and referrer_email in auth and "CREATOR" not in auth[referrer_email].get("plan_status",""):
        if "lifetime" not in auth[referrer_email].get("plan_status","").lower():
            auth[referrer_email]["plan_status"]="ACTIVE lifetime - FREE 10 Referrals"; auth[referrer_email]["expires"]=(datetime.now()+timedelta(days=36500)).isoformat(); save_json(AUTH_FILE, auth)
    ref_data=load_json(REFERRAL_FILE, dict)
    ref_data[referrer_email]={"code":referrer_code,"count":count,"paid_count":count,"free_eligible":count>=10,"updated":datetime.now().isoformat()}
    save_json(REFERRAL_FILE, ref_data); return count

def convert_amount(amount, from_ccy, to_ccy):
    """Money in from_ccy expressed in to_ccy (fixed rates in ACCOUNT_TO_USD; override with USDZAR_RATE etc.). Unknown currency = no change."""
    try: a = float(amount)
    except (TypeError, ValueError): return 0.0
    if not to_ccy or from_ccy == to_ccy: return a
    f = ACCOUNT_TO_USD.get(from_ccy); t = ACCOUNT_TO_USD.get(to_ccy)
    return a * f / t if f and t else a

def calculate_pnl_stats(journal, to_ccy=None):
    now=datetime.now(); today_str=now.strftime("%Y-%m-%d"); week_start=(now - timedelta(days=now.weekday())).strftime("%Y-%m-%d"); month_str=now.strftime("%Y-%m"); year_str=now.strftime("%Y")
    stats={"total_trades":0,"wins":0,"losses":0,"be":0,"win_rate":0,"daily":0,"weekly":0,"monthly":0,"yearly":0,"total_pnl":0}
    for j in journal:
        result=j.get("result",""); pnl=j.get("pnl",0); date=j.get("date",today_str)
        if to_ccy: pnl=convert_amount(pnl, j.get("currency") or "ZAR", to_ccy)
        try:
            stt = str(j.get("status") or "").upper()
            if stt in ("WIN", "LOSS", "BE"): kind = stt                       # the status field is exact; matching "BE" inside the result TEXT also counted names like Robert/Gabe
            elif stt in ("TOOK", "MISS", "EXPIRED"): kind = None
            else: kind = "WIN" if "WIN" in result.upper() else ("LOSS" if "LOSS" in result.upper() else ("BE" if "BE" in result.upper() else None))
            if kind == "WIN": stats["wins"]+=1; stats["total_trades"]+=1
            elif kind == "LOSS": stats["losses"]+=1; stats["total_trades"]+=1
            elif kind == "BE": stats["be"]+=1; stats["total_trades"]+=1
        except: pass
        try:
            stats["total_pnl"]+=float(pnl)
            if date==today_str: stats["daily"]+=float(pnl)
            if date>=week_start: stats["weekly"]+=float(pnl)
            if date.startswith(month_str): stats["monthly"]+=float(pnl)
            if date.startswith(year_str): stats["yearly"]+=float(pnl)
        except: pass
    if stats["total_trades"]>0: stats["win_rate"]=round((stats["wins"]/stats["total_trades"])*100,1)
    return stats

def parse_leverage_ratio(leverage):
    """'1:500' -> 500.0. Accepts a bare number too ('500', 500). Falls back
    to 1x (no leverage) if it can't be parsed, which is the conservative
    (most-restrictive) assumption."""
    try:
        s = str(leverage).strip()
        if ":" in s:
            parts = s.split(":")
            return max(1.0, float(parts[1]))
        return max(1.0, float(s))
    except Exception:
        return 1.0

# Units-per-lot used consistently for both the existing $-per-lot risk
# formulas below AND the margin/leverage check — these are deliberately the
# SAME constants already implicit in each branch's "lot_size*N" risk math
# (e.g. forex pip_value=lot_size*10 already assumes 1.0 lot = a standard
# 100,000-unit lot), so leverage now constrains the same position the risk
# math is sizing, instead of being a second, disconnected number.
UNITS_PER_LOT = {
    "gold": 100,       # XAUUSD/XAGUSD: 100 oz/lot
    "oil": 50,         # XTIUSD/XBRUSD: matches the existing *50 risk constant
    "index": 10,       # matches the existing *10 point-value constant
    "crypto": 10,      # matches the existing *10 constant
    "forex": 100000,   # standard lot
}

def max_lot_by_leverage(account_size, leverage, entry, units_per_lot):
    """How large a position the account can actually margin at this
    leverage. Margin required = lots * units_per_lot * entry / leverage;
    solving for lots with margin == account_size gives the ceiling (using
    the full balance as available margin is the simple, conservative
    assumption — a real broker would also need free-margin headroom for
    floating P&L, so this is an upper bound, not a recommendation to use
    it all)."""
    leverage_ratio = parse_leverage_ratio(leverage)
    entry = float(entry) if entry else 0
    if entry <= 0 or units_per_lot <= 0:
        return 999.0
    return (float(account_size) * leverage_ratio) / (units_per_lot * entry)

def calculate_dynamic_sl_tp(symbol, entry, bias, account_size, lot_size, leverage, risk_percent, rr_ratio, spread_forex=0.7, spread_gold=0.35, spread_indices=2.0, spread_crypto=10.0):
    entry=float(entry); is_sell="BEARISH" in bias.upper() or "SELL" in bias.upper()
    risk_amount=float(account_size)*(float(risk_percent)/100.0); lot_size=float(lot_size) if float(lot_size)>0 else 0.01; rr_ratio=float(rr_ratio) if float(rr_ratio)>0 else 2.5
    # FIXED: decimal precision now comes from eng.price_decimals(symbol) — a
    # per-instrument lookup — instead of branching on "is entry < 20", which
    # gave the wrong decimal count for JPY pairs, indices, and any crypto
    # whose price happens to sit near that threshold.
    dp = eng.price_decimals(symbol)

    # FIXED: leverage used to be accepted as a parameter and never once
    # referenced in the math below — it only ever showed up cosmetically as
    # "Lev 1:500" in the Telegram text. Now it genuinely constrains the
    # trade: given the account size and leverage, there's a hard ceiling on
    # how many lots can actually be margined. If the user's configured
    # lot_size exceeds that ceiling, we size DOWN to what the leverage
    # actually allows before computing risk — otherwise the "risk %" shown
    # to the user would be fictional (a position their account/leverage
    # combo can't actually hold at that size).
    if symbol in ["XAUUSD","XAGUSD"]: asset_class="gold"
    elif symbol in ["XTIUSD","XBRUSD"]: asset_class="oil"
    elif symbol in ["US30","NAS100","SPX500","GER40","UK100","FRA40","ESP35","ITA40","JPN225","AUS200"]: asset_class="index"
    elif any(x in symbol for x in ["BTC","ETH","SOL","BNB","XRP","ADA","DOGE","DOT","AVAX","LINK","MATIC","LTC"]): asset_class="crypto"
    else: asset_class="forex"
    units_per_lot = UNITS_PER_LOT[asset_class]
    max_lot = max_lot_by_leverage(account_size, leverage, entry, units_per_lot)
    effective_lot = min(lot_size, max_lot) if max_lot > 0 else lot_size
    leverage_capped = effective_lot < lot_size - 1e-9
    lot_size = effective_lot if effective_lot > 0 else lot_size

    if asset_class=="gold":
        spread=float(spread_gold); sl_dollar=risk_amount/(lot_size*100) if lot_size>0 else 5.0; sl_dollar=max(2.0,min(sl_dollar,15.0)); sl_dollar+=spread; tp_dollar=sl_dollar*rr_ratio - spread
        sl=entry+sl_dollar if is_sell else entry-sl_dollar; tp=entry-tp_dollar if is_sell else entry+tp_dollar
        return round(sl,dp),round(tp,dp),round(sl_dollar,2),round(tp_dollar,2),risk_amount,{"leverage_capped":leverage_capped,"effective_lot":round(lot_size,4),"max_lot":round(max_lot,4)}
    elif asset_class=="oil":
        spread=float(spread_gold); sl_dollar=risk_amount/(lot_size*50) if lot_size>0 else 0.5; sl_dollar=max(0.3,min(sl_dollar,2.0)); sl_dollar+=spread; tp_dollar=sl_dollar*rr_ratio - spread
        sl=entry+sl_dollar if is_sell else entry-sl_dollar; tp=entry-tp_dollar if is_sell else entry+tp_dollar
        return round(sl,dp),round(tp,dp),round(sl_dollar,2),round(tp_dollar,2),risk_amount,{"leverage_capped":leverage_capped,"effective_lot":round(lot_size,4),"max_lot":round(max_lot,4)}
    elif asset_class=="index":
        spread=float(spread_indices); sl_points=(risk_amount/(lot_size*10)) if lot_size>0 else 80; sl_points=max(30,min(sl_points,250)); sl_points+=spread; tp_points=sl_points*rr_ratio - spread
        sl=entry+sl_points if is_sell else entry-sl_points; tp=entry-tp_points if is_sell else entry+tp_points
        return round(sl,dp),round(tp,dp),round(sl_points,1),round(tp_points,1),risk_amount,{"leverage_capped":leverage_capped,"effective_lot":round(lot_size,4),"max_lot":round(max_lot,4)}
    elif asset_class=="crypto":
        spread=float(spread_crypto)
        if "BTC" in symbol: sl_d=max(100,min(risk_amount/(lot_size*10) if lot_size>0 else 400,1200))
        else: sl_d=max(5,min(risk_amount/(lot_size*10) if lot_size>0 else 40,150))
        sl_d+=spread; tp_d=sl_d*rr_ratio - spread; sl=entry+sl_d if is_sell else entry-sl_d; tp=entry-tp_d if is_sell else entry+tp_d
        return round(sl,dp),round(tp,dp),round(sl_d,1),round(tp_d,1),risk_amount,{"leverage_capped":leverage_capped,"effective_lot":round(lot_size,4),"max_lot":round(max_lot,4)}
    else:
        spread=float(spread_forex); pip_value=lot_size*10; sl_pips=risk_amount/pip_value if pip_value!=0 else 10; sl_pips=max(5,min(sl_pips,50)); sl_pips+=spread; tp_pips=sl_pips*rr_ratio - spread
        if "JPY" in symbol: sl_dist=sl_pips*0.01; tp_dist=tp_pips*0.01
        else: sl_dist=sl_pips*0.0001; tp_dist=tp_pips*0.0001
        sl=entry+sl_dist if is_sell else entry-sl_dist; tp=entry-tp_dist if is_sell else entry+tp_dist
        return round(sl,dp),round(tp,dp),round(sl_pips,1),round(tp_pips,1),risk_amount,{"leverage_capped":leverage_capped,"effective_lot":round(lot_size,4),"max_lot":round(max_lot,4)}

# ---- STRUCTURAL TRADE PLAN (regular/SMC mode) -------------------------------------------
# The engine now puts the stop where the setup is invalidated (beyond the 1H order block /
# sweep extreme). The old approach derived the stop FROM the risk amount and clamped it to a
# fixed band, so stops had nothing to do with the chart. Here the order is reversed: stop from
# structure -> TP = RR x that stop -> LOT SIZE chosen so a stop-out costs the user's risk %.
# Contract sizes / FX rates are standard-broker approximations: confirm the lot in your
# platform's calculator before trading. Override rates with env vars if you like.
ACCOUNT_TO_USD = {"USD": 1.0, "ZAR": 1.0/float(os.getenv("USDZAR_RATE", "18.0")), "EUR": float(os.getenv("EURUSD_RATE", "1.08")), "GBP": float(os.getenv("GBPUSD_RATE", "1.27"))}
CCY_USD = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "AUD": 0.65, "NZD": 0.60, "CAD": 0.73, "CHF": 1.13, "JPY": 1.0/float(os.getenv("USDJPY_RATE", "150"))}
_INDICES = ["US30","NAS100","SPX500","GER40","UK100","FRA40","ESP35","ITA40","JPN225","AUS200"]
_CRYPTO = ["BTC","ETH","SOL","BNB","XRP","ADA","DOGE","DOT","AVAX","LINK","MATIC","LTC"]

def _contract(symbol, entry):
    """(USD P&L per 1.0 price move per 1.0 lot, USD notional per lot for margin, pip size or None)."""
    if symbol == "XAUUSD": return 100.0, 100.0*entry, None
    if symbol == "XAGUSD": return 5000.0, 5000.0*entry, None
    if symbol in ("XTIUSD","XBRUSD"): return 1000.0, 1000.0*entry, None
    if symbol in _INDICES: return 1.0, 1.0*entry, None
    if any(c in symbol for c in _CRYPTO): return 1.0, 1.0*entry, None
    base, quote = symbol[:3], symbol[3:]
    val = 100000.0 * CCY_USD.get(quote, 1.0)
    base_usd = 1.0 if base == "USD" else (entry*CCY_USD.get(quote, 1.0) if quote != "USD" else entry)
    return val, 100000.0*base_usd, (0.01 if quote == "JPY" else 0.0001)

def build_trade_plan(symbol, r, user_settings):
    """Same 6-tuple as calculate_dynamic_sl_tp: (sl, tp, sl_dist, tp_dist, risk_amt, lev_info).
    Uses the engine's structural stop when the signal carries one (regular mode); otherwise the old method."""
    rr = float(user_settings.get('rr_ratio', 2.0) or 2.0); risk_percent = float(user_settings.get('risk_percent', 1) or 1)
    lot = user_settings.get('lot_size', 0.01); lev = user_settings.get('leverage', '1:500'); acc = float(user_settings.get('account_size', 142))
    entry = float(r.get('entry', 0))
    if not (r.get('structural') and r.get('stop_loss')):
        return calculate_dynamic_sl_tp(symbol, entry, r.get('bias',''), acc, lot, lev, risk_percent, rr)
    sell = "BEARISH" in r.get('bias','').upper() or "SELL" in r.get('bias','').upper()
    dp = eng.price_decimals(symbol)
    dist = abs(entry - float(r['stop_loss'])); dist = max(dist, 1e-9)
    sl = entry + dist if sell else entry - dist
    tp = entry - dist*rr if sell else entry + dist*rr
    if r.get('tp_is_target') and r.get('take_profit'):   # pullback trade: the take profit is the daily/4H/1H order block, not an RR multiple
        tp = float(r['take_profit']); rr = round(abs(tp-entry)/dist, 2)
    to_usd = ACCOUNT_TO_USD.get(user_settings.get("currency", "ZAR"), 1.0)
    val, notional, pip = _contract(symbol, entry)
    risk_usd = acc*to_usd*risk_percent/100.0
    lot_risk = risk_usd / (dist*val)
    max_lot = (acc*to_usd*0.5*parse_leverage_ratio(lev)) / notional if notional > 0 else 999.0   # use at most half the balance as margin
    lot_f = min(lot_risk, max_lot)
    lot_f = int(lot_f*100 + 1e-9)/100.0           # 0.01-lot steps, rounded DOWN
    notes = []
    capped = max_lot < lot_risk - 1e-9
    if capped: notes.append(f"Lot limited to {max(lot_f,0.01)} by {lev} leverage (half the balance as margin) - below the {lot_risk:.2f} lots your risk % would allow")
    if lot_f < 0.01:
        lot_f = 0.01
        if 0.01*dist*val > risk_usd*1.05: notes.append(f"The smallest lot (0.01) already risks more than your {risk_percent:g}% - this stop is wide for your account size")
    actual_risk = lot_f*dist*val/to_usd if to_usd else risk_usd
    if pip: sl_d, tp_d = dist/pip, dist*rr/pip
    else: sl_d, tp_d = dist, dist*rr
    actual_pct = (actual_risk/acc*100) if acc else 0.0
    # Before: any setup where 0.01 lot risked more than 2x the user's risk % was silently dropped - so 0.01-lot users on small accounts
    # got NO signals for gold, indices, crypto and often even EURUSD. Now it is sent with a loud warning, and only dropped above the
    # system maximum (MAX_RISK_PERCENT). The user decides; the warning shows the real % at risk.
    too_risky = actual_pct > MAX_RISK_PERCENT
    if actual_pct > risk_percent*1.25:
        notes = [n for n in notes if "smallest lot" not in n]
        if too_risky:
            notes.append(f"VERY HIGH RISK 🚨: if you take this trade you risk {actual_pct:.1f}% of your account (your setting is {risk_percent:g}%, the system maximum is {MAX_RISK_PERCENT:g}%). The smallest lot (0.01) is already too big for this stop and a loss would hurt your balance badly. SKIP unless you accept that")
        else:
            notes.append(f"HIGH RISK: this trade risks {actual_pct:.1f}% of your account, above your {risk_percent:g}% setting (the smallest lot, 0.01, is already too big for this stop). A loss would be larger than you planned - take it only if you accept that, otherwise SKIP")
    info = {"over_risk": bool(acc) and actual_pct > risk_percent*1.25, "too_risky": too_risky, "actual_risk_pct": round(actual_pct, 1) if acc else None, "leverage_capped": False, "effective_lot": lot_f, "max_lot": round(max_lot, 2), "sized_to_risk": True, "note": " | ".join(notes), "structural": True, "rr": rr}
    return round(sl, dp), round(tp, dp), round(sl_d, 1), round(tp_d, 1), actual_risk, info

def rebase_signal_to_live(entry, user_settings):
    """A user pressed TOOK on a still-valid signal: the trade is entered at the LIVE price, with the SAME stop loss and take profit.
    Returns (ok, info). info on success: live entry, sl, tp, rr, risk_amt, lot, note. On refusal: info = reason text."""
    sym = entry["symbol"]; bull = "BULLISH" in str(entry.get("bias", "")).upper()
    sl = float(entry["sl"]); tp = float(entry["tp"]); sig_entry = float(entry["entry"]); dp = eng.price_decimals(sym)
    live = _latest_price(sym); used_live = live is not None
    if live is None: live = sig_entry
    if (bull and live <= sl) or ((not bull) and live >= sl):
        return False, f"price ({live:.{dp}f}) is already through the stop loss ({sl:.{dp}f}), so this trade is no longer valid"
    if (bull and live >= tp) or ((not bull) and live <= tp):
        return False, f"price ({live:.{dp}f}) has already reached the take profit ({tp:.{dp}f}), so the move has happened"
    orig_dist = abs(sig_entry - sl); dist = abs(live - sl); reward = abs(tp - live)
    if orig_dist > 0 and dist < LATE_TOOK_MIN_STOP_FRAC * orig_dist:
        return False, f"price has already moved most of the way to the stop loss (now {live:.{dp}f}), so entering here would sit right next to the stop"
    if reward < LATE_TOOK_MIN_REWARD * dist:
        return False, f"most of the move has already happened (price {live:.{dp}f}): the remaining reward would be only {reward/dist:.1f}x the risk"
    plan_r = {"entry": live, "structural": True, "stop_loss": sl, "bias": entry.get("bias", ""), "tp_is_target": True, "take_profit": tp}
    try:
        sl2, tp2, _sd, _td, risk_amt, info = build_trade_plan(sym, plan_r, user_settings)
        rr = info.get("rr") if isinstance(info, dict) else None
        lot = info.get("effective_lot") if isinstance(info, dict) else None
        note = info.get("note", "") if isinstance(info, dict) else ""
    except Exception as e:
        print(f"[TOOK-LIVE] plan failed for {sym}: {e}", file=sys.stderr)
        risk_amt, rr, lot, note = entry.get("risk_amt", 0), round(reward / dist, 2), None, ""
    return True, {"entry": round(live, dp), "sl": sl, "tp": tp, "rr": rr if rr else round(reward / dist, 2), "risk_amt": risk_amt, "lot": lot, "note": note, "used_live": used_live}

def send_telegram_pro(chat_id, signal_id, symbol, score, bias, entry, sl, tp, sl_dist, tp_dist, rr, risk_amt, risk_percent, lot_size, leverage, account_size, confluence_text, currency_symbol="R", mode_name="", rationale="", lev_info=None, footer=""):
    """FIXED: now sends to ONE specific chat_id (the user who's actually
    watching this symbol), not broadcast to every linked chat. callback_data
    carries the unique signal_id so the webhook can attribute TOOK/SKIP to
    exactly this pending signal and its owner, not just a bare symbol name."""
    entry_f=float(entry)
    if entry_f==0: return {"error":"No price"}
    if not os.getenv("TELEGRAM_BOT_TOKEN"): return {"error":"TELEGRAM_BOT_TOKEN is not set on the server"}
    if not chat_id: return {"error":"No Telegram chat linked to this account"}
    signal_type="BUY" if "BULLISH" in bias.upper() else "SELL"
    dp = eng.price_decimals(symbol)
    entry_fmt=f"{entry_f:.{dp}f}"; sl_fmt=f"{float(sl):.{dp}f}"; tp_fmt=f"{float(tp):.{dp}f}"
    sast_now=(datetime.utcnow()+timedelta(hours=2)).strftime("%H:%M SAST")
    mode_emoji = "⚡" if mode_name=="scalp" else "🎯"
    if str(confluence_text).startswith("PULLBACK"): mode_name = (mode_name or "regular") + " · PULLBACK vs daily bias"
    strength = "🔥 A+" if score>=8 else "✅ Strong" if score>=7 else "👍 Good" if score>=6 else "⚡ Takeable"
    rationale_line = f"\n\n💡 {rationale}" if rationale else ""
    lev_info = lev_info or {}
    lev_note = ""
    if lev_info.get("leverage_capped"):
        lev_note = f"\n⚠️ Lot capped to {lev_info.get('effective_lot')} — {leverage} leverage on {currency_symbol}{account_size} can't margin {lot_size} lots here"
    if lev_info.get("note"): lev_note += f"\n⚠️ {lev_info['note']}"
    try: risk_pct_shown = round(float(risk_amt)/float(account_size)*100, 2) if lev_info.get("structural") else risk_percent
    except Exception: risk_pct_shown = risk_percent
    text=f"{mode_emoji} {symbol} {signal_type} | {score}/10 {strength} | {mode_name.upper()}\n\n📊 {currency_symbol}{account_size} Lot {lot_size} Lev {leverage}{lev_note}\n💰 Entry: {entry_fmt}\n🛑 SL: {sl_fmt} ({sl_dist})\n🎯 TP: {tp_fmt} ({tp_dist})\n📊 RR 1:{rr} | Risk {currency_symbol}{risk_amt:.2f} ({risk_pct_shown}%){rationale_line}\n\n🔍 {confluence_text}{footer}\n\n⏰ {sast_now}"
    if str(confluence_text).startswith("WAVE TEST"): text = text.replace(f"| {score}/10 {strength} | {mode_name.upper()}", "| 🧪 WAVE TEST - NOT A NORMAL SIGNAL", 1)
    text += f"\n\n⏱ Tap TOOK ENTRY within {TOOK_WINDOW_MINUTES} minutes. You are entered at the live market price at that moment - the stop loss and take profit stay as shown above."
    keyboard={"inline_keyboard": [[{"text":"✅ TOOK ENTRY","callback_data":f"TOOK_{signal_id}"},{"text":"❌ SKIP","callback_data":f"SKIP_{signal_id}"}],[{"text":"📊 Journal","url":"https://agent-35-trading-bot.onrender.com/journal"}]]}
    res = telegram_post("sendMessage", {"chat_id":chat_id,"text":text,"reply_markup":keyboard})
    if not res.get("ok"): return {"error": res.get("error", "Telegram send failed")}
    return res

def get_active_sessions():
    utc_hour = datetime.utcnow().hour
    sessions = []
    if 0 <= utc_hour < 9: sessions.append("Asia")
    if 8 <= utc_hour < 17: sessions.append("London")
    if 13 <= utc_hour < 22: sessions.append("New York")
    if not sessions: sessions=["Closed"]
    return sessions

def user_session_open(user_settings, now_utc=None):
    """True when the current UTC hour falls inside at least one session the user chose to receive signals in."""
    hr = (now_utc or datetime.utcnow()).hour
    chosen = user_settings.get("sessions") or ALL_SESSIONS
    return any(SESSION_HOURS_UTC[x][0] <= hr < SESSION_HOURS_UTC[x][1] for x in chosen if x in SESSION_HOURS_UTC)

# ================= EMAIL (forgot password) =================

def send_reset_email(to_email, reset_link):
    """Sends via SMTP using env vars. If SMTP isn't configured, returns
    False so the caller can fall back to showing the link on-screen."""
    host = os.getenv("SMTP_HOST"); port = os.getenv("SMTP_PORT")
    user = os.getenv("SMTP_USER"); pwd = os.getenv("SMTP_PASSWORD")
    sender = os.getenv("SMTP_FROM", user)
    if not (host and port and user and pwd):
        return False, "SMTP not configured"
    try:
        msg = MIMEText(
            f"Reset your AGENT 35 PRO password:\n\n{reset_link}\n\n"
            f"This link expires in 1 hour. If you didn't request this, you can ignore this email."
        )
        msg["Subject"] = "AGENT 35 PRO - Password Reset"
        msg["From"] = sender
        msg["To"] = to_email
        with smtplib.SMTP(host, int(port), timeout=10) as server:
            server.starttls()
            server.login(user, pwd)
            server.sendmail(sender, [to_email], msg.as_string())
        return True, ""
    except Exception as e:
        return False, str(e)

# ================= ANALYSIS CACHE (reduces API rate-limit errors during scans) =================

_ANALYSIS_CACHE = {}
_ANALYSIS_TTL_SECONDS = 240  # ~ one 5-minute candle

def _market_open_now(sym):
    """False on the weekend close (Fri 22:00 UTC - Sun 22:00 UTC) for everything except crypto, so closed markets never cost credits."""
    if sym in ("BTCUSD","ETHUSD","SOLUSD","BNBUSD","XRPUSD","ADAUSD","DOGEUSD","DOTUSD","AVAXUSD","LINKUSD","MATICUSD","LTCUSD"): return True
    d = datetime.utcnow(); wd = d.weekday(); h = d.hour + d.minute/60.0
    return not (wd == 5 or (wd == 4 and h >= 22) or (wd == 6 and h < 22))

def watched_symbols_summary():
    """What the scans really cover: pairs picked by linked users (Agent 35) and by enabled Agent 45 users."""
    a35 = {}
    try:
        for em in load_json(TG_FILE, dict):
            for x in get_user_settings(em).get("symbols", [])[:MAX_SYMBOLS_PER_USER]: a35[x] = a35.get(x, 0) + 1
    except Exception: pass
    a45s = {}
    try:
        if a45 is not None:
            for _e, _c, us in a45._recipients(_a45_ctx):
                for x in us["symbols"]: a45s[x] = a45s.get(x, 0) + 1
    except Exception: pass
    return {"agent35": dict(sorted(a35.items(), key=lambda kv: -kv[1])), "agent45": dict(sorted(a45s.items(), key=lambda kv: -kv[1]))}

def cached_analysis(symbol, user_settings):
    mode = user_settings.get("trading_mode", "regular")
    # The analysis result depends on the user's NEWS settings too (a user with
    # Avoid News on gets a "NEWS BLOCKED" non-signal inside a blackout; a user
    # trading through news doesn't). Keying on (symbol, mode) alone let one
    # user's blackout result be served to everyone else for ~4 minutes — and
    # let a "no blackout" result leak to users who asked to avoid news.
    key = (symbol, mode, bool(user_settings.get("pullback_trades", False)), bool(user_settings.get("trade_news", True)),
           user_settings.get("news_blackout_before_min", 15), user_settings.get("news_blackout_after_min", 15))
    now = datetime.now()
    hit = _ANALYSIS_CACHE.get(key)
    if hit and (now - hit[0]).total_seconds() < _ANALYSIS_TTL_SECONDS:
        return hit[1]
    result = eng.full_multi_tf_analysis(symbol, user_settings)
    if not (result.get("details") or {}).get("data_error"):    # a data failure must be retried next time, not cached as "no signal"
        _ANALYSIS_CACHE[key] = (now, result)
    return result

# ================= SHARED UI =================

FAVICON = "<link rel='icon' href=\"data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>📈</text></svg>\">"

SHARED_STYLE_VARS = """
:root{
  --bg:#050a14; --panel:#111a2e; --panel-2:#151e32; --border:#1e293b; --border-hover:#334155;
  --text:#e2e8f0; --muted:#64748b; --muted-2:#94a3b8;
  --accent:#10b981; --accent-2:#059669; --danger:#ef4444; --warn:#f59e0b; --info:#3b82f6;
}
"""

def alert(message, kind="info"):
    colors = {
        "error": ("rgba(239,68,68,0.12)", "rgba(239,68,68,0.3)", "#fca5a5"),
        "success": ("rgba(16,185,129,0.12)", "rgba(16,185,129,0.3)", "#6ee7b7"),
        "info": ("rgba(59,130,246,0.12)", "rgba(59,130,246,0.3)", "#93c5fd"),
    }
    bg, border, color = colors.get(kind, colors["info"])
    return f"<div style='background:{bg};border:1px solid {border};color:{color};padding:10px 14px;border-radius:10px;font-size:12px;margin-bottom:12px;line-height:1.5'>{message}</div>"

def auth_layout(title, body_html):
    return f"""<html><head><meta name='viewport' content='width=device-width, initial-scale=1'>
{FAVICON}
<title>{title} - AGENT 35 PRO</title>
<style>
{SHARED_STYLE_VARS}
body{{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,Inter,Arial,sans-serif;margin:0;padding:20px;box-sizing:border-box;display:flex;align-items:center;justify-content:center;min-height:100vh}}
.auth-card{{width:100%;max-width:380px;background:linear-gradient(135deg,var(--panel-2) 0%,var(--panel) 100%);padding:28px;border-radius:20px;border:1px solid var(--border);box-shadow:0 20px 40px rgba(0,0,0,0.4)}}
.auth-logo{{text-align:center;margin-bottom:20px}}
.auth-logo .name{{font-weight:900;font-size:22px;letter-spacing:-1px;color:#fff}}
.auth-logo .name span{{color:var(--accent)}}
.auth-logo .tag{{font-size:11px;color:var(--muted);margin-top:4px}}
input{{width:100%;padding:12px;margin:6px 0;border-radius:10px;border:1px solid var(--border);background:#0b1220;color:white;font-size:14px;box-sizing:border-box;font-family:inherit}}
input:focus{{outline:none;border-color:var(--accent)}}
.btn-primary{{background:linear-gradient(135deg,var(--accent) 0%,var(--accent-2) 100%);color:white;padding:13px;border-radius:12px;font-weight:800;border:none;width:100%;cursor:pointer;font-size:13px;margin-top:10px;box-shadow:0 4px 12px rgba(16,185,129,0.3)}}
.auth-link{{text-align:center;margin-top:14px;font-size:12px}}
.auth-link a{{color:var(--accent);text-decoration:none;font-weight:600}}
h2{{text-align:center}}
</style></head><body>
<div class='auth-card'>
<div class='auth-logo'><div class='name'>AGENT <span>35</span> PRO</div><div class='tag'>SMC Strategy • Score {MIN_SCORE}+ Send</div></div>
{body_html}
</div>
</body></html>"""

A45_THEME = """
:root{ --bg:#08040f; --panel:#150d28; --panel-2:#1b1233; --border:#2d1f52; --border-hover:#4c3a85;
  --text:#ede9fe; --muted:#7c6fa3; --muted-2:#b4a7d6; --accent:#a855f7; --accent-2:#7c3aed; --info:#38bdf8; }
body{background:radial-gradient(1200px 500px at 80% -10%,#1d0f3d 0%,var(--bg) 60%) fixed}
.topbar{background:rgba(21,13,40,0.95)} .navbar{background:#0d0719}
.live-clock,.pro-badge{background:#0d0719} .logo{background:linear-gradient(90deg,#e9d5ff,#c084fc);-webkit-background-clip:text;background-clip:text;color:transparent}
.logo span{color:#f0abfc;-webkit-text-fill-color:#f0abfc}
.btn-primary,.nav-active{box-shadow:0 4px 14px rgba(168,85,247,0.35)}
.pill-win{background:rgba(16,185,129,0.15);color:#10b981} .pill-took{background:rgba(168,85,247,0.15);color:#c084fc;border:1px solid rgba(168,85,247,0.25)}
td{border-bottom:1px solid #1d1338}
"""

def pro_layout(content, active="Dashboard", is_admin=False):
    user=session.get("user","Guest")
    active_sess = get_active_sessions()
    sess_html = ""
    for s in ["Asia","London","New York"]:
        if s in active_sess: sess_html+=f"<span style='background:var(--accent);padding:3px 8px;border-radius:20px;font-size:9px;font-weight:800;color:white;margin-right:4px;animation:pulse 2s infinite'>● {s}</span>"
        else: sess_html+=f"<span style='background:#1e293b;border:1px solid #334155;padding:3px 8px;border-radius:20px;font-size:9px;color:#64748b;margin-right:4px'>{s}</span>"
    tabs=[("Dashboard","📊"),("Journal","📓"),("All Signals","📡"),("News","🗓️"),("Settings","⚙️"),("Auto-Trade","🔒"),("Referral","👥"),("Plans","💳"),("Guide","📖")]
    if is_admin: tabs.append(("Master","👑"))
    a45_mode = str(active).startswith("A45") or request.path.startswith("/a45")
    if a45_mode and not str(active).startswith("A45"): active = "A45 " + str(active)
    if a45_mode: tabs=[("A45 Dashboard","⚡"),("A45 Journal","📓"),("A45 All Signals","📡"),("A45 News","🗓️"),("A45 Settings","⚙️")]
    _a45_urls = {"A45 Dashboard":"/a45","A45 Journal":"/a45/journal","A45 All Signals":"/a45/signals","A45 News":"/a45/news","A45 Settings":"/a45/settings"}
    if a45_mode and request.path.startswith("/a45/news"): content = content.replace("href='/news?","href='/a45/news?").replace("href='/news'","href='/a45/news'")
    _pill = "padding:7px 12px;border-radius:10px;text-decoration:none;font-weight:800;font-size:11px;white-space:nowrap;border:1px solid "
    nav_html=(f"<a href='/dashboard' style='{_pill}{'#334155;color:#94a3b8' if a45_mode else 'var(--accent);color:var(--accent)'}'>🎯 Agent 35</a>"
              f"<a href='/a45' style='{_pill}{'var(--accent);color:var(--accent)' if a45_mode else '#334155;color:#94a3b8'}'>⚡ Agent 45</a><span style='border-left:1px solid #1e293b;margin:0 2px'></span>")
    for t,icon in tabs:
        url=_a45_urls[t] if a45_mode else ("/creator" if t=="Master" else f"/{t.lower().replace(' ','-')}")
        if active==t: nav_html+=f"<a href='{url}' class='nav-active'>{icon} {t}</a>"
        else: nav_html+=f"<a href='{url}' class='nav-item'>{icon} {t}</a>"
    html=f"""<html><head><meta name='viewport' content='width=device-width, initial-scale=1.0, maximum-scale=1.0'>
{FAVICON}
<title>{active} - {'AGENT 45' if a45_mode else 'AGENT 35 PRO'}</title>
<style>
{SHARED_STYLE_VARS}
{A45_THEME if a45_mode else ''}
@keyframes pulse{{0%{{opacity:1}}50%{{opacity:0.6}}100%{{opacity:1}}}}
body{{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,Inter,Arial,sans-serif;margin:0;padding:0; -webkit-font-smoothing:antialiased}}
.topbar{{background:rgba(15,23,42,0.95);backdrop-filter:blur(12px);padding:12px 16px;display:flex;justify-content:space-between;align-items:center;position:sticky;top:0;z-index:100;border-bottom:1px solid var(--border);flex-wrap:wrap;gap:8px}}
.logo{{font-weight:900;font-size:16px;color:#fff;letter-spacing:-0.5px}}.logo span{{color:var(--accent)}}
.live-clock{{background:#0f172a;border:1px solid var(--border);padding:6px 12px;border-radius:10px;font-family:monospace;font-weight:700;font-size:12px;color:var(--accent);letter-spacing:0.5px}}
.badge-live{{background:var(--accent);padding:4px 10px;border-radius:20px;font-weight:800;font-size:9px;color:white;letter-spacing:0.5px}}
.navbar{{background:#0b1220;border-bottom:1px solid var(--border);padding:10px 12px;display:flex;gap:6px;overflow-x:auto;position:sticky;top:60px;z-index:90; -webkit-overflow-scrolling:touch; scrollbar-width:none}}
.navbar::-webkit-scrollbar{{display:none}}
.nav-active{{padding:8px 14px;border-radius:10px;text-decoration:none;color:white;font-weight:700;font-size:11px;background:var(--accent);white-space:nowrap;box-shadow:0 2px 8px rgba(16,185,129,0.3)}}
.nav-item{{padding:8px 14px;border-radius:10px;text-decoration:none;color:var(--muted-2);font-weight:600;font-size:11px;background:var(--panel-2);border:1px solid var(--border);white-space:nowrap;transition:all 0.2s}}
.nav-item:hover{{color:white;border-color:var(--border-hover)}}
.main{{padding:14px;display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px;max-width:1600px;margin:0 auto}}
.card{{background:linear-gradient(135deg,var(--panel-2) 0%,var(--panel) 100%);border-radius:16px;padding:16px;border:1px solid var(--border);box-shadow:0 4px 12px rgba(0,0,0,0.2);min-width:0;transition:transform 0.2s}}
.card:hover{{transform:translateY(-1px);border-color:var(--border-hover)}}
.card-title{{color:var(--muted);font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:0.8px;margin-bottom:6px}}
.card-value{{font-size:24px;font-weight:900;color:#f8fafc;letter-spacing:-0.5px;word-break:break-word}}
.card-sub{{font-size:11px;color:var(--muted-2);margin-top:8px;line-height:1.4}}
.btn-primary{{background:linear-gradient(135deg,var(--accent) 0%,var(--accent-2) 100%);color:white;padding:13px;border-radius:12px;font-weight:800;border:none;width:100%;cursor:pointer;font-size:13px;box-shadow:0 4px 12px rgba(16,185,129,0.3);transition:opacity 0.15s}}
.btn-primary:disabled{{opacity:0.6;cursor:wait}}
.btn-secondary{{background:var(--panel-2);border:1px solid var(--border);color:var(--text);padding:10px;border-radius:10px;text-align:center;display:block;text-decoration:none;margin-top:8px;font-size:11px;font-weight:600}}
.table-card{{grid-column:1 / -1;background:var(--panel);border-radius:16px;padding:18px;border:1px solid var(--border);box-shadow:0 4px 12px rgba(0,0,0,0.2);overflow-x:auto}}
table{{width:100%;border-collapse:collapse;min-width:500px}} th{{color:var(--muted);text-align:left;padding:10px 8px;font-size:9px;text-transform:uppercase;letter-spacing:0.5px;border-bottom:1px solid var(--border);white-space:nowrap}} td{{padding:10px 8px;border-bottom:1px solid #0f172a;font-size:11px;white-space:nowrap}}
.pill{{padding:4px 10px;border-radius:20px;font-size:10px;font-weight:700;display:inline-block}}
.pill-took{{background:rgba(16,185,129,0.15);color:var(--accent);border:1px solid rgba(16,185,129,0.2)}}
.pill-win{{background:rgba(16,185,129,0.15);color:var(--accent)}}.pill-loss{{background:rgba(239,68,68,0.15);color:var(--danger)}}
.pro-badge{{background:#0f172a;border:1px solid var(--border);color:var(--muted-2);padding:5px 10px;border-radius:20px;font-size:9px;display:inline-block;margin:2px}}
@media(max-width:768px){{.main{{grid-template-columns:1fr; padding:10px}}.card-value{{font-size:20px}}}}
</style>
<script>
function updateClock(){{
  const now = new Date();
  const sast = new Date(now.toLocaleString('en-US', {{timeZone: 'Africa/Johannesburg'}}));
  const timeStr = sast.toLocaleTimeString('en-GB', {{hour12:false}}) + ' SAST';
  const dateStr = sast.toLocaleDateString('en-GB', {{day:'2-digit',month:'short'}});
  const el = document.getElementById('live-clock');
  if(el) el.textContent = dateStr + ' ' + timeStr;
}}
setInterval(updateClock,1000);
window.onload=updateClock;
</script>
</head><body>
<div class='topbar'>
  <div style='display:flex;align-items:center;gap:12px;flex-wrap:wrap'>
    <div class='logo'>AGENT <span>{'45' if a45_mode else '35'}</span> {'SCALP' if a45_mode else 'PRO'}</div>
    <span class='badge-live'>LIVE</span>
    <div class='live-clock' id='live-clock'>--:--:-- SAST</div>
  </div>
  <div style='display:flex;align-items:center;gap:10px;flex-wrap:wrap'>
    <div style='display:flex;align-items:center;gap:4px'>{sess_html}</div>
    <span style='background:var(--panel);border:1px solid var(--border);color:var(--muted-2);padding:5px 10px;border-radius:20px;font-size:10px;max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap'>{user[:18]}</span>
  </div>
</div>
<div class='navbar'>{nav_html}</div>
{content}
</body></html>"""
    return html

# ================= ERROR PAGES =================

@app.errorhandler(404)
def not_found(e):
    body = "<h2 style='font-size:20px;font-weight:800;margin:0 0 8px'>404 - Page Not Found</h2><p style='color:var(--muted);font-size:12px;text-align:center;margin:0 0 16px'>That page doesn't exist.</p><div class='auth-link'><a href='/dashboard'>Back to Dashboard</a></div>"
    return auth_layout("Not Found", body), 404

@app.errorhandler(500)
def server_error(e):
    body = "<h2 style='font-size:20px;font-weight:800;margin:0 0 8px'>500 - Something Went Wrong</h2><p style='color:var(--muted);font-size:12px;text-align:center;margin:0 0 16px'>An unexpected error occurred. Please try again.</p><div class='auth-link'><a href='/dashboard'>Back to Dashboard</a></div>"
    return auth_layout("Error", body), 500

# ================= ROUTES =================

@app.route("/")
def home(): return redirect("/dashboard") if session.get("user") else redirect("/login")

@app.route("/dashboard")
def dashboard():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); user_settings=get_user_settings(email)
    # FIXED: filtered to THIS user's own entries — dashboard used to show
    # the whole system's combined journal/stats to every user.
    journal=[j for j in load_json(JOURNAL_FILE, list) if j.get("email")==email]
    tg_users=load_json(TG_FILE, dict); tracked_count=user_tracked_count(email)
    is_admin=email=="admin@agent35.com"; ref_count=get_ref_count_and_auto_upgrade(email)
    stats=calculate_pnl_stats(journal, user_settings.get("currency","ZAR")); curr_sym=get_currency_symbol(user_settings.get("currency","ZAR"))
    mode=user_settings.get("trading_mode","regular")
    rows=""
    if not journal: rows="<tr><td colspan=5 style='text-align:center;color:#64748b;padding:24px'>No trades yet. Take first signal via Telegram.</td></tr>"
    else:
        for t in reversed(journal[-6:]):
            cls="pill-took" if t.get("status") in ("TOOK","BE") else "pill-win" if "WIN" in t.get("result","") else "pill-loss"
            pnl=t.get("pnl",0)
            rows+=f"<tr><td style='color:#94a3b8'>{t.get('time')}</td><td style='font-weight:700'>{t.get('symbol')}</td><td><span class='pill {cls}'>{t.get('status')}</span></td><td>{t.get('result')}</td><td style='font-weight:700'>{get_currency_symbol(t.get('currency') or 'ZAR')}{pnl}</td></tr>"
    tg_status="✅ Connected" if email in tg_users else "⚠️ Not linked"
    pnl_color="#10b981" if stats['total_pnl']>=0 else "#ef4444"
    admin_link="<a href='/creator' class='btn-secondary' style='background:#f59e0b;color:white;font-weight:700;border-color:#f59e0b'>👑 Creator Panel</a>" if is_admin else ""
    mode_badge = "🎯 REGULAR MODE - Swing - 2-5/day"
    content=f"""
<div class='main'>
{_open_trades_html(email, curr_sym)}
<div class='card'><div class='card-title'>Total Profit & Loss</div><div class='card-value' style='color:{pnl_color}'>{curr_sym}{stats['total_pnl']:.2f}</div><div style='background:#0b1220;border-radius:10px;padding:10px;margin-top:10px;display:grid;grid-template-columns:1fr 1fr;gap:8px'><div><div style='font-size:9px;color:#64748b'>TODAY</div><div style='font-weight:700;font-size:12px'>{curr_sym}{stats['daily']:.2f}</div></div><div><div style='font-size:9px;color:#64748b'>WEEK</div><div style='font-weight:700;font-size:12px'>{curr_sym}{stats['weekly']:.2f}</div></div><div><div style='font-size:9px;color:#64748b'>MONTH</div><div style='font-weight:700;font-size:12px'>{curr_sym}{stats['monthly']:.2f}</div></div><div><div style='font-size:9px;color:#64748b'>YEAR</div><div style='font-weight:700;font-size:12px'>{curr_sym}{stats['yearly']:.2f}</div></div></div></div>
<div class='card'><div class='card-title'>Performance</div><div class='card-value'>{stats['total_trades']} Trades • {stats['win_rate']}% WR</div><div class='card-sub'>✅ Wins: {stats['wins']} ❌ Losses: {stats['losses']} ➖ BE: {stats['be']}<br><br>Telegram: {tg_status}</div></div>
<div class='card'><div class='card-title'>Account Overview</div><div class='card-value'>{curr_sym}{user_settings.get('account_size',142)}</div><div class='card-sub'>Lot Size: {user_settings.get('lot_size',0.01)} • Lev {user_settings.get('leverage','1:500')}<br>Risk: {user_settings.get('risk_percent',1)}% • RR 1:{user_settings.get('rr_ratio',2.0)}<br>Currency: {user_settings.get('currency','ZAR')} {curr_sym}<br><a href='/settings' style='color:#10b981;text-decoration:none;font-weight:700'>Edit Settings →</a></div></div>
<div class='card'><div class='card-title'>Quick Actions</div><div style='display:flex;flex-direction:column;gap:2px;margin-top:8px'><a href='/dashboard-scan' onclick="this.querySelector('button').innerHTML='⏳ Scanning...'; this.querySelector('button').disabled=true;"><button class='btn-primary'>🔍 Scan Market Now</button></a><a href='/test-telegram' class='btn-secondary'>📤 Test Telegram</a><a href='/link-telegram' class='btn-secondary'>🔗 Link Telegram</a><a href='/export-journal' class='btn-secondary'>📥 Export Journal CSV</a><a href='/clear-tracked' class='btn-secondary' style='color:#ef4444'>Clear Tracked ({tracked_count}/{MAX_TRACKED})</a>{admin_link}</div></div>
</div>
<div style='max-width:1600px;margin:0 auto;padding:0 14px 14px'><div class='table-card'><div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:12px'><h3 style='margin:0;font-size:14px;font-weight:800'>Recent Activity</h3><span style='font-size:11px;color:#64748b;background:#0b1220;padding:5px 10px;border-radius:20px'>{stats['wins']}W / {stats['losses']}L • {stats['win_rate']}% WR</span></div><table><tr><th>Time</th><th>Symbol</th><th>Status</th><th>Result</th><th>PnL</th></tr>{rows}</table></div></div>
"""
    return pro_layout(content,"Dashboard", is_admin=is_admin)

@app.route("/settings", methods=["GET","POST"])
def settings_page():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"
    if request.method=="POST":
        new_settings={"account_size":float(request.form.get("account_size",142)),"lot_size":float(request.form.get("lot_size",0.01)),"leverage":request.form.get("leverage","1:500"),"risk_percent":max(0.1,min(float(request.form.get("risk_percent",1) or 1),MAX_RISK_PERCENT)),"rr_ratio":float(request.form.get("rr_ratio",2.0)),"rr_v26":True,"trade_news":True if request.form.get("trade_news")=="yes" else False,"spread_forex":0.7,"spread_gold":0.35,"spread_indices":2.0,"spread_crypto":10.0,"currency":request.form.get("currency","ZAR"),"trading_mode":("regular" if SCALP_LOCKED else request.form.get("trading_mode","regular")),"pullback_trades":request.form.get("pullback_trades")=="yes","pullback_v25":True,"smooth_mode":request.form.get("smooth_mode")=="yes","shift_guard":request.form.get("shift_guard")!="no","fast_trades":request.form.get("fast_trades")!="no","allow_over_risk":request.form.get("allow_over_risk")=="yes","one_per_group":request.form.get("one_per_group")!="no","smart_sizing":request.form.get("smart_sizing")=="yes","profit_lock_tips":request.form.get("profit_lock_tips")!="no","halfway_prompt":request.form.get("halfway_prompt")!="no","wave_test":request.form.get("wave_test")!="no","symbols":[x for x in request.form.getlist("symbols") if x in ALL_SYMBOLS][:MAX_SYMBOLS_PER_USER] or ALL_SYMBOLS[:MAX_SYMBOLS_PER_USER],"sessions":[x for x in request.form.getlist("sessions") if x in ALL_SESSIONS] or list(ALL_SESSIONS),"sessions_set":True}
        save_user_settings(email,new_settings)
        return redirect("/dashboard")
    s=get_user_settings(email)
    symbols_html="".join([f"<label style='display:flex;align-items:center;gap:6px;background:#0b1220;border:1px solid #1e293b;padding:8px 10px;border-radius:10px;font-size:11px;cursor:pointer'><input type='checkbox' name='symbols' value='{sym}' {'checked' if sym in s.get('symbols',[]) else ''}> {sym}</label>" for sym in ALL_SYMBOLS])
    sym_js = '<script>(function(){var M=__M__,b=[].slice.call(document.querySelectorAll("input[name=symbols]")),c=document.getElementById("symcount");function u(){var n=b.filter(function(x){return x.checked}).length;if(c)c.textContent=n+" / "+M+" selected"}b.forEach(function(x){x.addEventListener("change",function(){if(b.filter(function(y){return y.checked}).length>M){x.checked=false;alert("You can watch at most "+M+" symbols. Untick one first.")}u()})});u()})();</script>'.replace('__M__', str(MAX_SYMBOLS_PER_USER))
    curr=s.get('currency','ZAR'); mode=s.get('trading_mode','regular')
    currency_options="".join([f"<option value='{code}' {'selected' if curr==code else ''}>{code} - {info['symbol']} {info['name']}</option>" for code,info in CURRENCY_MAP.items()])
    content=f"""<div style='max-width:1100px;margin:0 auto;padding:14px'>
<h1 style='font-size:20px;font-weight:900;margin-bottom:4px'>Settings - Agent 35</h1>
<div style='display:grid;grid-template-columns:1fr;gap:12px;margin-top:12px'>{_open_trades_html(email, get_currency_symbol(s.get('currency','ZAR')))}</div>
<form method='post'>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin-top:16px'>
<input type='hidden' name='trading_mode' value='regular'>
<div class='card'><div class='card-title'>Currency</div><select name='currency' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'>{currency_options}</select></div>
<div class='card'><div class='card-title'>Account Size</div><input name='account_size' type='number' step='0.01' value='{s.get('account_size',142)}' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;border:1px solid #1e293b;background:#0b1220;color:white'></div>
<div class='card'><div class='card-title'>Lot Size</div><input name='lot_size' type='number' step='0.01' value='{s.get('lot_size',0.01)}' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;border:1px solid #1e293b;background:#0b1220;color:white'></div>
<div class='card'><div class='card-title'>Risk % per trade (recommended {RECOMMENDED_RISK_PERCENT:g}%, max {MAX_RISK_PERCENT:g}%)</div><input name='risk_percent' type='number' step='0.1' min='0.1' max='{MAX_RISK_PERCENT:g}' value='{s.get('risk_percent',1)}' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;border:1px solid #1e293b;background:#0b1220;color:white'></div>
<div class='card'><div class='card-title'>Leverage</div><select name='leverage' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'>{"".join([f"<option value='1:{lv}' {'selected' if s.get('leverage','1:500')==f'1:{lv}' else ''}>1:{lv}</option>" for lv in [10,20,30,50,100,200,400,500,1000,2000]])}</select></div>
<div class='card'><div class='card-title'>Risk Reward</div><select name='rr_ratio' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='1.5' {'selected' if str(s.get('rr_ratio'))=='1.5' else ''}>1:1.5 Scalp</option><option value='2' {'selected' if str(s.get('rr_ratio')) in ('2','2.0') else ''}>1:2 (recommended)</option><option value='2.5' {'selected' if str(s.get('rr_ratio'))=='2.5' else ''}>1:2.5</option><option value='3' {'selected' if str(s.get('rr_ratio'))=='3' else ''}>1:3 SMC</option></select></div>
<div class='card' style='border:2px solid #ef444455'><div class='card-title'>Avoid News</div><select name='trade_news' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('trade_news',True) else ''}>🟢 Trade through news — no blackout</option><option value='no' {'selected' if not s.get('trade_news',True) else ''}>🔴 Avoid news — block signals + auto-flag tracked trades near high-impact events</option></select></div>
<div class='card'><div class='card-title'>Sessions</div><div style='display:flex;flex-direction:column;gap:8px;margin-top:10px'>{"".join(f"<label style='display:flex;align-items:center;gap:8px;background:#0b1220;border:1px solid #1e293b;padding:10px 12px;border-radius:10px;font-size:12px;cursor:pointer'><input type='checkbox' name='sessions' value='{nm}' {'checked' if nm in s.get('sessions',[]) else ''}> <b>{nm}</b> <span style='color:#64748b'>{(SESSION_HOURS_UTC[nm][0]+2)%24:02d}:00-{(SESSION_HOURS_UTC[nm][1]+2)%24:02d}:00 SAST</span></label>" for nm in ALL_SESSIONS)}</div></div>
<div class='card'><div class='card-title'>Pullback trades (SMC)</div><select name='pullback_trades' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='no' {'selected' if not s.get('pullback_trades',False) else ''}>⚪ Off - only trade WITH the daily bias (recommended)</option><option value='yes' {'selected' if s.get('pullback_trades',False) else ''}>On - also trade the 1H move toward the daily order block</option></select></div>
</div>
<div class='card'><div class='card-title'>Trades bigger than my risk</div><select name='allow_over_risk' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='no' {'selected' if not s.get('allow_over_risk',False) else ''}>🛡️ Off - only send trades within my risk % (recommended)</option><option value='yes' {'selected' if s.get('allow_over_risk',False) else ''}>⚠️ On - also send trades that risk MORE than my risk %</option></select></div>
<div class='card'><div class='card-title'>Correlated trades</div><select name='one_per_group' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('one_per_group',True) else ''}>🛡️ One at a time - SPX500, US30 and NAS100 count as one trade (recommended)</option><option value='no' {'selected' if not s.get('one_per_group',True) else ''}>⚪ Allow several index trades together</option></select></div>
<div class='card'><div class='card-title'>Smart position sizing</div><select name='smart_sizing' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('smart_sizing',False) else ''}>📐 On - gold risks 1.5x your setting (max 3%), BTCUSD half</option><option value='no' {'selected' if not s.get('smart_sizing',False) else ''}>⚪ Off - the same risk % on every pair</option></select></div>
<div class='card'><div class='card-title'>Fast 1:1 trades</div><select name='fast_trades' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('fast_trades',eng.FAST_TRADES_DEFAULT) else ''}>⚡ On - also send quick 1:1 trades</option><option value='no' {'selected' if not s.get('fast_trades',eng.FAST_TRADES_DEFAULT) else ''}>⚪ Off - only trades that reach my reward ratio</option></select></div>
<div class='card'><div class='card-title'>Market-shift alert - close before a reversal</div><select name='shift_guard' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('shift_guard',True) else ''}>🛡️ On - warn me to close when the market turns</option><option value='no' {'selected' if not s.get('shift_guard',True) else ''}>⚪ Off - I only close at TP/SL</option></select></div>
<div class='card'><div class='card-title'>Halfway check-in</div><select name='halfway_prompt' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('halfway_prompt',True) else ''}>🔔 On - when a trade is halfway to its target, ask me: close now or keep going</option><option value='no' {'selected' if not s.get('halfway_prompt',True) else ''}>⚪ Off - no halfway message</option></select></div>
<div class='card'><div class='card-title'>Profit-lock tips &amp; contradiction heads-ups</div><select name='profit_lock_tips' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('profit_lock_tips',True) else ''}>💡 On - suggest a safer stop when a trade is well in profit, and warn me when a new signal leans against an open profitable trade</option><option value='no' {'selected' if not s.get('profit_lock_tips',True) else ''}>⚪ Off - no tips (suggestions only, the bot never moves anything)</option></select></div>
<div class='card'><div class='card-title'>🧪 Wave test signals</div><select name='wave_test' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='yes' {'selected' if s.get('wave_test',True) else ''}>🧪 On - while a trade is open, send up to 2 labelled TEST trades a day (with or against it) at half risk, to learn whether trading the market's waves helps</option><option value='no' {'selected' if not s.get('wave_test',True) else ''}>⚪ Off - normal signals only</option></select></div>
<div class='card'><div class='card-title'>Smooth mode - protect your profits</div><select name='smooth_mode' style='width:100%;padding:12px;margin-top:8px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'><option value='no' {'selected' if not s.get('smooth_mode',False) else ''}>⚪ Off - I manage my own stop</option><option value='yes' {'selected' if s.get('smooth_mode',False) else ''}>🔒 On - tell me when to move my stop</option></select></div>
<div class='card' style='margin-top:12px'><div class='card-title'>Watchlist (up to {MAX_SYMBOLS_PER_USER}) - <span id='symcount' style='color:#10b981'></span></div><div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(100px,1fr));gap:6px;max-height:380px;overflow-y:auto;margin-top:10px;padding-right:4px'>{symbols_html}</div></div>
{sym_js}
<button type='submit' class='btn-primary' style='margin-top:16px'>Save Settings - {mode.upper()} Mode</button>
</form></div>"""
    return pro_layout(content,"Settings", is_admin=is_admin)

# ================= NEWS LEAN: scoring, digest, page widgets =================

def _esc(x): return _html.escape(str(x if x is not None else ""))

def run_news_scoring(calls):
    """Score every logged lean whose release was 61+ minutes ago against real
    1-minute price candles (+5/+15/+60 min after the release). Mutates `calls`;
    returns a list of labels scored this run."""
    now = datetime.utcnow(); done = []
    for call in calls.values():
        if call.get("status") != "pending": continue
        T = datetime.fromisoformat(call["event_time_utc"])
        age = (now - T).total_seconds() / 60
        if age < 61: continue
        if age > 240:
            call["status"] = "no_data"; call["note"] = "price history was no longer available when scoring ran"
            continue
        candles = {}
        for sym in call["scored_symbols"]:
            try: data, _err = eng.get_values(sym, "1min", int(age) + 15)
            except Exception: data = None
            if data: candles[sym] = data
        call["attempts"] = call.get("attempts", 0) + 1
        outcome = nc.score_call(call, candles) if candles else None
        if outcome:
            call["outcome"] = outcome; call["status"] = "scored"; call["scored_at"] = now.isoformat()
            done.append(f"{call['currency']} {call.get('group')}")
    return done

def short_lean_line(lean, watchlist=None):
    if not lean or lean.get("mixed") or not lean.get("symbols"): return ""
    syms = {s: d for s, d in lean["symbols"].items() if watchlist is None or s in watchlist}
    if not syms: return ""
    order = {s: i for i, s in enumerate(nc.SCORE_PRIORITY)}; key = lambda s: (order.get(s, 99), s)
    bits = []
    for d in ("SELL", "BUY"):
        group = sorted((s for s, x in syms.items() if x == d), key=key)
        if group: bits.append(f"{d} " + ", ".join(group[:5]) + ("…" if len(group) > 5 else ""))
    return f"   ↳ lean ({lean['view']}, a guess): " + " · ".join(bits)

def build_digest_text(user_email, events, label, day, agg=None):
    """Morning/evening heads-up of the day's High-impact releases, SAST, limited to
    events that touch THIS user's watchlist. Returns '' if nothing relevant."""
    watch = set(get_user_settings(user_email).get("symbols", []))
    mine = [e for e in events if watch & {sym for sym in ALL_SYMBOLS if e["currency"] in nc.currencies_for_symbol(sym)}]
    if not mine: return ""
    leans = nc.compute_event_leans(mine); any_lean = False
    lines = [f"📅 HIGH-IMPACT NEWS — {label} ({day.strftime('%a %d %b')}, SAST)", ""]
    for c in nc.cluster_events(mine):
        for e in c["events"]:
            t = (e["time"] + timedelta(hours=2)).strftime("%H:%M")
            nums = f"  (fcst {e.get('forecast') or '—'} | prev {e.get('previous') or '—'})" if (e.get("forecast") or e.get("previous")) else ""
            lines.append(f"{t}  {e['currency']}  {e['name']}{nums}")
        ls = short_lean_line(leans.get((c["currency"], c["time"])), watch)
        if ls: lines.append(ls); any_lean = True
    lines += ["", "Expect volatility and wider spreads around these times."]
    if any_lean and agg is not None: lines.append(nc.track_record_text(agg))
    return "\n".join(lines)

def send_news_digest(events, label, day, tg_users, agg):
    sent = 0
    for user_email, info in tg_users.items():
        chat_id = info.get("chat_id")
        if not chat_id: continue
        text = build_digest_text(user_email, events, label, day, agg)
        if not text: continue
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": text})
        if res.get("ok"): sent += 1
        else: print(f"[NEWS DIGEST] send to {user_email} failed: {res.get('error')}", file=sys.stderr)
    return sent

def lean_card_html(lean, call, agg):
    box = "margin-top:10px;padding:10px;border-radius:10px;background:#0b1220;border:1px solid #334155"
    if lean.get("mixed"):
        return f"<div style='{box};font-size:11px;color:#94a3b8'>📊 News lean: <b>mixed</b> — the releases at this time point in opposite directions, so there is no lean.</div>"
    syms = lean["symbols"]; order = {s: i for i, s in enumerate(nc.SCORE_PRIORITY)}; key = lambda s: (order.get(s, 99), s)
    sells = sorted((s for s, d in syms.items() if d == "SELL"), key=key); buys = sorted((s for s, d in syms.items() if d == "BUY"), key=key)
    ex = lean["members"][0]
    outcome = ""
    if call and call.get("status") == "scored" and call.get("outcome"):
        p = call["outcome"]["primary"]; r = call["outcome"]["symbols"][p]
        res = {"hit": "✅ hit", "miss": "❌ miss", "flat": "➖ flat"}.get(r.get("res15"), "—")
        mv = r.get("move15"); mv_txt = f"{mv:+.2f}%" if mv is not None else "n/a"
        outcome = f"<div style='margin-top:8px;font-size:12px;font-weight:700'>Result: {_esc(p)} {r['dir']} → {mv_txt} after 15 min {res}{' · whipsaw (moved both ways)' if r.get('whipsaw') else ''}</div>"
    elif call:
        outcome = "<div style='margin-top:8px;font-size:11px;color:#64748b'>Logged — the result is scored about an hour after the release.</div>"
    return f"""<div style='{box}'>
<div style='font-size:11px;font-weight:800;color:#fbbf24'>📊 NEWS LEAN — experimental guess, not a signal</div>
<div style='font-size:11px;color:#cbd5e1;margin-top:4px;line-height:1.5'>{lean['agree']} of {lean['total']} {_esc(lean['currency'])} releases point to <b>{_esc(lean['view'])}</b> (e.g. {_esc(ex['name'])}: forecast {_esc(ex['forecast'])} vs previous {_esc(ex['previous'])}).</div>
<div style='font-size:12px;margin-top:6px'>{('<span style="color:#ef4444;font-weight:700">SELL</span> ' + ', '.join(sells[:8])) if sells else ''}{' · ' if sells and buys else ''}{('<span style="color:#10b981;font-weight:700">BUY</span> ' + ', '.join(buys[:8])) if buys else ''}</div>
<div style='font-size:10px;color:#64748b;margin-top:6px;line-height:1.5'>{_esc(nc.track_record_text(agg, lean.get('group')))}</div>
{outcome}
</div>"""

def scorecard_html(agg):
    o = agg["overall"]
    if not o["decided"]:
        return ""
    else:
        warn = f"<div style='font-size:10px;color:#f59e0b;margin-top:4px'>Only {o['decided']} releases scored so far.</div>" if o["decided"] < nc.MIN_TRUSTED_SAMPLE else ""
        rows = "".join(f"<tr><td>{_esc(g)}</td><td>{t['hits']}/{t['decided']}</td><td>{t['hit_rate']:.0f}%</td></tr>" for g, t in agg["by_group"].items() if t["decided"])
        recent = "".join(f"<div style='font-size:10px;color:#94a3b8'>{_esc(r['time'][5:16].replace('T',' '))} UTC · {_esc(r['currency'])} {_esc(r['group'])} · {_esc(r['symbol'])} {r['dir']} {('%+.2f%%' % r['move15']) if r['move15'] is not None else ''} {({'hit':'✅','miss':'❌','flat':'➖'}).get(r['res15'],'')}</div>" for r in agg["recent"][:5])
        body = (f"<div style='font-size:20px;font-weight:900;margin-top:6px'>{o['hits']}/{o['decided']} <span style='font-size:13px;color:#94a3b8'>({o['hit_rate']:.0f}% hit, price +15 min after release)</span></div>{warn}"
                f"<table style='margin-top:8px;font-size:11px'><tr><th>Release</th><th>Hits</th><th>Rate</th></tr>{rows}</table><div style='margin-top:8px'>{recent}</div>")
    return f"<div class='card' style='margin-bottom:12px'><div style='font-size:13px;font-weight:800'>📊 News-lean scorecard</div>{body}</div>"

@app.route("/news-status")
def news_status():
    """Live self-test of the whole news pipeline, as JSON: forces a fresh
    fetch, reports which source answered (or exactly why none did), event
    counts by impact, the next few high-impact events with their UTC time,
    and — for every symbol you watch — whether it is in a news blackout
    RIGHT NOW. Use it to confirm the calendar works and that event times
    match a known release (e.g. NFP is 12:30 UTC in summer, 13:30 in winter)."""
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); user_settings=get_user_settings(email)
    events = nc.fetch_calendar(force=True)
    by_impact = {}
    for e in events: by_impact[e["impact"]] = by_impact.get(e["impact"], 0) + 1
    nxt = nc.upcoming_high_impact(hours_ahead=24*7, min_impact="High")[:8]
    watch = user_settings.get("symbols", [])
    blackout_now = {}
    for s in watch:
        blocked, ev = nc.is_in_blackout(s, minutes_before=user_settings.get("news_blackout_before_min",15), minutes_after=user_settings.get("news_blackout_after_min",15))
        if blocked: blackout_now[s] = f"{ev['currency']} {ev['name']} @ {ev['time'].strftime('%H:%M')} UTC"
    return jsonify({
        "calendar": nc.status_summary(),
        "events_by_impact": by_impact,
        "next_high_impact": [{"currency": e["currency"], "name": e["name"], "utc": e["time"].strftime("%Y-%m-%d %H:%M"), "sast": (e["time"]+timedelta(hours=2)).strftime("%Y-%m-%d %H:%M"), "countdown": nc.countdown_str(e), "affects_your_watchlist": sorted(s for s in watch if e["currency"] in nc.currencies_for_symbol(s))} for e in nxt],
        "your_avoid_news_setting": "ON — signals are blocked ±15min around high-impact events" if not user_settings.get("trade_news", True) else "OFF — you trade through news, nothing is blocked (change in Settings)",
        "your_symbols_in_blackout_now": blackout_now,
        "server_utc_now": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
    })

@app.route("/all-signals")
@app.route("/dashboard-scan")
def dashboard_scan():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"; user_settings=get_user_settings(email)
    symbols_to_scan=user_settings.get("symbols", ALL_SYMBOLS[:12]); mode=user_settings.get("trading_mode","regular")
    # FIXED: was checking `s not in tracked` against a dict now keyed by
    # signal_id (never equal to a symbol string), so this always evaluated
    # true, AND len(tracked) was the whole system's count, not this user's —
    # meaning any user's page could show "Limit reached" for everyone,
    # everywhere, based on strangers' tracked trades. Now scoped to email.
    my_tracked_count = user_tracked_count(email)
    rows=""
    for s in symbols_to_scan[:30]:
        try:
            r=cached_analysis(s, user_settings); score=r.get('score',0); bias=r.get('bias','NEUTRAL'); entry=r.get('entry',0)
            entry_display=f"{float(entry):.{eng.price_decimals(s)}f}" if entry else "0"
            color="#10b981" if score>=7 else "#f59e0b" if score>=5 else "#ef4444"
            if r.get('signal'):
                if my_tracked_count>=MAX_TRACKED and not user_has_open_or_pending(email, s): signal_btn=f"<span class='pill' style='background:rgba(239,68,68,0.15);color:#ef4444'>Limit {MAX_TRACKED}</span>"
                elif user_has_open_or_pending(email, s): signal_btn=f"<span class='pill' style='background:rgba(245,158,11,0.15);color:#f59e0b'>Already sent</span>"
                else: signal_btn=f"<a href='/send-signal?symbol={s}' style='background:#10b981;color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-weight:700;font-size:11px'>Send {score}/10</a>"
            else: signal_btn=f"<span style='color:#64748b;font-size:10px;display:inline-block;max-width:420px;white-space:normal;line-height:1.35' title='{_html.escape(r.get('reason',''))}'>{_html.escape(r.get('reason','')[:170])}</span>"
            rows+=f"<tr><td style='font-weight:700'><a href='/market-map?symbol={s}' style='color:inherit;text-decoration:none' title='Open the market map'>{s} 🗺️</a><div style='font-size:9px;color:#64748b'>{entry_display}</div></td><td><span class='pill' style='background:{color}22;color:{color};border:1px solid {color}44'>{score}/10</span></td><td>{bias}</td><td>{'✅ SEND' if r.get('signal') else '⏳ Wait'}</td><td>{signal_btn}</td></tr>"
        except Exception as e:
            err_msg = str(e)
            if "429" in err_msg or "rate" in err_msg.lower():
                rows+=f"<tr><td style='font-weight:700'>{s}</td><td colspan=4><span class='pill' style='background:rgba(245,158,11,0.15);color:#f59e0b'>Rate limited — try again shortly</span></td></tr>"
            else:
                rows+=f"<tr><td>{s}</td><td colspan=4 style='color:#ef4444;font-size:10px'>{err_msg[:50]}</td></tr>"
    mode_badge = "🎯 REGULAR MODE"
    content=f"""<div style='max-width:1600px;margin:0 auto;padding:14px'>
<div class='table-card'><div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px'><div><h2 style='font-size:16px;font-weight:800;margin:0'>Market Scan</h2></div><a href='/clear-tracked' style='background:#1e293b;border:1px solid #334155;color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-size:11px'>Clear Tracked</a></div>
<table><tr><th>Symbol</th><th>Score</th><th>Bias</th><th>Signal</th><th>Action</th></tr>{rows}</table></div></div>"""
    return pro_layout(content,"All Signals", is_admin=is_admin)

_MAP_CACHE = {}

@app.route("/market-map")
def market_map_page():
    """What the bot sees on one symbol: daily bias, premium/discount on each timeframe, unmitigated order blocks,
    untaken liquidity above/below, and what the SMC logic is waiting for."""
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"; us=get_user_settings(email)
    sym=request.args.get("symbol") or (us.get("symbols") or ["EURUSD"])[0]
    if sym not in ALL_SYMBOLS: sym="EURUSD"
    hit=_MAP_CACHE.get(sym); now=time.time()
    if hit and now-hit[0] < 180: m=hit[1]
    else:
        try: m=eng.market_map(sym)
        except Exception as e: m={"symbol":sym,"error":str(e)[:150]}
        _MAP_CACHE[sym]=(now,m)
    opts="".join(f"<option value='{x}' {'selected' if x==sym else ''}>{x}</option>" for x in (us.get("symbols") or ["EURUSD"]) + ([sym] if sym not in (us.get("symbols") or []) else []))
    head=f"<form method='get' style='margin:0 0 14px'><select name='symbol' onchange='this.form.submit()' style='padding:10px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'>{opts}</select></form>"
    if m.get("error"):
        body=f"<div class='card'><p style='color:#fca5a5'>{_esc(m['error'])}</p></div>"
    else:
        dp=eng.price_decimals(sym); f=lambda v:f"{v:.{dp}f}"
        atr_h1=m.get("atr_h1") or 1
        try: r=cached_analysis(sym, us); status=r.get("reason","")
        except Exception as e: status="(analysis not available right now - try again in a minute)"
        def bias_chip(b): 
            col={"BULLISH":"#10b981","BEARISH":"#ef4444"}.get(b,"#94a3b8"); return f"<span class='pill' style='background:{col}22;color:{col};border:1px solid {col}44'>{b}</span>"
        z="".join(f"<tr><td style='font-weight:700'>{k}</td><td>{v['pct']}%</td><td>{v['zone']}</td><td style='color:#64748b'>{f(v['low'])} - {f(v['high'])}</td></tr>" for k,v in m["zones"].items())
        def ob_rows(lst, label):
            if not lst: return f"<tr><td colspan=3 style='color:#64748b'>No unmitigated {label} order blocks nearby</td></tr>"
            return "".join(f"<tr><td style='font-weight:700'>{o['tf']}</td><td>{f(o['low'])} - {f(o['high'])}</td><td style='color:#94a3b8'>{abs(o['dist'])/atr_h1:.1f} ATR {'below' if label=='bullish' and o['dist']>0 else 'above' if label=='bearish' and o['dist']>0 else 'inside'}</td></tr>" for o in lst)
        def liq_rows(lst):
            if not lst: return "<tr><td colspan=2 style='color:#64748b'>None nearby</td></tr>"
            return "".join(f"<tr><td>{_esc(p['name'])}</td><td style='font-weight:700'>{f(p['level'])}</td></tr>" for p in lst)
        body=f"""<div class='card'><div style='display:flex;gap:10px;align-items:center;flex-wrap:wrap'><div style='font-size:18px;font-weight:900'>{sym}</div><div style='font-size:15px'>{f(m['price'])}</div>Daily {bias_chip(m['daily_bias'])} 4H {bias_chip(m['bias_4h'])}</div>
<div style='margin-top:10px;font-size:12px;color:#cbd5e1;line-height:1.5'><b>What the bot is doing:</b> {_esc(status)}</div>
<div style='margin-top:6px;font-size:11px;color:#64748b'>Last 1H structure break: {_esc(m.get('last_1h_break') or 'none yet')}</div></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;margin-top:12px'>
<div class='card'><div class='card-title'>Premium / discount by timeframe</div><table style='font-size:12px'><tr><th>TF</th><th>Range</th><th>Zone</th><th>Range low-high</th></tr>{z}</table></div>
<div class='card'><div class='card-title'>🟢 Bullish order blocks (unmitigated)</div><table style='font-size:12px'><tr><th>TF</th><th>Zone</th><th>Distance</th></tr>{ob_rows(m['bull_obs'],'bullish')}</table></div>
<div class='card'><div class='card-title'>🔴 Bearish order blocks (unmitigated)</div><table style='font-size:12px'><tr><th>TF</th><th>Zone</th><th>Distance</th></tr>{ob_rows(m['bear_obs'],'bearish')}</table></div>
<div class='card'><div class='card-title'>Untaken sell-side liquidity (below price)</div><table style='font-size:12px'>{liq_rows(m['liquidity_below'])}</table></div>
<div class='card'><div class='card-title'>Untaken buy-side liquidity (above price)</div><table style='font-size:12px'>{liq_rows(m['liquidity_above'])}</table></div></div>
<p style='font-size:11px;color:#64748b;margin-top:12px;line-height:1.5'>Order blocks use the same rules as the signals: the candle that launched a structure break, not yet closed through, and sitting in the correct half of that timeframe's range. Liquidity = swing highs/lows, equal highs/lows and previous-day / 5-day extremes that price has not traded through since. Refreshes every 3 minutes.</p>"""
    return pro_layout(f"<div style='max-width:1000px;margin:0 auto;padding:14px'><h1 style='font-size:20px;font-weight:900;margin:0 0 10px'>🗺️ Market Map</h1>{head}{body}</div>","All Signals", is_admin=is_admin)

@app.route("/news")
@app.route("/a45/news")
def news_page():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"; user_settings=get_user_settings(email)
    if not NEWS_MODULE_OK:
        return pro_layout("<div style='max-width:700px;margin:40px auto'><div class='card' style='border:1px solid #ef444455'><h2 style='font-size:15px'>⚠️ Files out of sync</h2><p style='color:#94a3b8;font-size:13px;line-height:1.6'>app.py and news_calendar.py are from different deliveries, so the calendar can't load. Upload BOTH files from the same delivery and redeploy. (Check /health: it shows each file's build.)</p></div></div>", "News", is_admin=is_admin)
    watched = set(user_settings.get("symbols", []))
    if request.path.startswith("/a45"):
        try: watched = set(a45.get_settings(_a45_ctx, email)["symbols"])
        except Exception: pass

    # Impact filter — defaults to ALL events. ("Low+" arrives as "Low " because a
    # raw + in a URL means space; accept both so the Low+/Medium+ buttons work.)
    impact_filter = request.args.get("impact", "All").replace(" ", "+")
    min_impact_map = {"All": "None", "Low+": "Low", "Medium+": "Medium", "High": "High"}
    if impact_filter not in min_impact_map: impact_filter = "All"

    # "Refresh now" button: forces a live fetch, at most once a minute.
    if request.args.get("refresh") == "1":
        last = nc.STATUS.get("last_attempt")
        if not last or (datetime.utcnow() - last).total_seconds() > 60:
            nc.fetch_calendar(force=True)

    # lookback_minutes=60 keeps an event on screen (as "in progress") for an
    # hour after it fires instead of vanishing the second it starts.
    events = nc.upcoming_high_impact(hours_ahead=168, min_impact=min_impact_map[impact_filter], lookback_minutes=60)
    st = nc.status_summary()
    calls = load_json(NEWS_CALLS_FILE, dict); agg = nc.aggregate(calls)
    leans = nc.compute_event_leans(nc.fetch_calendar())

    refresh_btn = f"<a href='/news?impact={quote(impact_filter)}&refresh=1' style='color:#10b981;font-size:11px;text-decoration:none;margin-left:8px'>↻ Refresh now</a>"
    import_link = " · <a href='/news-import' style='color:#10b981'>import by hand (admin)</a>" if is_admin else ""
    if not is_admin:
        feed_banner = ""      # users do not need to see data-feed / calendar-feed problems (admin still sees them)
    elif st["ok"]:
        feed_banner = f"<div style='font-size:11px;color:#64748b;margin:0 0 10px'>Source: {_esc(st['source'])} · {st['event_count']} events this week · updated {st['last_success_utc'][11:16]} UTC{refresh_btn}</div>"
    elif st["event_count"]:
        feed_banner = f"<div class='card' style='border:1px solid #f59e0b55;margin-bottom:12px'><div style='font-weight:800;color:#fbbf24'>⚠️ Showing an older calendar ({_esc(st['source'])})</div><div style='font-size:12px;color:#94a3b8;margin-top:6px;word-break:break-word'>Live feed problem: {_esc(st['last_error'])}</div><div style='font-size:11px;color:#64748b;margin-top:6px'>Scheduled times rarely change, so this is still useful. Retrying automatically.{refresh_btn}{import_link} · <a href='/news-status' style='color:#10b981'>details</a></div></div>"
    else:
        feed_banner = f"<div class='card' style='border:1px solid #ef444455;margin-bottom:12px'><div style='font-weight:800;color:#fca5a5'>⚠️ Calendar feed unavailable</div><div style='font-size:12px;color:#94a3b8;margin-top:6px;word-break:break-word'>{_esc(st['last_error']) or 'No fetch attempted yet — refresh in a moment.'}</div><div style='font-size:11px;color:#64748b;margin-top:6px'>News blackout and alerts are paused until the feed responds (retrying automatically).{refresh_btn}{import_link} · <a href='/news-status' style='color:#10b981'>details</a></div></div>"

    settings_all = load_json(SETTINGS_FILE, dict) if is_admin else {}
    IMPACT_COLORS = {"High": ("rgba(239,68,68,0.15)", "#ef4444"), "Medium": ("rgba(245,158,11,0.15)", "#f59e0b"), "Low": ("rgba(100,116,139,0.15)", "#94a3b8"), "None": ("rgba(100,116,139,0.1)", "#64748b")}

    cards = ""; shown_clusters = set()
    if not events and st["ok"]:
        cards = "<div class='card'><p style='color:#64748b;text-align:center;padding:20px'>No events in the next 7 days for this filter.</p></div>"
    for e in events:
        correlated = sorted([s for s in ALL_SYMBOLS if e["currency"] in nc.currencies_for_symbol(s)])
        watched_hit = [s for s in correlated if s in watched]
        bg, fg = IMPACT_COLORS.get(e.get("impact","None"), IMPACT_COLORS["None"])
        highlight = "border:1px solid #ef444455;background:linear-gradient(135deg,#1a0f0f,#151e32)" if watched_hit else ""
        watch_note = f"<div style='margin-top:8px;font-size:11px;color:#fca5a5'>⚠️ Affects {len(watched_hit)} symbol(s) on your watchlist: {', '.join(watched_hit[:8])}{'…' if len(watched_hit)>8 else ''}</div>" if watched_hit else ""

        # Once the real number has printed (JBlanked source only), note the surprise vs forecast.
        surprise_note = ""
        if e.get("actual") not in (None, "", "—"):
            actual_v = nc.parse_number(e.get("actual")); forecast_v = nc.parse_number(e.get("forecast"))
            if actual_v is not None and forecast_v is not None and abs(actual_v - forecast_v) > 1e-9:
                direction_word = "above" if actual_v > forecast_v else "below"
                surprise_note = f"<div style='margin-top:8px;font-size:11px;color:#fbbf24'>📣 Printed {direction_word} forecast ({_esc(e.get('actual'))} vs {_esc(e.get('forecast'))} exp) — expect elevated volatility on correlated symbols now that this is real data.</div>"

        exposed_note = ""
        if is_admin and correlated:
            exposed_users = []
            for u_email, s in settings_all.items():
                u_symbols = set(s.get("symbols", []))
                if u_symbols & set(correlated) and s.get("trade_news", True):
                    exposed_users.append(u_email)
            if exposed_users:
                exposed_note = f"<div style='margin-top:8px;font-size:11px;color:#60a5fa'>👤 Trading through this news (Avoid News OFF, symbol watched): {', '.join(exposed_users[:10])}{'…' if len(exposed_users)>10 else ''}</div>"

        lean_note = ""
        ckey = (e["currency"], e["time"])
        if e["impact"] == "High" and ckey in leans and ckey not in shown_clusters:
            shown_clusters.add(ckey)
            lean_note = lean_card_html(leans[ckey], calls.get(leans[ckey]["cluster_id"]), agg)

        cards += f"""<div class='card' style='{highlight}'>
<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px'>
<div><span class='pill' style='background:{bg};color:{fg}'>{_esc(e['currency'])} {_esc(e.get('impact','')).upper()}</span></div>
<div style='color:#64748b;font-size:11px;font-weight:700'>{nc.countdown_str(e)} • {e['time'].strftime('%a %H:%M UTC')} · {(e['time']+timedelta(hours=2)).strftime('%H:%M')} SAST</div>
</div>
<h3 style='margin:10px 0 4px;font-size:15px'>{_esc(e['name'])}</h3>
<div style='display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:8px;font-size:11px'>
<div><div style='color:#64748b'>FORECAST</div><div style='font-weight:700'>{_esc(e.get('forecast') or '—')}</div></div>
<div><div style='color:#64748b'>PREVIOUS</div><div style='font-weight:700'>{_esc(e.get('previous') or '—')}</div></div>
<div><div style='color:#64748b'>ACTUAL</div><div style='font-weight:700'>{_esc(e.get('actual') or '—')}</div></div>
</div>
<div style='margin-top:10px;font-size:11px;color:#64748b'>Correlated: {', '.join(correlated[:10]) if correlated else '—'}{'…' if len(correlated)>10 else ''}</div>
{watch_note}
{lean_note}
{surprise_note}
{exposed_note}
</div>"""

    def filter_btn(label):
        active = impact_filter == label
        style = "background:#10b981;color:white;border:1px solid #10b981" if active else "background:#151e32;border:1px solid #1e293b;color:#94a3b8"
        return f"<a href='/news?impact={quote(label)}' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{style}'>{label}</a>"

    content = f"""<div style='max-width:900px;margin:0 auto;padding:14px'>
<h1 style='font-size:20px;font-weight:900;margin:0 0 4px'>🗓️ Economic Calendar</h1>
{scorecard_html(agg)}
<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px'>{filter_btn("All")}{filter_btn("Low+")}{filter_btn("Medium+")}{filter_btn("High")}</div>
{feed_banner}
<div style='display:grid;gap:12px'>{cards}</div>
</div>"""
    return pro_layout(content, "News", is_admin=is_admin)

@app.route("/news-import", methods=["GET","POST"])
def news_import():
    """Admin-only fallback for when the free feed rate-limits the server (HTTP 429):
    open the feed URL in your own browser, copy everything, paste it here."""
    email=session.get("user")
    if email!="admin@agent35.com": return redirect("/login")
    msg=""
    if request.method=="POST":
        try:
            n=nc.import_manual(request.form.get("json","").strip())
            msg=f"<div style='color:#10b981;font-weight:700;margin-bottom:10px'>Loaded {n} events. The News tab now shows them (and they are saved).</div>"
        except Exception as ex:
            msg=f"<div style='color:#fca5a5;margin-bottom:10px'>Couldn't import: {_esc(str(ex)[:200])}</div>"
    return pro_layout(f"""<div style='max-width:700px;margin:30px auto'><div class='card'><h2 style='font-size:15px'>Import the calendar by hand</h2>
<p style='color:#94a3b8;font-size:12px;line-height:1.6'>1. Open <a style='color:#10b981' target='_blank' href='https://nfs.faireconomy.media/ff_calendar_thisweek.json'>this link</a> in your browser (and on Thu–Sun also the same link with <b>nextweek</b> instead of thisweek).<br>2. Select all (Ctrl+A), copy (Ctrl+C).<br>3. Paste below and press Import. Do next week separately after this week.</p>{msg}
<form method='post'><textarea name='json' rows='10' style='width:100%;padding:10px;border-radius:10px;border:1px solid #1e293b;background:#0b1220;color:white;font-size:11px' placeholder='[{{"title":"CPI m/m","country":"USD",...}}]' required></textarea>
<button style='background:#10b981;color:white;padding:12px;width:100%;border:0;border-radius:10px;font-weight:800;margin-top:10px;cursor:pointer'>Import</button></form></div></div>""","News",is_admin=True)

@app.route("/news-scorecard")
def news_scorecard():
    """The lean's track record as JSON (also lists logged-but-unscored calls)."""
    if not session.get("user"): return redirect("/login")
    calls = load_json(NEWS_CALLS_FILE, dict)
    pending = [{"release": f"{c['currency']} {c.get('group')} @ {c['event_time_utc']}Z", "view": c.get("view"), "status": c.get("status"), "attempts": c.get("attempts", 0)} for c in calls.values() if c.get("status") != "scored"]
    return jsonify({"scorecard": nc.aggregate(calls), "not_yet_scored": pending})

@app.route("/news-digest-preview")
def news_digest_preview():
    """What today's / tomorrow's Telegram digest would say for YOU, right now.
    Add ?send=1 to also send it to your own Telegram."""
    if not session.get("user"): return redirect("/login")
    email = session.get("user"); agg = nc.aggregate(load_json(NEWS_CALLS_FILE, dict))
    sast_now = datetime.utcnow() + timedelta(hours=2)
    out = {}
    for label, day, not_before in (("today", sast_now.date(), datetime.utcnow()), ("tomorrow", (sast_now + timedelta(days=1)).date(), None)):
        evs = nc.events_on_sast_day(day, "High", not_before=not_before)
        out[label] = build_digest_text(email, evs, label, day, agg) or "(no High-impact events touching your watchlist)"
    if request.args.get("send") == "1":
        chat_id = get_user_chat_id(email)
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": out["today"] + "\n\n— — —\n\n" + out["tomorrow"]}) if chat_id else {"ok": False, "error": "no Telegram linked"}
        out["sent_to_your_telegram"] = bool(res.get("ok")) or res.get("error")
    out["calendar"] = nc.status_summary()
    return jsonify(out)

@app.route("/journal")
def journal_page():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"
    # FIXED: was loading the WHOLE system's journal for anyone logged in —
    # scoped to this user's own entries now, same as /dashboard.
    journal=[j for j in load_json(JOURNAL_FILE, list) if j.get("email")==email]
    user_set=get_user_settings(email); curr_sym=get_currency_symbol(user_set.get("currency","ZAR"))
    stats=calculate_pnl_stats(journal, user_set.get("currency","ZAR")); period=request.args.get("period","all"); now=datetime.now()
    if period=="today": filtered=[j for j in journal if j.get("date")==now.strftime("%Y-%m-%d")]
    elif period=="week":
        week_start=(now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        filtered=[j for j in journal if j.get("date","")>=week_start]
    elif period=="month": filtered=[j for j in journal if j.get("date","").startswith(now.strftime("%Y-%m"))]
    elif period=="year": filtered=[j for j in journal if j.get("date","").startswith(now.strftime("%Y"))]
    else: filtered=journal
    rows="".join([f"<tr><td>{j.get('time')}</td><td style='font-weight:700'>{j.get('symbol')}</td><td><span class='pill {('pill-win' if 'WIN' in j.get('result','') else 'pill-loss' if 'LOSS' in j.get('result','') else 'pill-took')}'>{j.get('status')}</span></td><td>{j.get('result')}</td><td style='font-weight:700'>{get_currency_symbol(j.get('currency') or 'ZAR')}{j.get('pnl',0)}</td><td style='color:#64748b'>{j.get('date','')}</td></tr>" for j in reversed(filtered[-200:])])
    def get_style(p): return "background:#10b981;color:white;border:1px solid #10b981" if period==p else "background:#151e32;border:1px solid #1e293b;color:#94a3b8"
    content=f"""<div style='max-width:1400px;margin:0 auto;padding:14px'>
<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px'><h1 style='font-size:20px;font-weight:900;margin:0'>Journal</h1><a href='/export-journal' class='btn-secondary' style='margin:0;display:inline-block'>Export CSV</a></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:14px 0'>
<div class='card'><div class='card-title'>Today</div><div class='card-value' style='font-size:18px;color:{"#10b981" if stats['daily']>=0 else "#ef4444"}'>{curr_sym}{stats['daily']:.2f}</div></div>
<div class='card'><div class='card-title'>This Week</div><div class='card-value' style='font-size:18px'>{curr_sym}{stats['weekly']:.2f}</div></div>
<div class='card'><div class='card-title'>This Month</div><div class='card-value' style='font-size:18px'>{curr_sym}{stats['monthly']:.2f}</div></div>
<div class='card'><div class='card-title'>Total PnL</div><div class='card-value' style='font-size:18px;color:{"#10b981" if stats['total_pnl']>=0 else "#ef4444"}'>{curr_sym}{stats['total_pnl']:.2f}</div></div>
</div>
<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px'>
<a href='/journal?period=all' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{get_style("all")}'>All</a>
<a href='/journal?period=today' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{get_style("today")}'>Today</a>
<a href='/journal?period=week' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{get_style("week")}'>Week</a>
<a href='/journal?period=month' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{get_style("month")}'>Month</a>
<a href='/journal?period=year' style='padding:7px 14px;border-radius:20px;text-decoration:none;font-size:11px;font-weight:600;{get_style("year")}'>Year</a>
</div>
<div class='table-card'><table><tr><th>Time</th><th>Symbol</th><th>Status</th><th>Result</th><th>PnL</th><th>Date</th></tr>{rows if rows else "<tr><td colspan=6 style='text-align:center;color:#64748b;padding:20px'>No trades yet</td></tr>"}</table></div>
</div>"""
    return pro_layout(content,"Journal", is_admin=is_admin)

@app.route("/referral")
def referral_page():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"; my_code=generate_ref_code(email)
    ref_count=get_ref_count_and_auto_upgrade(email); auth=load_json(AUTH_FILE, dict)
    paid_set=paid_referee_emails(); pend_set={r.get("user") for r in load_json(USERS_FILE, dict).values() if isinstance(r, dict) and r.get("status")=="pending"}
    my_refs=[{"email":e,"plan":("Paid ✅ counted" if e in paid_set else ("Payment pending approval" if e in pend_set else "Not paid yet")),"date":auth[e].get("created","")[:10]} for e in referees_of(my_code, email, auth)]
    ref_rows="".join([f"<tr><td style='font-weight:600'>{r['email'][:24]}</td><td><span class='pill { 'pill-win' if r['plan'].startswith('Paid') else 'pill-loss'}'>{r['plan'][:20]}</span></td><td style='color:#64748b'>{r['date']}</td></tr>" for r in my_refs[-20:]]) or "<tr><td colspan=3 style='text-align:center;color:#64748b;padding:16px'>No referrals yet.</td></tr>"
    progress_pct = min(ref_count*10,100)
    content=f"""<div style='max-width:900px;margin:0 auto;padding:14px'>
<h1 style='font-size:22px;font-weight:900;margin:0'>Referral Program</h1><p style='color:#64748b;font-size:13px;margin:6px 0 16px'>Invite 10 friends who buy a plan → Get Lifetime FREE worth R5000</p>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px'>
<div class='card' style='border:1px solid #10b98133'><div class='card-title'>Your Referral Code</div><div class='card-value' style='color:#10b981;letter-spacing:1px'>{my_code}</div>
<div style='background:#0b1220;border-radius:10px;padding:12px;margin-top:12px'><div style='font-size:11px;color:#94a3b8;margin-bottom:6px'>Your Referral Link (click copy):</div><div style='background:#050a14;padding:10px;border-radius:8px;font-size:11px;word-break:break-all;border:1px solid #1e293b'>https://agent-35-trading-bot.onrender.com/register?ref={my_code}</div>
<button onclick="navigator.clipboard.writeText('https://agent-35-trading-bot.onrender.com/register?ref={my_code}');alert('Copied!')" style='background:#10b981;color:white;border:none;padding:8px 14px;border-radius:8px;font-weight:700;margin-top:8px;width:100%;cursor:pointer'>Copy Link</button></div></div>
<div class='card'><div class='card-title'>Progress to Free Lifetime</div><div class='card-value'>{ref_count} / 10 Referrals</div>
<div style='background:#0b1220;border-radius:10px;height:10px;margin-top:12px;overflow:hidden'><div style='background:linear-gradient(90deg,#10b981,#059669);height:100%;width:{progress_pct}%;border-radius:10px;transition:width 0.5s'></div></div>
<div class='card-sub' style='margin-top:8px'>{'🎉 You unlocked FREE Lifetime! Contact admin for activation.' if ref_count>=10 else f'{10-ref_count} more paid referrals to go'}</div>
</div>
</div>
<div class='table-card' style='margin-top:12px'><h3 style='margin:0 0 12px;font-size:14px;font-weight:800'>Your Referrals ({len(my_refs)})</h3><table><tr><th>Email</th><th>Payment</th><th>Joined</th></tr>{ref_rows}</table></div>
</div>"""
    return pro_layout(content,"Referral", is_admin=is_admin)

@app.route("/plans")
def plans_page():
    is_admin=session.get("user")=="admin@agent35.com"; email=session.get("user","")
    user_set=get_user_settings(email or "admin@agent35.com"); curr_sym=get_currency_symbol(user_set.get("currency","ZAR"))
    content=f"""<div style='max-width:1000px;margin:0 auto;padding:14px'>
<h1 style='font-size:22px;font-weight:900;margin:0'>Choose Your Plan</h1><div style='height:14px'></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px'>
<div class='card' style='border:1px solid #1e293b'><div style='display:flex;justify-content:space-between;align-items:center'><h3 style='margin:0;font-size:16px'>Yearly</h3><span class='pill pill-took'>Most Popular</span></div><div class='card-value' style='margin:12px 0'>R500 <span style='font-size:13px;color:#64748b;font-weight:500'>/ year</span></div><div style='font-size:12px;color:#94a3b8;line-height:1.6'>
✅ Agent 35 and Agent 45 signals on Telegram<br>
✅ All pairs: forex, gold, oil, indices, crypto<br>
✅ Journal and export<br>
</div><a href='/pay?plan=yearly' style='display:block;background:#10b981;color:white;text-align:center;padding:12px;border-radius:12px;text-decoration:none;font-weight:800;margin-top:16px'>Choose Yearly</a></div>
<div class='card' style='border:1px solid #f59e0b44; background:linear-gradient(135deg,#1a1508 0%,#151e32 100%)'><div style='display:flex;justify-content:space-between;align-items:center'><h3 style='margin:0;font-size:16px'>Lifetime</h3><span style='background:#f59e0b;color:white;padding:4px 10px;border-radius:20px;font-size:10px;font-weight:800'>BEST VALUE</span></div><div class='card-value' style='margin:12px 0;color:#fbbf24'>R5000 <span style='font-size:13px;color:#94a3b8;font-weight:500'>once</span></div><div style='font-size:12px;color:#94a3b8;line-height:1.6'>
✅ Everything in Yearly<br>
✅ Lifetime updates<br>
✅ Priority support<br>
</div><a href='/pay?plan=lifetime' style='display:block;background:linear-gradient(135deg,#f59e0b,#d97706);color:white;text-align:center;padding:12px;border-radius:12px;text-decoration:none;font-weight:800;margin-top:16px'>Choose Lifetime</a></div>
<div class='card' style='border:1px solid #6366f155;background:linear-gradient(135deg,#12142b 0%,#151e32 100%);opacity:0.95'><div style='display:flex;justify-content:space-between;align-items:center'><h3 style='margin:0;font-size:16px'>🤖 Auto-Trade add-on</h3><span style='background:#6366f1;color:white;padding:4px 10px;border-radius:20px;font-size:10px;font-weight:800'>COMING SOON</span></div><div class='card-value' style='margin:12px 0;color:#a5b4fc'>$200 <span style='font-size:13px;color:#94a3b8;font-weight:500'>/ month</span></div><div style='font-size:12px;color:#94a3b8;line-height:1.6'>
✅ Connect your MT5 account<br>
✅ Agent 35 and Agent 45 trades placed for you<br>
✅ Daily loss limit and profit target<br>
✅ Split take-profits, trailing stop<br>
✅ Pause and emergency stop buttons<br>
<span style='color:#64748b'>Needs an active Yearly or Lifetime plan.</span>
</div><div style='display:block;background:#1e293b;color:#94a3b8;text-align:center;padding:12px;border-radius:12px;font-weight:800;margin-top:16px;border:1px solid #334155'>🔒 Not open yet</div></div>
</div>
<div class='card' style='margin-top:14px'><h3 style='margin:0 0 8px;font-size:14px'>How to Pay - Capitec Business</h3><div style='background:#0b1220;padding:14px;border-radius:10px;border:1px solid #1e293b'><div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;font-size:12px'><div><div style='color:#64748b;font-size:10px'>BANK</div><div style='font-weight:700'>Capitec Business</div></div><div><div style='color:#64748b;font-size:10px'>ACCOUNT NUMBER</div><div style='font-weight:700;font-family:monospace'>2586572676</div></div><div><div style='color:#64748b;font-size:10px'>REFERENCE</div><div style='font-weight:700'>A35-{'XXXX' if not email else email[:4].upper()}</div></div><div><div style='color:#64748b;font-size:10px'>AMOUNT</div><div style='font-weight:700;color:#10b981'>R500 Yearly or R5000 Lifetime</div></div></div></div></div>
</div>"""
    return pro_layout(content,"Plans", is_admin=is_admin)

@app.route("/holidays")
def holidays_page():
    """Public list of bank holidays when the bot does not trade the affected pairs (market_holidays.py)."""
    is_admin = session.get("user") == "admin@agent35.com"
    try:
        import market_holidays as mh; rows = mh.upcoming(days=200)
    except Exception: rows = []
    tr = "".join(f"<tr><td style='padding:8px 6px;white-space:nowrap'>{d.strftime('%a %d %b %Y')}</td><td style='padding:8px 6px'>{n}</td><td style='padding:8px 6px;color:#94a3b8'>{w}</td><td style='padding:8px 6px;white-space:nowrap;color:#94a3b8'>{h}</td></tr>" for d, n, w, h in rows) or "<tr><td colspan=4 style='padding:12px'>No holidays loaded.</td></tr>"
    content = f"""<div style='max-width:1000px;margin:0 auto;padding:14px'><h1 style='font-size:22px;font-weight:900;margin:0 0 6px'>Bank holidays - when the bot stays out</h1>
<div style='font-size:13px;color:#94a3b8;line-height:1.6;margin-bottom:14px'>On days when banks are closed, forex, gold and indices trade thinly: spreads widen and prices spike, which can trigger stops that a normal market would not. On the days and hours below the bot sends no signals for the affected pairs, and a stop or target only counts once a candle closes beyond it. Crypto trades every day and is never paused. Times are UTC (South Africa is UTC+2).</div>
<div class='card' style='overflow-x:auto'><table style='width:100%;border-collapse:collapse;font-size:13px'><tr style='text-align:left;color:#64748b;font-size:11px'><th style='padding:6px'>DATE</th><th style='padding:6px'>HOLIDAY</th><th style='padding:6px'>NOT TRADED</th><th style='padding:6px'>WHEN</th></tr>{tr}</table></div></div>"""
    return pro_layout(content, "Holidays", is_admin=is_admin)

@app.route("/guide")
def guide_page():
    is_admin=session.get("user")=="admin@agent35.com"
    def card(title, body): return f"<div class='card'><h3 style='margin:0 0 8px;font-size:14px'>{title}</h3><div style='font-size:12px;color:#cbd5e1;line-height:1.7'>{body}</div></div>"
    content=f"""<div style='max-width:900px;margin:0 auto;padding:14px'>
<h1 style='font-size:22px;font-weight:900;margin:0 0 16px'>User Guide</h1>
<div style='display:grid;gap:12px'>
{card("🏦 Bank holidays", "On days when banks are closed (Christmas, New Year, Good Friday and national bank holidays) the market is thin and prices spike, so the bot sends no signals on the affected pairs. Crypto is not affected. <a href='/holidays' style='color:#10b981'>See the full list</a>.")}
{card("🚀 Quick start", "1. <b>Link Telegram</b>: open the link page, press Start in the bot and paste your Chat ID.<br>2. <b>Settings</b>: account size, currency, risk 1%, reward 1:2.<br>3. <b>Watchlist</b>: XAUUSD, SPX500, NAS100, EURUSD, BTCUSD, US30.<br>4. <b>Agent 45</b> (top menu): switch it on, pick XAUUSD, risk 0.5% to 1%.<br>5. When a signal arrives, place the trade with the exact stop loss and take profit, then press <b>TOOK ENTRY</b>.")}
{card("🎯 Agent 35 and ⚡ Agent 45", "<b>Agent 35</b>: Smart Money signals from the Daily, 1H, 15m and 5m charts. Trades last hours to days. Target 1:2. You have 3 hours to act. Each signal has a score out of 10: higher is stronger.<br><b>Agent 45</b>: fast gold scalps from the 1-minute chart. Trades last minutes to an hour. Target 3R. You have 3 minutes to act.")}
{card("💰 Best settings for maximum profit", "<b>Agent 35</b>: risk 1%, reward 1:2, Pullback trades on, Smooth mode off, sessions London and New York, take every signal, leave Pair learning on.<br><b>Agent 45</b>: XAUUSD only, risk 0.5% to 1%, Smooth mode off, act within 3 minutes.<br>Keep total open risk under about 5% across both agents.")}
{card("📈 Most profitable pairs (backtests)", "<b>Agent 35</b>: XAUUSD (+27R, plus about +14R from pullbacks), SPX500 (+10R), NAS100 (+9R), EURUSD (+8R), BTCUSD (+5R), US30 (+3R). Leave off USDZAR, USDCAD, EURGBP, USDCHF, USDJPY and ETHUSD.<br><b>Agent 45</b>: XAUUSD (81 trades, +11R). Other pairs rarely signal because the spread is too large for a scalp.<br>R means one unit of risk. Backtests are not live results.")}
{card("⏰ Sessions", "<span style='background:#10b981;padding:2px 8px;border-radius:20px;font-size:10px;color:white'>Asia</span> 02:00-11:00 SAST<br><span style='background:#10b981;padding:2px 8px;border-radius:20px;font-size:10px;color:white'>London</span> 10:00-19:00 SAST<br><span style='background:#10b981;padding:2px 8px;border-radius:20px;font-size:10px;color:white'>New York</span> 15:00-00:00 SAST<br>Overlap 15:00-19:00 SAST is the most active. Forex, gold and indices are closed at the weekend. Crypto trades 24/7.")}
{card("🔘 Buttons and alerts", "<b>TOOK ENTRY</b> starts tracking your trade. <b>SKIP</b> ignores it.<br><b>I've closed this trade</b> tells the bot you closed it yourself.<br><b>I moved my stop</b> or <b>I kept my original stop</b> answers a move-to-breakeven alert (Smooth mode).<br><b>News warning</b>: about 30 minutes before high-impact news, you get a warning for each open trade. It is advisable to close in profit before the news. If you stay in, it is at your own risk.")}
{card("🛡️ Risk", "Risk 1% per trade or less. Always set the stop loss and take profit. Never move the stop further away. Press SKIP if the signal is old or price has already moved a long way. Judge results over 50 to 100 trades.")}
</div>
</div>"""
    return pro_layout(content,"Guide", is_admin=is_admin)

@app.route("/creator")
def creator_dashboard():
    email = session.get("user","")
    secret_param = request.args.get("secret","")
    is_authorized = (email=="admin@agent35.com") or (secret_param and CREATOR_SECRET and secret_param==CREATOR_SECRET)
    if not is_authorized:
        return pro_layout("<div style='max-width:600px;margin:80px auto;text-align:center'><div class='card'><h2>🔒 Access Denied</h2><p style='color:#64748b;font-size:13px'>Creator panel requires admin login.</p></div></div>","Master", is_admin=False)
    users=load_json(USERS_FILE); auth=load_json(AUTH_FILE); journal=load_json(JOURNAL_FILE, list); tracked=load_json(TRACK_FILE, dict); pending_signals=load_json(PENDING_FILE, dict); system=load_json(SYSTEM_FILE, dict); stats=calculate_pnl_stats(journal)
    pending={k:v for k,v in users.items() if v.get("status")=="pending"}
    pending_rows="".join([f"<tr><td style='font-family:monospace;font-size:10px'>{ref}</td><td>{pay.get('user','')[:24]}</td><td>{pay.get('plan','yearly')}</td><td>R{pay.get('price','')}</td><td><a href='/creator/action?act=approve_payment&ref={ref}&secret={secret_param}' style='background:#10b981;color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-weight:700;font-size:11px'>Approve</a> <a href='/creator/action?act=reject&ref={ref}&secret={secret_param}' style='background:#1e293b;border:1px solid #334155;color:#94a3b8;padding:6px 12px;border-radius:8px;text-decoration:none;font-size:11px'>Reject</a></td></tr>" for ref,pay in pending.items()]) or "<tr><td colspan=5 style='text-align:center;color:#64748b;padding:16px'>No pending payments ✅</td></tr>"
    user_rows="".join([f"<tr><td style='font-size:10px'>{e[:24]}</td><td style='font-size:10px'>{info.get('plan_status','')[:18]}</td><td style='font-size:10px'>{info.get('ref_code','')}</td><td style='font-size:10px'>{str(info.get('expires',''))[:10]}</td></tr>" for e,info in list(auth.items())[-15:]])
    # ---- every registered user and whether signals can actually reach them (the same checks the scan uses) ----
    tg_all = load_json(TG_FILE, dict); _usc = system.get("user_scan") or {}; deliv_rows = []; linked_n = 0; ok_n = 0
    for _e in sorted(auth.keys()):
        try:
            _linked = bool((tg_all.get(_e) or {}).get("chat_id")); _us = get_user_settings(_e); _bl = []
            if _linked: linked_n += 1
            else: _bl.append("Telegram NOT linked - the scan skips this user")
            if user_tracked_count(_e) >= MAX_TRACKED: _bl.append(f"at the {MAX_TRACKED}-open-trade limit")
            if get_daily_signal_count(_e) >= MAX_SIGNALS_PER_DAY: _bl.append("daily signal cap reached")
            _pz, _pw = protection_status(_e)
            if _pz: _bl.append("protection pause: " + str(_pw)[:70])
            if not user_session_open(_us): _bl.append("outside the sessions they chose (right now)")
            if not _bl: ok_n += 1
            _ls = (_usc.get(_e) or {}).get("last_signal")
            deliv_rows.append(f"<tr><td>{'🟢' if not _bl else ('🔴' if not _linked else '🟡')}</td><td style='font-size:10px'>{_e[:26]}</td><td style='font-size:10px'>{'linked' if _linked else 'NOT linked'}</td><td style='font-size:10px'>{_us.get('trading_mode')} / {len(_us.get('symbols', []))} pairs</td><td style='font-size:10px'>{str(_ls or 'never')[:16]}</td><td style='font-size:10px'>{'; '.join(_bl) or 'ready'}</td></tr>")
        except Exception as _ex:
            deliv_rows.append(f"<tr><td>⚠️</td><td style='font-size:10px'>{_e[:26]}</td><td colspan=4 style='font-size:10px'>could not check: {str(_ex)[:80]}</td></tr>")
    deliv_html = f"<div class='table-card' style='margin-top:12px;grid-column:1/-1'><h3 style='margin:0 0 6px;font-size:14px'>Signal delivery - all {len(auth)} users ({linked_n} Telegram-linked, {ok_n} ready right now)</h3><div style='font-size:11px;color:#94a3b8;margin-bottom:8px'>🟢 ready 🟡 linked but blocked right now (session, pause, limit) 🔴 Telegram not linked. \"Tracked\" at the top counts OPEN TRADES that users pressed TOOK on, not users.</div><table><tr><th></th><th>Email</th><th>Telegram</th><th>Mode</th><th>Last signal</th><th>Blockers</th></tr>{''.join(deliv_rows)}</table></div>"
    content=f"""<div style='max-width:1600px;margin:0 auto;padding:14px'>
<div style='display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px'><h1 style='font-size:20px;font-weight:900;margin:0'>👑 Creator Master Panel - V24 Unified 2 Modes</h1><div style='display:flex;gap:6px;flex-wrap:wrap'><span class='pro-badge'>Users: {len(auth)}</span><span class='pro-badge'>Pending: {len(pending)}</span><span class='pro-badge'>Trades: {len(journal)}</span><span class='pro-badge'>Telegram linked: {linked_n}/{len(auth)}</span><span class='pro-badge'>Open trades taken (all users): {len(tracked)}</span><span class='pro-badge'>Awaiting TOOK/SKIP: {len(pending_signals)}</span></div></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:14px'>
<div class='card'><div class='card-title'>Pending Payments</div><div class='card-value' style='font-size:20px;color:#f59e0b'>{len(pending)}</div></div>
<div class='card'><div class='card-title'>Total Users</div><div class='card-value' style='font-size:20px'>{len(auth)}</div></div>
<div class='card'><div class='card-title'>Total PnL</div><div class='card-value' style='font-size:18px;color:{"#10b981" if stats['total_pnl']>=0 else "#ef4444"}'>R{stats['total_pnl']:.2f}</div></div>
<div class='card'><div class='card-title'>System Scans</div><div class='card-value' style='font-size:20px'>{system.get('total_scans',0)}</div><div style='font-size:10px;color:#64748b'>Last: {str(system.get('last_scan','Never'))[:16]}</div></div>
</div>
<div class='table-card'><div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:12px'><h3 style='margin:0;font-size:14px;font-weight:800'>Pending Payments - Approve / Reject</h3><div style='display:flex;gap:6px'><a href='/backup-now' style='background:#10b981;color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-size:11px'>Force Backup</a><a href='/clear-tracked?scope=all&secret={secret_param}' style='background:#ef4444;color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-size:11px'>Clear Tracked (all users)</a><a href='/health' style='background:#1e293b;border:1px solid #334155;color:white;padding:6px 12px;border-radius:8px;text-decoration:none;font-size:11px'>Health</a></div></div><table><tr><th>Ref ID</th><th>Email</th><th>Plan</th><th>Price</th><th>Action</th></tr>{pending_rows}</table></div>
<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;margin-top:12px'>
{deliv_html}
<div class='table-card'><h3 style='margin:0 0 12px;font-size:14px'>Recent Users (15)</h3><table><tr><th>Email</th><th>Plan</th><th>Ref Code</th><th>Expires</th></tr>{user_rows}</table></div>
<div class='card'><h3 style='margin:0 0 10px;font-size:14px'>Tracked Trades, All Users ({len(tracked)})</h3><div style='font-size:11px;color:#cbd5e1;line-height:1.6;max-height:300px;overflow-y:auto'>{'<br>'.join([f"{v.get('symbol','?')} ({v.get('email','?')[:20]}): {v.get('bias')} {v.get('entry')} Score {v.get('score')}/10" for v in tracked.values()]) if tracked else "No tracked trades - clean"}</div><div style='margin-top:12px'><a href='/dashboard-scan' style='background:#10b981;color:white;padding:8px 14px;border-radius:8px;text-decoration:none;font-size:12px;font-weight:700'>View Signals</a></div></div>
</div>
</div>"""
    return pro_layout(content,"Master", is_admin=True)

@app.route("/creator/action")
def creator_action():
    secret=request.args.get("secret",""); email=session.get("user","")
    is_authorized = (email=="admin@agent35.com") or (secret and CREATOR_SECRET and secret==CREATOR_SECRET)
    if not is_authorized: return "Unauthorized"
    act=request.args.get("act",""); auth=load_json(AUTH_FILE); users=load_json(USERS_FILE)
    if act=="approve_payment":
        ref=request.args.get("ref","")
        if ref in users:
            users[ref]["status"]="active"; users[ref]["expires"]=(datetime.now()+timedelta(days=365 if users[ref].get('plan')=='yearly' else 36500)).isoformat()
            user_email=users[ref].get("user")
            if user_email in auth:
                plan = users[ref].get('plan','yearly')
                auth[user_email]["plan_status"]=f"ACTIVE {plan}"; auth[user_email]["expires"]=users[ref]["expires"]
            save_json(USERS_FILE, users); save_json(AUTH_FILE, auth)
        return redirect(f"/creator?secret={secret}")
    if act=="reject":
        ref=request.args.get("ref","")
        if ref in users: del users[ref]; save_json(USERS_FILE, users)
        return redirect(f"/creator?secret={secret}")
    return redirect(f"/creator?secret={secret}")

# ---------------------------------------------------------------------------
# MANUAL CLOSE: a trader closes a trade on their own broker before TP/SL and tells the bot (dashboard or Telegram).
# The journal then shows how the trade did from the moment they pressed TOOK to the price they closed at.
# ---------------------------------------------------------------------------
def _latest_price(sym):
    """Latest close for a symbol (one 5m candle, 1 data credit); falls back to the cached tracker candles."""
    try:
        got = eng.get_values(sym, "5min", 2)[0]
        if got: return float(got[-1]["close"])
    except Exception as e: print(f"[CLOSE] price fetch {sym}: {e}", file=sys.stderr)
    for (s_, iv), hit in list(_TRACK_CANDLES.items()):
        if s_ == sym and hit and hit[1]: return float(hit[1][-1]["close"])
    return None

def _fmt_held(opened):
    if not opened: return ""
    mins = max(0, int((datetime.now() - opened).total_seconds() // 60))
    d, rem = divmod(mins, 1440); h, m = divmod(rem, 60)
    return (f"{d}d " if d else "") + (f"{h}h " if (h or d) else "") + f"{m}m"

def close_tracked_trade(email, signal_id, close_price=None, auto=False):
    """Closes ONE open tracked trade owned by `email`. Returns (ok, message, info). Never touches another user's trade."""
    tracked = load_json(TRACK_FILE, dict)
    entry = tracked.get(signal_id)
    if not entry or entry.get("email") != email:
        return False, "That trade is no longer open (it may already have closed on its own).", None
    sym = entry.get("symbol")
    try:
        ent = float(entry.get("entry")); sl = float(entry.get("sl")); risk_amt = float(entry.get("risk_amt", 0) or 0)
    except (TypeError, ValueError):
        return False, "This trade has no valid entry/stop saved, so it can't be closed from here.", None
    is_bull = "BULLISH" in str(entry.get("bias", "")).upper()
    used_live = False
    if close_price in (None, ""):
        close_price = _latest_price(sym); used_live = True
        if close_price is None:
            return False, f"Couldn't get a live price for {sym} right now - enter the price you closed at instead.", None
    try: close_price = float(close_price)
    except (TypeError, ValueError): return False, "That price isn't a number.", None
    if close_price <= 0 or abs(close_price - ent) > 0.25 * ent:
        return False, "That price looks wrong for this pair (far from your entry). Check it and try again.", None
    risk_px = abs(ent - sl)
    if risk_px <= 0: return False, "This trade has no valid stop distance.", None
    r = ((close_price - ent) if is_bull else (ent - close_price)) / risk_px
    pnl = round(risk_amt * r, 2)
    label = "BE" if abs(r) < 0.1 else ("WIN" if r > 0 else "LOSS")
    dp = eng.price_decimals(sym); held = _fmt_held(_safe_dt(entry.get("time", "")))
    now = datetime.now()
    result = (f"{'Shift-guard' if auto else 'Manual'} {label}: closed " + ("on market-shift alert" if auto else "by trader") + f" @ {close_price:.{dp}f} ({r:+.2f}R){' after ' + held if held else ''}")
    journal = load_json(JOURNAL_FILE, list)
    journal.append({"time": now.strftime("%m-%d %H:%M"), "symbol": sym, "status": label, "result": result, "pnl": pnl,
                    "entry": entry.get("entry"), "sl": entry.get("sl"), "tp": entry.get("tp"), "close_price": close_price, "r": round(r, 2),
                    "manual_close": True, "date": now.strftime("%Y-%m-%d"), "currency": entry.get("currency", "ZAR"), "email": email,
                    **({"wave": entry.get("wave"), "wave_r": round(r, 2)} if entry.get("wave") else {})})
    save_json(JOURNAL_FILE, _trim_journal(journal))
    tracked.pop(signal_id, None); save_json(TRACK_FILE, tracked)
    curr = get_currency_symbol(entry.get("currency", "ZAR"))
    emoji = {"WIN": "✅", "BE": "🟰"}.get(label, "❌")
    msg = (f"{emoji} {sym} closed {'on the market-shift alert' if auto else 'manually'} @ {close_price:.{dp}f}{' (live price)' if used_live and not auto else ''}\n"
           f"From your entry {ent:.{dp}f}: {r:+.2f}R = {curr}{pnl:+.2f}{(' - held ' + held) if held else ''}")
    return True, msg, {"symbol": sym, "label": label, "r": r, "pnl": pnl, "price": close_price}

def gauge_html(side, entry, sl, tp, px, up="#10b981", down="#ef4444", track="#1e293b"):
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


def _open_trades_html(email, curr_sym):
    tracked = {sid: v for sid, v in load_json(TRACK_FILE, dict).items() if v.get("email") == email}
    if not tracked: return ""
    rows = ""
    for sid, v in tracked.items():
        sym = v.get("symbol"); dp = eng.price_decimals(sym); bull = "BULLISH" in str(v.get("bias", "")).upper()
        try: ent = f"{float(v.get('entry')):.{dp}f}"
        except (TypeError, ValueError): ent = str(v.get("entry"))
        held = _fmt_held(_safe_dt(v.get("time", "")))
        rows += (f"<div style='display:flex;justify-content:space-between;align-items:center;gap:8px;padding:8px 0;border-top:1px solid #1e293b'>"
                 f"<div style='font-size:12px'><b>{sym}</b> {'BUY' if bull else 'SELL'} @ {ent}<div style='color:#64748b;font-size:11px'>open {held}</div></div>"
                 f"{gauge_html('BUY' if bull else 'SELL', v.get('entry'), v.get('sl'), v.get('tp'), v.get('last_px'))}"
                 f"<a href='/close-trade?id={sid}' class='btn-secondary' style='padding:6px 10px;font-size:11px;white-space:nowrap'>🔒 I've closed it</a></div>")
    return (f"<div class='card' style='grid-column:1/-1'><div class='card-title'>Open trades</div>"
            f"<div style='font-size:11px;color:#94a3b8;margin:4px 0'>Closed a trade yourself before TP/SL? Tell the bot and your journal will record the result from when you took it to when you closed it.</div>{rows}</div>")

@app.route("/close-trade", methods=["GET", "POST"])
def close_trade_page():
    if not session.get("user"): return redirect("/login")
    email = session.get("user"); sid = request.values.get("id", "")
    tracked = load_json(TRACK_FILE, dict); e = tracked.get(sid)
    if not e or e.get("email") != email:
        return pro_layout("<div style='max-width:560px;margin:50px auto;text-align:center'><div class='card'><h3>Trade not found</h3><p style='color:#94a3b8'>It may already have closed on its own.</p><a href='/dashboard' class='btn-secondary'>Back to dashboard</a></div></div>")
    sym = e.get("symbol"); dp = eng.price_decimals(sym)
    if request.method == "POST":
        ok, msg, info = close_tracked_trade(email, sid, (request.form.get("price") or "").strip() or None)
        if ok and e.get("chat_id") and os.getenv("TELEGRAM_BOT_TOKEN"):
            try: telegram_post("sendMessage", {"chat_id": e["chat_id"], "text": msg}, timeout=5)
            except Exception: pass
        color = "#10b981" if ok else "#ef4444"
        body = "".join(f"<div>{l}</div>" for l in msg.split("\n"))
        return pro_layout(f"<div style='max-width:560px;margin:50px auto;text-align:center'><div class='card'><h3 style='color:{color}'>{'Trade closed' if ok else 'Could not close'}</h3><div style='color:#cbd5e1;margin:10px 0;line-height:1.6'>{body}</div><a href='/dashboard' class='btn-secondary'>Dashboard</a> <a href='/journal' class='btn-secondary'>Journal</a></div></div>")
    bull = "BULLISH" in str(e.get("bias", "")).upper()
    return pro_layout(f"""<div style='max-width:560px;margin:50px auto'><div class='card'><h3 style='margin:0 0 6px'>Close {sym} {'BUY' if bull else 'SELL'}</h3>
<div style='font-size:12px;color:#94a3b8;line-height:1.6'>Entry {float(e.get('entry')):.{dp}f} - Stop {float(e.get('sl')):.{dp}f} - Target {float(e.get('tp')):.{dp}f}<br>First close the trade on your own broker/platform, then enter the price you closed at. Leave it blank to use the current market price.</div>
<form method='POST' action='/close-trade' style='margin-top:12px'><input type='hidden' name='id' value='{sid}'>
<input name='price' type='number' step='any' placeholder='Closed at price (optional)' style='width:100%;padding:12px;border-radius:10px;background:#0b1220;color:white;border:1px solid #1e293b'>
<button type='submit' class='btn-primary' style='width:100%;margin-top:10px'>I've closed this trade</button></form>
<a href='/dashboard' class='btn-secondary' style='margin-top:8px;display:inline-block'>Cancel</a></div></div>""")


@app.route("/clear-tracked")
def clear_tracked():
    if not session.get("user") and not request.args.get("secret"): return redirect("/login")
    email = session.get("user","")
    secret=request.args.get("secret","")
    is_authorized_admin = (email=="admin@agent35.com") or (secret and CREATOR_SECRET and secret==CREATOR_SECRET)
    if request.args.get("scope")=="all" and is_authorized_admin:
        # Admin panel's global "Clear Tracked" button only — explicit
        # scope=all is required so a plain /clear-tracked (what a regular
        # user's own dashboard link sends) can never accidentally wipe
        # everyone's trades just because the requester happens to be admin.
        save_json(TRACK_FILE, {})
        if secret: return redirect(f"/creator?secret={secret}")
        return redirect("/creator")
    if email:
        # FIXED: used to wipe TRACK_FILE for every user on the system,
        # regardless of who clicked it. Now only removes this user's own
        # tracked entries (and their own pending, unconfirmed signals).
        tracked = load_json(TRACK_FILE, dict)
        tracked = {sid:v for sid,v in tracked.items() if v.get("email")!=email}
        save_json(TRACK_FILE, tracked)
        pending = load_json(PENDING_FILE, dict)
        pending = {sid:v for sid,v in pending.items() if v.get("email")!=email}
        save_json(PENDING_FILE, pending)
    return redirect("/dashboard")

@app.route("/send-signal")
def send_signal():
    if not session.get("user"): return redirect("/login")
    sym=request.args.get("symbol","EURUSD"); email=session.get("user"); user_set=get_user_settings(email)

    if user_tracked_count(email) >= MAX_TRACKED and not user_has_open_or_pending(email, sym):
        return pro_layout(f"<div style='max-width:600px;margin:60px auto;text-align:center'><div class='card'><h2>Your Track Limit ({MAX_TRACKED}) Reached</h2><p style='color:#94a3b8'>You have {MAX_TRACKED} trades already tracked. Clear one to open a new slot.</p><div style='display:flex;gap:8px;justify-content:center;margin-top:16px'><a href='/all-signals' style='background:#10b981;color:white;padding:10px 18px;border-radius:10px;text-decoration:none'>Back</a><a href='/clear-tracked' style='background:#ef4444;color:white;padding:10px 18px;border-radius:10px;text-decoration:none'>Clear Mine</a></div></div></div>","All Signals", is_admin=email=="admin@agent35.com")
    if get_daily_signal_count(email) >= MAX_SIGNALS_PER_DAY:
        return pro_layout(f"<div style='max-width:600px;margin:60px auto;text-align:center'><div class='card'><h2>Daily Limit Reached</h2><p style='color:#94a3b8'>You've hit your {MAX_SIGNALS_PER_DAY}-signal daily limit. Resets at midnight (or via /cron/daily-reset).</p><a href='/all-signals' style='background:#10b981;color:white;padding:10px 18px;border-radius:10px;text-decoration:none;display:inline-block;margin-top:12px'>Back</a></div></div>","All Signals", is_admin=email=="admin@agent35.com")

    try:
        r=cached_analysis(sym, user_set); entry=r.get('entry',0)
        if not entry or float(entry)==0: return pro_layout(f"<div class='card' style='max-width:600px;margin:40px auto'><h3>No entry for {sym}</h3><pre style='font-size:10px'>{r}</pre></div>","All Signals", is_admin=email=="admin@agent35.com")

        tg_users = load_json(TG_FILE, dict)
        chat_id = tg_users.get(email, {}).get("chat_id")

        if chat_id:
            # Normal path: send to Telegram with TOOK/SKIP buttons — it only
            # becomes a tracked trade once THIS user presses TOOK on it.
            ok, info = dispatch_signal_to_user(email, chat_id, sym, r, user_set)
            if ok:
                msg = f"Sent {sym} to your Telegram — press TOOK ENTRY there to start tracking it"
            else:
                msg = f"Couldn't send {sym}: {info.get('error')}"
            res = info
        else:
            # No Telegram linked: clicking Send here IS the confirmation
            # (there's no button for them to press elsewhere), so track it
            # immediately, attributed to this user.
            rr=user_set.get('rr_ratio',2.0); risk_percent=user_set.get('risk_percent',1); lot=user_set.get('lot_size',0.01); lev=user_set.get('leverage','1:500'); acc=user_set.get('account_size',142)
            mode=user_set.get("trading_mode","regular")
            sl,tp,sl_dist,tp_dist,risk_amt,lev_info=build_trade_plan(sym, r, user_set)
            rr = lev_info.get('rr', rr)
            tracked=load_json(TRACK_FILE, dict)
            signal_id = generate_signal_id()
            tracked[signal_id]={"email":email,"chat_id":None,"symbol":sym,"time":datetime.now().isoformat(),"bias":r.get('bias'),"entry":entry,"sl":sl,"tp":tp,"risk_amt":risk_amt,"rr":rr,"score":r.get('score'),"currency":user_set.get("currency","ZAR"),"mode":mode,"smooth":bool(user_set.get("smooth_mode")) and tm is not None}
            save_json(TRACK_FILE, tracked)
            increment_daily_signal_count(email)
            msg=f"Tracked {sym} directly (no Telegram linked — link one in Settings to use TOOK/SKIP confirmation)"
            res={"sl":sl,"tp":tp}
    except Exception as e: res={"error":str(e)}; msg=f"Error {sym}: {e}"
    return pro_layout(f"<div style='max-width:700px;margin:40px auto'><div class='card'><h2 style='font-size:16px'>{msg}</h2><p style='font-size:11px;background:#0b1220;padding:10px;border-radius:8px;word-break:break-all;border:1px solid #1e293b'>{str(res)[:2000]}</p><div style='display:flex;gap:8px;margin-top:12px'><a href='/all-signals' style='background:#10b981;color:white;padding:10px 16px;border-radius:10px;text-decoration:none;font-weight:700'>Back to Signals</a><a href='/dashboard' style='background:#1e293b;border:1px solid #334155;color:white;padding:10px 16px;border-radius:10px;text-decoration:none'>Dashboard</a></div></div></div>","All Signals", is_admin=email=="admin@agent35.com")



@app.route("/export-journal")
def export_journal():
    if not session.get("user"): return redirect("/login")
    journal=load_json(JOURNAL_FILE, list)
    if session.get("user")!="admin@agent35.com": journal=[j for j in journal if j.get("email")==session.get("user")]   # each user exports only their own trades
    output=io.StringIO(); writer=csv.writer(output); writer.writerow(["Time","Symbol","Status","Result","PnL","Currency","Date"])
    for j in journal: writer.writerow([j.get("time",""),j.get("symbol",""),j.get("status",""),j.get("result",""),j.get("pnl",0),j.get("currency") or "ZAR",j.get("date","")])
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition":"attachment;filename=journal.csv"})

@app.route("/test-telegram")
def test_telegram():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); user_set=get_user_settings(email)
    chat_id = get_user_chat_id(email)
    if not chat_id:
        return pro_layout("<div style='max-width:600px;margin:40px auto'><div class='card'><h2>Link Telegram first</h2><p style='color:#94a3b8'>Go to <a href='/link-telegram' style='color:#10b981'>Link Telegram</a> before testing.</p></div></div>","Dashboard", is_admin=email=="admin@agent35.com")
    # FIXED: the live analysis used to run unguarded — any data-feed hiccup
    # (rate limit, missing Twelve Data key, network) crashed this page with a
    # server error before Telegram was even tried. A TEST of the Telegram
    # path shouldn't depend on the market-data path, so on any failure it
    # falls back to a built-in sample signal.
    try:
        r=cached_analysis("GBPUSD", user_set); entry=r.get('entry',0)
    except Exception:
        r={}; entry=0
    if not entry or float(entry)==0:
        entry=1.35057; r={"score":8,"bias":"BEARISH","entry":entry,"confluence":"Test unified strategy - all 5 methods combined as ONE score 8/10 A+","rationale":"This is a test message — daily and 4H trend aligned bearish; price in premium zone; bearish order block reacted to."}
    ok, info = dispatch_signal_to_user(email, chat_id, "GBPUSD", r, user_set, is_test=True)
    if ok:
        msg = f"Test sent to your Telegram (GBPUSD @ {entry}) — check your chat. Pressing TOOK on a test signal tracks nothing."
        extra = ""
    else:
        msg = f"Test failed: {info.get('error')}"
        extra = "<div style='margin-top:14px;font-size:12px;color:#94a3b8'>Step-by-step check of the Telegram connection:</div>" + _diagnostics_html(telegram_diagnostics(chat_id))
    return pro_layout(f"<div style='max-width:700px;margin:40px auto'><div class='card'><h2 style='font-size:15px'>{msg}</h2>{extra}<a href='/dashboard' style='background:#10b981;color:white;padding:10px 16px;border-radius:10px;text-decoration:none;font-weight:700;display:inline-block;margin-top:14px'>Back to Dashboard</a></div></div>","Dashboard", is_admin=email=="admin@agent35.com")

@app.route("/telegram-status")
def telegram_status():
    """Run the full Telegram health check on demand (token, bot, webhook,
    linked chat, and a real plain-text message)."""
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); chat_id=get_user_chat_id(email)
    html = _diagnostics_html(telegram_diagnostics(chat_id))
    return pro_layout(f"<div style='max-width:700px;margin:40px auto'><div class='card'><h2 style='font-size:15px'>Telegram connection check</h2>{html}<div style='display:flex;gap:8px;margin-top:14px'><a href='/test-telegram' style='background:#10b981;color:white;padding:10px 16px;border-radius:10px;text-decoration:none;font-weight:700'>Send test signal</a><a href='/link-telegram' style='background:#1e293b;border:1px solid #334155;color:white;padding:10px 16px;border-radius:10px;text-decoration:none'>Re-link chat</a></div></div></div>","Dashboard", is_admin=email=="admin@agent35.com")

def _reopen_kept(sid, sd):
    """The tracker already closed this trade at the moved (breakeven / profit-lock) stop, but the user says they never moved it.
    Replay the trade against the ORIGINAL stop and target and fix their journal row (or put it back as open if neither level has been hit yet)."""
    try:
        ent = dict(sd["entry"]); sym = ent.get("symbol"); sl = float(ent["sl"]); tp = float(ent["tp"])
        opened = _safe_dt(ent.get("time", "")); hrs = ((datetime.now() - opened).total_seconds() / 3600) if opened else 24
        iv, n = ("1h", int(min(5000, hrs + 6))) if hrs >= 24 else ("15min", int(min(5000, max(30, hrs * 4 + 8))))
        candles = eng.get_values(sym, iv, n)[0]
        if not candles: return "I couldn't load prices right now to re-check it - tap the button again in a minute."
        outcome, px = check_trade_outcome(ent, candles, sl, tp)
        risk_amt = float(ent.get("risk_amt", 0) or 0); rr = float(ent.get("rr", 2.5) or 2.5)
        journal = load_json(JOURNAL_FILE, list); row = None
        for j in reversed(journal):
            if j.get("email") == sd.get("email") and j.get("symbol") == sym and j.get("time") == sd.get("jtime") and j.get("status") in ("BE", "WIN"): row = j; break
        if row is None: return "That result is no longer in your journal, so there is nothing to correct."
        sdone = load_json(SMOOTH_DONE_FILE, dict)
        if outcome:
            pnl = round(risk_amt * rr, 2) if outcome == "WIN" else round(-risk_amt, 2)
            row.update({"status": outcome, "pnl": pnl, "result": f"Corrected: you kept your original stop - {outcome} @ {px}"})
            save_json(JOURNAL_FILE, journal); sdone.pop(sid, None); save_json(SMOOTH_DONE_FILE, sdone)
            return f"↩️ Corrected - with your original stop this trade was a {outcome} ({pnl:+.2f}). Your journal now shows that."
        journal.remove(row); save_json(JOURNAL_FILE, journal)
        ent["kept_original"] = True; trk = load_json(TRACK_FILE, dict); trk[sid] = ent; save_json(TRACK_FILE, trk)
        sdone.pop(sid, None); save_json(SMOOTH_DONE_FILE, sdone)
        return f"↩️ Corrected - price has not hit your original stop or target yet, so {sym} is open again and tracked on the original levels."
    except Exception as e:
        print(f"[REOPEN KEPT] {e}", file=sys.stderr); return "Something went wrong re-checking that trade - nothing was changed."

def _reopen_auto(sid, chat_id, owner_email):
    """The user says an auto-detected result (SL/TP/BE) is wrong because their real trade is still open (e.g. a holiday price spike in the data feed).
    Remove that journal row, put the trade back under tracking, and ignore the candles that caused the false result. Every undo is logged."""
    try:
        ad = load_json(AUTO_DONE_FILE, dict); rec = ad.get(sid)
        if not rec: return "I can't undo that one any more - it is too old, or it was already undone."
        ent = dict(rec["entry"])
        if str(ent.get("chat_id")) != str(chat_id) or not owner_email or rec.get("email") != owner_email: return "That trade isn't yours."
        at = _safe_dt(rec.get("at", ""))
        if at and (datetime.now() - at).total_seconds() > 72 * 3600: return "That result is more than 3 days old, so it can no longer be undone from here."
        journal = load_json(JOURNAL_FILE, list); row = None
        for j in reversed(journal):
            if j.get("email") == owner_email and j.get("symbol") == rec.get("symbol") and j.get("time") == rec.get("jtime") and str(j.get("result", "")).startswith("Auto-detected"): row = j; break
        if row is None: return "That result is no longer in your journal, so there is nothing to undo."
        trk = load_json(TRACK_FILE, dict)
        if sid in trk: return "That trade is already being tracked again."
        journal.remove(row); save_json(JOURNAL_FILE, journal)
        ent["ignore_before"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S"); ent["reopened"] = int(ent.get("reopened", 0) or 0) + 1; ent.pop("half_sent", None)
        trk[sid] = ent; save_json(TRACK_FILE, trk)
        ad.pop(sid, None); save_json(AUTO_DONE_FILE, ad)
        lg = load_json(REOPEN_LOG_FILE, list); lg.append({"at": datetime.now().isoformat(), "email": owner_email, "symbol": rec.get("symbol"), "was": rec.get("outcome"), "pnl_removed": rec.get("pnl"), "row": row.get("result")}); save_json(REOPEN_LOG_FILE, lg[-500:])
        return f"↩️ Done - {rec.get('symbol')} is open again and tracked on the same stop and target. The {rec.get('outcome')} ({rec.get('pnl'):+.2f}) was removed from your journal. This undo is logged."
    except Exception as e:
        print(f"[REOPEN AUTO] {e}", file=sys.stderr); return "Something went wrong - nothing was changed."

@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    # FIXED: this endpoint had no authenticity check at all — anyone who
    # found the URL could POST a fake callback_query. The chat_id match
    # below already stops a forged TOOK/SKIP from hijacking someone ELSE's
    # signal, but Telegram supports verifying the request actually came
    # from Telegram at all: set a secret_token when you call setWebhook
    # (https://core.telegram.org/bots/api#setwebhook) and Telegram echoes
    # it back on every request as this header. Set TELEGRAM_WEBHOOK_SECRET
    # to the same value you passed to setWebhook; if it's unset, this check
    # is skipped (so existing deployments that registered the webhook
    # without a secret_token don't suddenly start rejecting real traffic) —
    # but you should set it.
    expected_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if expected_secret and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != expected_secret:
        return jsonify({"error":"unauthorized"}), 401
    data=request.get_json()
    if not data: return jsonify({"ok":True})
    bot=os.getenv("TELEGRAM_BOT_TOKEN")
    if "message" in data:
        chat_id=data["message"]["chat"]["id"]; from_user=data["message"]["from"]
        temp=load_json(TEMP_CHAT_FILE, dict)
        temp[str(chat_id)]={"first_name":from_user.get("first_name",""),"username":from_user.get("username",""),"time":datetime.now().isoformat(),"text":data["message"].get("text","")[:100]}
        save_json(TEMP_CHAT_FILE, temp)
        text_in = (data["message"].get("text") or "").strip()
        if bot and text_in.startswith("/start"):
            parts = text_in.split(maxsplit=1); payload = parts[1].strip() if len(parts) > 1 else ""
            if payload.startswith("link_"):
                # One-tap link: the website put a single-use token in the t.me link.
                # Pressing Start here proves this chat can receive messages, and the
                # chat id is captured by Telegram itself — no copy-paste to get wrong.
                linked_email = consume_link_token(payload[5:])
                clash = chat_owner_conflict(chat_id, linked_email) if linked_email else None
                if clash:
                    telegram_post("sendMessage", {"chat_id": chat_id, "text": f"This Telegram chat is already linked to {_mask_email(clash)}, so it can't also be linked to {linked_email}. Use a different Telegram account for this login, or unlink the other account first."}, timeout=5)
                elif linked_email:
                    tg_all = load_json(TG_FILE, dict)
                    tg_all[linked_email] = {"chat_id": str(chat_id), "linked_at": datetime.now().isoformat(), "manual": False,
                                            "first_name": from_user.get("first_name", ""), "username": from_user.get("username", "")}
                    save_json(TG_FILE, tg_all)
                    telegram_post("sendMessage", {"chat_id": chat_id, "text": f"✅ AGENT 35 PRO linked to {linked_email}.\n\nSignals and news alerts for your watchlist will arrive in this chat. You can send a test signal from the website: Link Telegram → Send test signal."}, timeout=5)
                else:
                    telegram_post("sendMessage", {"chat_id": chat_id, "text": f"That link expired or was already used. Open Link Telegram on the website and tap Connect again.\n\n(Manual option — your Chat ID is {chat_id})"}, timeout=5)
            else:
                telegram_post("sendMessage", {"chat_id": chat_id, "text": f"AGENT 35 PRO - Your Chat ID: {chat_id}\n\nEasiest: open Link Telegram on the website and tap 'Connect with one tap'.\nOr paste this Chat ID there manually.\n\nUnified Strategy - 2 Modes - Score {MIN_SCORE}+ sends"}, timeout=5)
        if bot and text_in.lower().startswith("/close"):
            # "/close" lists your open trades with close buttons; "/close EURUSD 1.0850" closes at the price you give.
            who = email_for_chat_id(chat_id)
            if not who:
                telegram_post("sendMessage", {"chat_id": chat_id, "text": "This chat isn't linked to an account yet."}, timeout=5)
            else:
                mine = {sid: v for sid, v in load_json(TRACK_FILE, dict).items() if v.get("email") == who}
                args = text_in.split()[1:]
                if not mine:
                    telegram_post("sendMessage", {"chat_id": chat_id, "text": "You have no open trades."}, timeout=5)
                elif args:
                    sym_in = args[0].upper().replace("/", "")
                    hits = [sid for sid, v in mine.items() if str(v.get("symbol", "")).upper().replace("/", "") == sym_in]
                    if not hits: telegram_post("sendMessage", {"chat_id": chat_id, "text": f"No open {sym_in} trade found. Send /close to see your open trades."}, timeout=5)
                    else:
                        _ok, _m, _i = close_tracked_trade(who, hits[0], args[1] if len(args) > 1 else None)
                        telegram_post("sendMessage", {"chat_id": chat_id, "text": _m}, timeout=5)
                else:
                    kb = {"inline_keyboard": [[{"text": f"🔒 Close {v.get('symbol')}", "callback_data": f"CLOSE_{sid}"}] for sid, v in mine.items()]}
                    telegram_post("sendMessage", {"chat_id": chat_id, "text": "Which trade did you close? (Tap it - or send /close SYMBOL PRICE to give your exact closing price.)", "reply_markup": kb}, timeout=5)
    if "callback_query" in data:
        # FIXED: callback_data now carries a unique signal_id (TOOK_<id> /
        # SKIP_<id>) instead of a bare symbol name, so this looks up exactly
        # ONE pending signal — the one THIS chat's press refers to — rather
        # than a shared global entry any chat's button could have affected.
        cb=data["callback_query"]; cb_data=cb.get("data",""); cb_id=cb.get("id"); chat_id=cb["message"]["chat"]["id"]; user_name=cb["from"].get("first_name","User")
        text="OK"; extra_markup=None
        owner_email = email_for_chat_id(chat_id)

        if cb_data.startswith("TOOK_") or cb_data.startswith("SKIP_"):
            signal_id = cb_data.split("_", 1)[1]
            pending = load_json(PENDING_FILE, dict)
            entry = pending.get(signal_id)

            if not entry:
                text = "This signal has expired or was already actioned."
            elif str(entry.get("chat_id")) != str(chat_id):
                # Defensive: a signal_id should only ever be actionable by
                # the chat it was sent to. This should never trigger in
                # normal use, but guards against a stray/forged callback.
                text = "This signal isn't yours to action."
            elif entry.get("test"):
                # Connection-test signal: acknowledge, track nothing, journal nothing.
                del pending[signal_id]; save_json(PENDING_FILE, pending)
                text = "Test signal received ✅ — nothing was tracked."
            elif cb_data.startswith("TOOK_") and (lambda sa: sa is None or (datetime.now() - sa).total_seconds() > TOOK_WINDOW_MINUTES * 60)(_safe_dt(entry.get("sent_at", ""))):
                # TOO LATE: more than TOOK_WINDOW_MINUTES since the signal was sent - the market has moved, so it cannot be taken any more.
                del pending[signal_id]; save_json(PENDING_FILE, pending)
                journal=load_json(JOURNAL_FILE, list)
                journal.append({"time":datetime.now().strftime("%m-%d %H:%M"),"symbol":entry["symbol"],"status":"MISS","result":f"Too late - not taken within {TOOK_WINDOW_MINUTES} min","pnl":0,"date":datetime.now().strftime("%Y-%m-%d"),"email":entry.get("email")})
                save_json(JOURNAL_FILE, _trim_journal(journal))
                text=f"⌛ Too late - this {entry['symbol']} signal is more than {TOOK_WINDOW_MINUTES} minutes old and the market has moved, so it can't be taken any more. Wait for the next signal."
            elif cb_data.startswith("TOOK_"):
                _ok_live, live = rebase_signal_to_live(entry, get_user_settings(entry["email"]))
                del pending[signal_id]; save_json(PENDING_FILE, pending)
                if not _ok_live:
                    # the live price makes the trade invalid (through the stop / target reached / move already happened) - nothing is tracked
                    journal=load_json(JOURNAL_FILE, list)
                    journal.append({"time":datetime.now().strftime("%m-%d %H:%M"),"symbol":entry["symbol"],"status":"MISS","result":f"Not taken - {live}","pnl":0,"date":datetime.now().strftime("%Y-%m-%d"),"email":entry.get("email")})
                    save_json(JOURNAL_FILE, _trim_journal(journal))
                    text=f"❌ {entry['symbol']} was NOT entered: {live}. Nothing was tracked - don't take this trade."
                else:
                    sig_px = entry["entry"]
                    tracked = load_json(TRACK_FILE, dict)
                    tracked[signal_id] = {
                        "email": entry["email"], "chat_id": entry["chat_id"], "symbol": entry["symbol"],
                        "time": datetime.now().isoformat(), "bias": entry["bias"], "entry": live["entry"],
                        "sl": entry["sl"], "tp": entry["tp"], "risk_amt": live["risk_amt"], "rr": live["rr"],
                        "score": entry["score"], "currency": entry["currency"], "mode": entry["mode"], "smooth": bool(entry.get("smooth")),
                        "signal_entry": sig_px, "wave": entry.get("wave"),
                    }
                    save_json(TRACK_FILE, tracked)
                    dp_ = eng.price_decimals(entry["symbol"]); curr_ = get_currency_symbol(entry.get("currency", "ZAR"))
                    journal=load_json(JOURNAL_FILE, list)
                    journal.append({"time":datetime.now().strftime("%m-%d %H:%M"),"symbol":entry["symbol"],"status":"TOOK","result":f"Taken by {user_name} {entry['mode']} Score {entry['score']}/10 @ live {live['entry']:.{dp_}f} (signal {float(sig_px):.{dp_}f})","pnl":0,"entry":live["entry"],"sl":entry["sl"],"tp":entry["tp"],"date":datetime.now().strftime("%Y-%m-%d"),"currency":entry.get("currency","ZAR"),"email":entry.get("email"),"wave":entry.get("wave")})
                    save_json(JOURNAL_FILE, _trim_journal(journal))
                    text=(f"✅ TOOK {entry['symbol']} at {('the LIVE price ' + format(live['entry'], '.'+str(dp_)+'f') + ' (signal said ' + format(float(sig_px), '.'+str(dp_)+'f') + ')') if live['used_live'] else ('the signal price ' + format(live['entry'], '.'+str(dp_)+'f') + ' (live price unavailable right now)')}.\n"
                          f"Stop loss {float(entry['sl']):.{dp_}f} and take profit {float(entry['tp']):.{dp_}f} are unchanged.\n"
                          f"Reward:risk is now 1:{live['rr']}" + (f" - lot size {live['lot']}" if live.get('lot') else "") + f" - risk {curr_}{float(live['risk_amt']):.2f}.\n"
                          + (f"⚠️ {live['note']}\n" if live.get("note") else "") +
                          "Now tracking - you'll get the result when it hits SL/TP. If you close it yourself first, tap the button below.")
                    extra_markup={"inline_keyboard":[[{"text":"🔒 I've closed this trade","callback_data":f"CLOSE_{signal_id}"}]]}
            else:  # SKIP
                del pending[signal_id]; save_json(PENDING_FILE, pending)
                journal=load_json(JOURNAL_FILE, list)
                journal.append({"time":datetime.now().strftime("%m-%d %H:%M"),"symbol":entry["symbol"],"status":"MISS","result":f"Skipped by {user_name}","pnl":0,"date":datetime.now().strftime("%Y-%m-%d"),"email":entry.get("email")})
                save_json(JOURNAL_FILE, _trim_journal(journal))
                text=f"SKIP {entry['symbol']}"

        elif cb_data.startswith("MOVED_") or cb_data.startswith("KEPT_"):
            sid = cb_data.split("_", 1)[1]; kept = cb_data.startswith("KEPT_")
            trk = load_json(TRACK_FILE, dict); tr = trk.get(sid)
            if tr:
                if str(tr.get("chat_id")) != str(chat_id) or not owner_email or tr.get("email") != owner_email: text = "This trade isn't yours."
                elif kept:
                    tr["kept_original"] = True; trk[sid] = tr; save_json(TRACK_FILE, trk)
                    text = f"↩️ Got it - {tr.get('symbol')} stays on your ORIGINAL stop {tr.get('sl')} and target {tr.get('tp')}. Your journal will follow that, not the breakeven stop."
                else:
                    tr["kept_original"] = False; trk[sid] = tr; save_json(TRACK_FILE, trk)
                    text = f"✅ Got it - {tr.get('symbol')} is tracked with your moved stop."
            else:
                sd = load_json(SMOOTH_DONE_FILE, dict).get(sid)
                if not sd or sd.get("email") != owner_email or str((sd.get("entry") or {}).get("chat_id")) != str(chat_id): text = "That trade is no longer open."
                elif not kept: text = "✅ Noted - the journal already shows it closed at your moved stop."
                else:
                    text = _reopen_kept(sid, sd)
        elif cb_data.startswith("A45") and a45 is not None:
            try: text, extra_markup = a45.handle_callback(_a45_ctx, cb_data, chat_id, owner_email)
            except Exception as e:
                print(f"[A45 CALLBACK] {e}", file=sys.stderr); text = "Something went wrong - please try again."
        elif cb_data.startswith("STILLOPEN_"):
            sid = cb_data.split("_", 1)[1]; text = _reopen_auto(sid, chat_id, owner_email)
        elif cb_data.startswith("HALFGO_"):
            sid = cb_data.split("_", 1)[1]; trk = load_json(TRACK_FILE, dict); tr = trk.get(sid)
            if not tr: text = "That trade is no longer open."
            elif str(tr.get("chat_id")) != str(chat_id) or not owner_email or tr.get("email") != owner_email: text = "This trade isn't yours."
            else:
                tr["half_choice"] = "continue"; trk[sid] = tr; save_json(TRACK_FILE, trk)
                text = f"▶️ Got it - {tr.get('symbol')} keeps running to the target {tr.get('tp')}. Use the Close button any time if you change your mind."
        elif cb_data.startswith("CLOSE_"):
            sid = cb_data.split("_", 1)[1]
            tr = load_json(TRACK_FILE, dict).get(sid)
            if not tr: text = "That trade is no longer open."
            elif str(tr.get("chat_id")) != str(chat_id) or not owner_email or tr.get("email") != owner_email: text = "This trade isn't yours to close."
            else:
                _ok, text, _info = close_tracked_trade(owner_email, sid, None)

        if bot:
            try:
                requests.post(f"https://api.telegram.org/bot{bot}/answerCallbackQuery", json={"callback_query_id":cb_id,"text":text}, timeout=5)
                _pl={"chat_id":chat_id,"text":text}
                if extra_markup: _pl["reply_markup"]=extra_markup
                requests.post(f"https://api.telegram.org/bot{bot}/sendMessage", json=_pl, timeout=5)
            except: pass
        return jsonify({"ok":True})
    return jsonify({"ok":True})

@app.route("/login")
def login_page():
    err = request.args.get("error","")
    body = (alert(err, "error") if err else "") + """
<form action='/login/check' method='post'>
<input name='email' type='email' placeholder='Email address' required>
<input name='password' type='password' placeholder='Password' required>
<button class='btn-primary'>Login</button>
</form>
<div class='auth-link'><a href='/forgot-password'>Forgot password?</a></div>
<div class='auth-link'><a href='/register'>Create account →</a></div>
"""
    return auth_layout("Login", body)

@app.route("/register")
def register_page():
    ref=request.args.get("ref","")
    err = request.args.get("error","")
    ref_banner = alert(f"🎁 Referred by: <b>{ref}</b>", "info") if ref else ""
    err_html = alert(err, "error") if err else ""
    body = f"""<h2 style='font-size:18px;font-weight:800;margin:0 0 4px'>Create Account</h2>
<p style='color:#64748b;font-size:12px;margin:0 0 16px;text-align:center'>Unified strategy - 2 modes - Score {MIN_SCORE}+ send</p>
{err_html}{ref_banner}
<form action='/register/create' method='post'>
<input name='email' type='email' placeholder='Email' required>
<input name='name' placeholder='Full Name' required>
<input name='password' type='password' placeholder='Password' required>
<input name='ref' value='{ref}' placeholder='Referral Code (optional)'>
<button class='btn-primary'>Create Account</button>
</form>
<div class='auth-link'><a href='/login'>Already have account? Login</a></div>"""
    return auth_layout("Register", body)

@app.route("/register/create", methods=["POST"])
def register_create():
    email=request.form.get("email","").lower().strip(); auth=load_json(AUTH_FILE)
    if email in auth:
        return redirect(f"/register?error={quote('An account with that email already exists.')}&ref={request.form.get('ref','')}")
    ref_code=request.form.get("ref","").upper().strip(); my_code=generate_ref_code(email)
    auth[email]={"email":email,"name":request.form.get("name"),"password":hash_pwd(request.form.get("password","")),"account_size":142.0,"total_profit":-1.42,"plan_status":"No Plan","referred_by":ref_code,"created":datetime.now().isoformat(),"reset_token":None,"reset_token_expires":None,"ref_code":my_code}
    save_json(AUTH_FILE, auth); session["user"]=email; return redirect("/dashboard")

@app.route("/login/check", methods=["POST"])
def login_check():
    email=request.form.get("email","").lower().strip(); pwd=request.form.get("password",""); auth=load_json(AUTH_FILE)
    if email in auth and verify_and_maybe_upgrade_password(auth, email, pwd):
        session["user"]=email; return redirect("/dashboard")
    return redirect(f"/login?error={quote('Incorrect email or password.')}")

@app.route("/logout")
def logout(): session.pop("user",None); return redirect("/login")

@app.route("/forgot-password", methods=["GET","POST"])
def forgot_password():
    if request.method=="POST":
        email = request.form.get("email","").lower().strip()
        auth = load_json(AUTH_FILE)
        fallback_link = None
        if email in auth:
            token = secrets.token_urlsafe(32)
            auth[email]["reset_token"] = token
            auth[email]["reset_token_expires"] = (datetime.now()+timedelta(hours=1)).isoformat()
            save_json(AUTH_FILE, auth)
            base_url = os.getenv("APP_BASE_URL", request.host_url.rstrip("/"))
            reset_link = f"{base_url}/reset-password?token={token}&email={quote(email)}"
            sent, _ = send_reset_email(email, reset_link)
            if not sent:
                fallback_link = reset_link
        # Same message regardless of whether the email exists, so this
        # endpoint can't be used to discover which emails are registered.
        body = alert("If that email exists in our system, a password reset link has been sent.", "success")
        if fallback_link:
            body += alert(f"Email isn't configured yet — here's your reset link:<br><a href='{fallback_link}' style='color:#93c5fd;word-break:break-all'>{fallback_link}</a>", "info")
        body += "<div class='auth-link'><a href='/login'>Back to login</a></div>"
        return auth_layout("Check Your Email", body)
    body = """<h2 style='font-size:18px;font-weight:800;margin:0 0 4px'>Forgot Password</h2>
<p style='color:#64748b;font-size:12px;margin:0 0 16px;text-align:center'>Enter your email and we'll send you a reset link.</p>
<form method='post'>
<input name='email' type='email' placeholder='Email address' required>
<button class='btn-primary'>Send Reset Link</button>
</form>
<div class='auth-link'><a href='/login'>Back to login</a></div>"""
    return auth_layout("Forgot Password", body)

@app.route("/reset-password", methods=["GET","POST"])
def reset_password():
    token = request.args.get("token","") or request.form.get("token","")
    email = request.args.get("email","") or request.form.get("email","")
    auth = load_json(AUTH_FILE)
    user = auth.get(email)

    def token_valid(u):
        if not u or not token: return False
        if u.get("reset_token") != token: return False
        expires = u.get("reset_token_expires")
        if not expires: return False
        try: return datetime.fromisoformat(expires) > datetime.now()
        except: return False

    invalid_body = alert("This reset link is invalid or has expired. Please request a new one.", "error") + "<div class='auth-link'><a href='/forgot-password'>Request New Link</a></div>"

    if request.method=="POST":
        if not token_valid(user):
            return auth_layout("Reset Password", invalid_body)
        new_pwd = request.form.get("password","")
        if len(new_pwd) < 6:
            body = alert("Password must be at least 6 characters.", "error") + f"""
<form method='post'>
<input type='hidden' name='token' value='{token}'><input type='hidden' name='email' value='{email}'>
<input name='password' type='password' placeholder='New password' required minlength='6'>
<button class='btn-primary'>Reset Password</button>
</form>"""
            return auth_layout("Reset Password", body)
        auth[email]["password"] = hash_pwd(new_pwd)
        auth[email]["reset_token"] = None
        auth[email]["reset_token_expires"] = None
        save_json(AUTH_FILE, auth)
        body = alert("Your password has been reset. You can log in now.", "success") + "<div class='auth-link'><a href='/login'>Go to Login</a></div>"
        return auth_layout("Password Reset", body)

    if not token_valid(user):
        return auth_layout("Reset Password", invalid_body)
    body = f"""<h2 style='font-size:18px;font-weight:800;margin:0 0 4px'>Reset Password</h2>
<form method='post'>
<input type='hidden' name='token' value='{token}'><input type='hidden' name='email' value='{email}'>
<input name='password' type='password' placeholder='New password' required minlength='6'>
<button class='btn-primary'>Reset Password</button>
</form>"""
    return auth_layout("Reset Password", body)

@app.route("/link-telegram", methods=["GET","POST"])
def link_telegram():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"; tg_users=load_json(TG_FILE, dict)
    if request.method=="POST":
        # Manual path. Used to save WHATEVER was typed ("@name", "Chat ID: 123", a typo...)
        # and say nothing — the account then looked linked but never received a message.
        # Now: must contain a numeric Chat ID, and Telegram must actually deliver a
        # confirmation message to it BEFORE the link is saved.
        raw=request.form.get("chat_id","").strip()
        m=re.search(r"-?\d{5,15}", raw)
        if not m:
            return redirect("/link-telegram?err="+quote("That doesn't look like a Chat ID. It's a number like 1234567890 — open the bot in Telegram, send /start, and copy the number from its reply. (Or use the one-tap button above.)"))
        chat_id=m.group(0)
        clash = chat_owner_conflict(chat_id, email)
        if clash:
            return redirect("/link-telegram?err="+quote(f"That Telegram chat is already linked to {_mask_email(clash)}. Each login needs its own Telegram account/chat — otherwise signals and TOOK buttons get mixed up."))
        res=telegram_post("sendMessage", {"chat_id":chat_id,"text":f"✅ AGENT 35 PRO linked to {email}.\n\nSignals and news alerts for your watchlist will arrive in this chat."})
        if not res.get("ok"):
            return redirect("/link-telegram?err="+quote(f"Couldn't link: {res.get('error')}"))
        tg_users[email]={"chat_id":chat_id,"linked_at":datetime.now().isoformat(),"manual":True}
        save_json(TG_FILE, tg_users)
        return redirect("/link-telegram?ok="+quote("Linked ✅ — a confirmation message was just sent to your Telegram."))
    banner = ""
    if request.args.get("err"): banner = alert(_html.escape(request.args.get("err")), "error")
    elif request.args.get("ok"): banner = alert(_html.escape(request.args.get("ok")), "success")
    linked=tg_users.get(email,{}).get("chat_id")
    current=_html.escape(str(linked)) if linked else "Not linked yet"
    bot_user=get_bot_username()
    if bot_user:
        tok=make_link_token(email)
        one_tap=f"<a href='https://t.me/{bot_user}?start=link_{tok}' target='_blank' style='display:block;text-align:center;background:#10b981;color:white;padding:14px;border-radius:10px;text-decoration:none;font-weight:800;font-size:14px'>📲 Connect with one tap</a><div style='font-size:11px;color:#64748b;margin-top:8px;line-height:1.5'>Opens Telegram → press <b>Start</b>. That's it — your chat is linked automatically and you'll get a confirmation message. The button works for 30 minutes.</div>"
    else:
        one_tap="<div style='font-size:12px;color:#fca5a5'>One-tap link unavailable right now (couldn't reach the bot). Use the manual option below.</div>"
    content=f"""<div style='max-width:600px;margin:0 auto;padding:14px'>
<div class='card'><h2 style='font-size:16px;margin:0 0 6px'>Link Telegram</h2><p style='color:#64748b;font-size:12px;margin:0 0 14px'>Get signals and news alerts directly in Telegram.</p>
{banner}
<div style='background:#0b1220;border:1px solid #1e293b;padding:12px;border-radius:10px;font-size:11px;margin-bottom:14px'><div style='color:#64748b;font-size:9px'>CURRENT CHAT ID</div><div style='font-weight:700;margin-top:4px'>{current}</div>
<div style='margin-top:8px;display:flex;gap:8px;flex-wrap:wrap'><a href='/test-telegram' style='color:#10b981;font-size:11px'>Send test signal</a> · <a href='/telegram-status' style='color:#10b981;font-size:11px'>Check connection</a></div></div>
<div style='background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:14px;margin-bottom:14px'>
<h4 style='margin:0 0 10px;font-size:13px'>Recommended: one tap</h4>
{one_tap}
</div>
<div style='background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:14px'>
<h4 style='margin:0 0 10px;font-size:13px'>Or manually: paste your Chat ID</h4>
<div style='font-size:12px;color:#94a3b8;line-height:1.6;margin-bottom:10px'>1. Open your bot in Telegram and send /start<br>2. Copy the Chat ID number from its reply<br>3. Paste it here — we send a confirmation message to check it works before saving</div>
<form method='post'><input name='chat_id' placeholder='Paste Chat ID (e.g. 1234567890)' style='width:100%;padding:12px;border-radius:10px;border:1px solid #1e293b;background:#0b1220;color:white' required><button type='submit' style='background:#1e293b;border:1px solid #334155;color:white;padding:12px;width:100%;border-radius:10px;font-weight:800;margin-top:10px;cursor:pointer'>Connect Telegram</button></form>
</div>
</div>
</div>"""
    return pro_layout(content,"Settings", is_admin=is_admin)

@app.route("/pay")
def pay_page():
    plan=request.args.get("plan","yearly"); is_admin=session.get("user")=="admin@agent35.com"; email=session.get("user","")
    curr_sym=get_currency_symbol(get_user_settings(email or "admin@agent35.com").get("currency","ZAR"))
    price = "500" if plan=="yearly" else "5000"
    content=f"""<div style='max-width:600px;margin:0 auto;padding:14px'>
<div class='card'><h2 style='font-size:18px;margin:0'>Pay for {plan.title()} - R{price}</h2>
<div style='background:#0b1220;padding:14px;border-radius:12px;margin:14px 0;border:1px solid #1e293b'>
<div style='display:grid;gap:10px;font-size:13px'>
<div><span style='color:#64748b;font-size:10px'>BANK</span><div style='font-weight:700'>Capitec Business</div></div>
<div><span style='color:#64748b;font-size:10px'>ACCOUNT</span><div style='font-weight:700;font-family:monospace;font-size:14px'>2586572676</div></div>
<div><span style='color:#64748b;font-size:10px'>REFERENCE</span><div style='font-weight:700'>A35-{email[:4].upper() if email else 'XXXX'}</div></div>
<div><span style='color:#64748b;font-size:10px'>AMOUNT</span><div style='font-weight:800;color:#10b981;font-size:16px'>R{price}</div></div>
</div>
</div>
<form action='/pay/submit' method='post' style='margin-top:14px'><input type='hidden' name='plan' value='{plan}'><input type='hidden' name='price' value='{price}'><input name='ref' placeholder='Payment Reference (e.g. A35-JOHN)' required style='width:100%;padding:12px;border-radius:10px;border:1px solid #1e293b;background:#0b1220;color:white;margin-bottom:8px'><button type='submit' style='background:#10b981;color:white;padding:12px;width:100%;border:none;border-radius:10px;font-weight:800'>I Have Paid - Submit Proof</button></form>
</div>
</div>"""
    return pro_layout(content,"Plans", is_admin=is_admin)

@app.route("/pay/submit", methods=["POST"])
def pay_submit():
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); users=load_json(USERS_FILE, dict)
    ref_id = ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))
    users[ref_id]={"user":email,"plan":request.form.get("plan","yearly"),"price":request.form.get("price","500"),"ref":request.form.get("ref",""),"status":"pending","created":datetime.now().isoformat()}
    save_json(USERS_FILE, users)
    return pro_layout(f"<div style='max-width:600px;margin:60px auto;text-align:center'><div class='card'><h2 style='color:#10b981'>Payment Submitted ✅</h2><p style='color:#94a3b8;font-size:13px'>Ref: {ref_id}<br>Admin will approve within 1 hour.</p><a href='/dashboard' style='background:#10b981;color:white;padding:10px 18px;border-radius:10px;text-decoration:none;font-weight:700;display:inline-block;margin-top:12px'>Back to Dashboard</a></div></div>","Plans", is_admin=email=="admin@agent35.com")

def open_trade_news_text(sym, side, mins, cur, label, event_time, lean_dir, in_profit):
    """Pre-news warning for ONE open trade. side is 'BUY'/'SELL'; lean_dir is our news lean for this pair ('BUY'/'SELL'/None)."""
    when = (event_time + timedelta(hours=2)).strftime("%H:%M")
    lines = [f"⚠️ NEWS IN {int(mins)} MIN - your {sym} {side} is still open", f"{cur} {label} at {when} SAST."]
    if lean_dir and lean_dir != side:
        lines += ["", f"Our news lean points {lean_dir} on {sym}, against your trade, so it may reverse."]
    lines += ["", "Prices can spike and spreads widen when the news hits. It is advisable to close the trade " + ("now, while it is in profit." if in_profit else "before the news, ideally while it is not in loss."),
              "If you stay in, you do so at your own risk."]
    return "\n".join(lines)

def send_open_trade_news_warnings(clusters_in_window, warned):
    """Once per open trade per release: warn users who hold an open trade (Agent 35 tracked, or an Agent 45 scalp) on a pair this news touches."""
    sent = []
    bot = os.getenv("TELEGRAM_BOT_TOKEN")
    if not bot: return sent
    tracked = load_json(TRACK_FILE, dict)
    a45_open = []
    try:
        if a45 is not None: a45_open = a45.open_trades(_a45_ctx)
    except Exception as e: print(f"[NEWS OPEN WARN] a45: {e}", file=sys.stderr)
    for cl, mins in clusters_in_window:
        cur = cl["currency"]; cid = f"{cur}_{cl['time'].strftime('%Y%m%d%H%M')}"
        correlated = {x for x in ALL_SYMBOLS if cur in nc.currencies_for_symbol(x)}
        lean = None
        try: lean = nc.compute_cluster_lean(cl)
        except Exception: pass
        lean_syms = (lean or {}).get("symbols") or {}
        names = [e["name"] for e in cl["events"]]; label = names[0] + (f" (+{len(names)-1} more)" if len(names) > 1 else "")
        items = []
        for sid, v in tracked.items():
            if v.get("symbol") in correlated and v.get("chat_id"):
                side = "BUY" if "BULLISH" in str(v.get("bias", "")).upper() else "SELL"
                try: lp = float(v.get("last_px")); en = float(v.get("entry")); prof = (lp > en) if side == "BUY" else (lp < en)
                except (TypeError, ValueError): prof = False
                items.append((f"openwarn|{cid}|{sid}", v["chat_id"], v["symbol"], side, prof))
        for o in a45_open:
            if o["symbol"] in correlated:
                side = "BUY" if o["side"] == 1 else "SELL"
                try: prof = (float(o["px"]) > float(o["fill"])) if side == "BUY" else (float(o["px"]) < float(o["fill"]))
                except (TypeError, ValueError): prof = False
                items.append((f"openwarn|{cid}|a45|{o['sid']}|{o['email']}", o["chat_id"], o["symbol"], side, prof))
        for key, chat_id, sym, side, prof in items:
            if key in warned: continue
            warned[key] = datetime.now().isoformat()
            res = telegram_post("sendMessage", {"chat_id": chat_id, "text": open_trade_news_text(sym, side, mins, cur, label, cl["time"], lean_syms.get(sym), prof)})
            if res.get("ok"): sent.append(key)
    return sent

@app.route("/cron/news-check")
def cron_news_check():
    """Call this on a schedule (every 5-10 min) from an external cron — same as
    /cron/scan. Each run:
      1. ~30 min before any High-impact release: Telegram heads-up to users whose
         OWN watchlist overlaps it (events released at the same moment are ONE
         alert), with the news lean + its track record when the numbers allow one;
         and auto-flag the OWNER's tracked trades if THAT user has Avoid News on.
      2. Morning (07:00 SAST) digest of today's High-impact releases and an
         evening (18:00 SAST) digest of tomorrow's — so nothing arrives as a surprise.
      3. Scores earlier leans against what price actually did.
    """
    if request.args.get("secret")!=os.getenv("CRON_SECRET"): return jsonify({"error":"bad secret"})

    alerted = load_json(NEWS_ALERTED_FILE, dict)
    cutoff = datetime.now() - timedelta(days=3)
    alerted = {k:v for k,v in alerted.items() if _safe_dt(v) and _safe_dt(v) > cutoff}

    tg_users = load_json(TG_FILE, dict)
    calls = load_json(NEWS_CALLS_FILE, dict); calls_before = json.dumps(calls, sort_keys=True, default=str)
    agg = nc.aggregate(calls)
    bot = os.getenv("TELEGRAM_BOT_TOKEN")

    ALERT_WINDOW_MIN = 30
    events = nc.upcoming_high_impact(hours_ahead=2)
    newly_alerted = []; flagged_total = []; leans_logged = []

    for cluster in nc.cluster_events(events):
        mins = (cluster["time"] - datetime.utcnow()).total_seconds() / 60.0
        if not (0 <= mins <= ALERT_WINDOW_MIN) or all(e["id"] in alerted for e in cluster["events"]):
            continue
        cur = cluster["currency"]
        correlated = sorted([s for s in ALL_SYMBOLS if cur in nc.currencies_for_symbol(s)])
        lines = [f"⚠️ HIGH-IMPACT NEWS in {int(mins)}min — {cur}", ""]
        for e in cluster["events"]:
            lines.append(f"• {e['name']} — Forecast: {e.get('forecast') or '—'} | Previous: {e.get('previous') or '—'}")
        base_text = "\n".join(lines) + f"\n\nCorrelated: {', '.join(correlated[:10])}{'…' if len(correlated)>10 else ''}\n\nExpect volatility and spread widening."

        lean = nc.compute_cluster_lean(cluster)
        if lean and nc.record_lean_call(calls, lean, datetime.utcnow()):
            leans_logged.append(lean["cluster_id"])

        # Alert only users whose OWN watchlist overlaps this release's correlated symbols.
        for user_email, tg_info in tg_users.items():
            chat_id = tg_info.get("chat_id")
            if not chat_id: continue
            user_watchlist = set(get_user_settings(user_email).get("symbols", []))  # defaults for users who never saved Settings
            if not user_watchlist & set(correlated):
                continue
            text = base_text
            if lean and lean.get("mixed"):
                text += "\n\n📊 News lean: mixed — these releases point in opposite directions, so no lean."
            elif lean:
                lean_txt = nc.lean_message(lean, agg, user_watchlist)
                if lean_txt: text += "\n\n" + lean_txt
            if bot:
                res = telegram_post("sendMessage", {"chat_id":chat_id,"text":text})
                if not res.get("ok"): print(f"[NEWS ALERT] send to {user_email} failed: {res.get('error')}", file=sys.stderr)

        names = [e["name"] for e in cluster["events"]]
        label = names[0] + (f" (+{len(names)-1} more)" if len(names) > 1 else "")
        for e in cluster["events"]:
            alerted[e["id"]] = datetime.now().isoformat()
        newly_alerted.extend(names)

        # Auto-flag/close: only a user's OWN tracked trades, only if THAT user's own trade_news setting is off.
        tracked = load_json(TRACK_FILE, dict)
        closed_this_event = []
        for signal_id in list(tracked.keys()):
            entry = tracked[signal_id]
            sym = entry.get("symbol")
            owner_email = entry.get("email")
            if sym not in correlated or not owner_email:
                continue
            if get_user_settings(owner_email).get("trade_news", True):
                continue  # this trade's owner is fine trading through news
            journal = load_json(JOURNAL_FILE, list)
            journal.append({
                "time": datetime.now().strftime("%m-%d %H:%M"),
                "symbol": sym, "status": "NEWS CLOSE",
                "result": f"Auto-flagged ahead of {cur} {label}",
                "pnl": 0, "entry": entry.get("entry"),
                "date": datetime.now().strftime("%Y-%m-%d"), "email": owner_email,
            })
            save_json(JOURNAL_FILE, _trim_journal(journal))
            owner_chat = entry.get("chat_id")
            del tracked[signal_id]
            closed_this_event.append(sym)
            flagged_total.append(sym)
            if owner_chat and bot:
                telegram_post("sendMessage", {"chat_id":owner_chat,"text":(
                    f"🚨 Avoid-News is on: flagged and removed from your tracking ahead of "
                    f"{cur} {label}: {sym}\n\n"
                    f"⚠️ This bot doesn't hold live broker positions — if you're actually "
                    f"in this trade on your platform, close or hedge it yourself before the news."
                )})
        if closed_this_event:
            save_json(TRACK_FILE, tracked)

    # ---- open-trade warning: ~30 min before news, tell users who still hold a trade on an affected pair (runs every call, so trades opened inside the window are covered too) ----
    open_warned = []
    try:
        win = [(c, (c["time"] - datetime.utcnow()).total_seconds() / 60.0) for c in nc.cluster_events(events)]
        win = [(c, m) for c, m in win if 0 <= m <= ALERT_WINDOW_MIN]
        if win: open_warned = send_open_trade_news_warnings(win, alerted)
    except Exception as e: print(f"[NEWS OPEN WARN] {e}", file=sys.stderr)

    # ---- morning / evening digests ----
    digests = []
    sast_now = datetime.utcnow() + timedelta(hours=2)
    slots = []
    if sast_now.hour >= 7: slots.append(("am", sast_now.date(), "today"))
    if sast_now.hour >= 18: slots.append(("pm", (sast_now + timedelta(days=1)).date(), "tomorrow"))
    for slot, day, label in slots:
        key = f"digest_{slot}_{day.isoformat()}"
        if key in alerted: continue
        nc.fetch_calendar()
        if not nc.STATUS["event_count"]: continue   # calendar unavailable: retry next run instead of burning today's digest
        alerted[key] = datetime.now().isoformat()
        evs = nc.events_on_sast_day(day, "High", not_before=datetime.utcnow() if label == "today" else None)
        if not evs: continue
        digests.append({"slot": f"{slot}:{day.isoformat()}", "events": len(evs), "users_messaged": send_news_digest(evs, label, day, tg_users, agg)})

    # ---- score earlier leans against real price moves ----
    scored = run_news_scoring(calls)
    # AFTER-ACTION: tell each user whose watchlist touches a release how the lean actually did (once per release; only for releases scored in the last 3 hours, so old history is never re-sent)
    aa_sent = []
    try:
        agg = nc.aggregate(calls)
        for cid_, call_ in calls.items():
            if call_.get("status") != "scored" or call_.get("after_action_sent"): continue
            sa = _safe_dt(call_.get("scored_at", ""))
            call_["after_action_sent"] = True                     # mark first: a half-failed send must never repeat for everyone next run
            if not sa or (datetime.utcnow() - sa).total_seconds() > 3 * 3600: continue
            n_ = 0
            for user_email, tg_info in tg_users.items():
                chat_id = tg_info.get("chat_id")
                if not chat_id or not bot: continue
                wl = set(get_user_settings(user_email).get("symbols", []))
                if not wl & set(call_.get("symbols", {})): continue
                txt = nc.after_action_text(call_, agg, wl)
                if txt and telegram_post("sendMessage", {"chat_id": chat_id, "text": txt}).get("ok"): n_ += 1
            aa_sent.append({"release": f"{call_['currency']} {call_.get('group')}", "users": n_})
    except Exception as e:
        print(f"[NEWS AFTER-ACTION] {e}", file=sys.stderr)
    if json.dumps(calls, sort_keys=True, default=str) != calls_before:
        save_json(NEWS_CALLS_FILE, calls)

    save_json(NEWS_ALERTED_FILE, alerted)
    return jsonify({"checked": len(events), "newly_alerted": newly_alerted, "auto_flagged": flagged_total,
                    "leans_logged": leans_logged, "digests": digests, "scored": scored, "after_action": aa_sent, "open_trade_warnings": len(open_warned), "calendar": nc.status_summary()})

_HIT_TIME = {}   # id(entry) -> start time of the candle that touched SL/TP (so the journal can show when it really happened)
_TRACK_CANDLES = {}   # symbol -> (fetched_at, candles, outputsize)

try: import market_holidays as _mh
except Exception: _mh = None

def check_trade_outcome(entry, candles, sl, tp):
    """Scan EVERY 5m candle since the trade was taken and use each candle's HIGH/LOW (wicks count) - the old check
    only looked at the latest close, so a spike through TP that pulled back before the cron ran was missed.
    If one candle touches both levels we can't know the order, so it counts as a LOSS (worst case)."""
    is_bull = "BULLISH" in str(entry.get("bias", "")).upper()
    opened = _safe_dt(entry.get("time", ""))
    for k in candles:
        kt = _safe_dt(str(k.get("time", "")).replace(" ", "T"))
        if opened and kt and kt < opened:      # candles that opened before the trade was taken
            continue
        _ib = _safe_dt(entry.get("ignore_before", "")) if entry.get("ignore_before") else None
        if _ib and kt and kt < _ib:            # user said the trade was still open: ignore the candles that caused the false result
            continue
        hi, lo = k["high"], k["low"]
        if kt and _mh is not None and _mh.blocked(entry.get("symbol", ""), kt)[0]:
            hi = lo = k["close"]           # bank holiday: spreads blow up and feeds spike, so a wick alone does not count as a stop/target hit - the candle must CLOSE beyond the level
        hit_tp = hi >= tp if is_bull else lo <= tp
        hit_sl = lo <= sl if is_bull else hi >= sl
        if hit_sl: _HIT_TIME[id(entry)] = k.get("time"); return "LOSS", sl
        if hit_tp: _HIT_TIME[id(entry)] = k.get("time"); return "WIN", tp
    return None, None

@app.route("/cron/track-check")
def cron_track_check():
    """Checks each user's tracked (TOOK'd) signal against the latest price
    to see if it's hit its SL or TP yet, logs the outcome to the journal,
    and notifies ONLY that trade's owner — not a broadcast. Call every
    5-15 min from an external cron.

    LIMITATION: this uses the latest 5-minute candle's CLOSE as a stand-in
    for live price, checked periodically — not tick-level/live bid-ask. If
    price gapped past BOTH the SL and TP between two checks, there's no way
    to know which was actually hit first from candle closes alone; this
    picks whichever condition is met at the time it checks, which could
    occasionally misjudge a trade that touched the other level first
    intra-candle. Good enough for journaling/stats, not a substitute for
    checking your actual broker fill.
    """
    if request.args.get("secret")!=os.getenv("CRON_SECRET"): return jsonify({"error":"bad secret"})
    tracked = load_json(TRACK_FILE, dict)
    now = datetime.now()
    resolved = []; dirty = False
    system = load_json(SYSTEM_FILE, dict); system["last_track_check"] = now.isoformat(); save_json(SYSTEM_FILE, system)   # proves the cron is firing

    # one candle fetch per symbol per run, deep enough to cover the oldest open trade on that symbol
    need = {}
    for e in tracked.values():
        opened = _safe_dt(e.get("time", ""))
        hrs = ((now - opened).total_seconds() / 3600) if opened else 24
        need[e.get("symbol")] = max(need.get(e.get("symbol"), 0), hrs)
    young = {}
    for e in tracked.values():
        opened = _safe_dt(e.get("time", "")); hrs = ((now - opened).total_seconds() / 3600) if opened else 24
        young[e.get("symbol")] = min(young.get(e.get("symbol"), 1e9), hrs)
    def candles_for(sym):
        """Wicks are caught on 15m candles for trades under a day old, and on 1H candles for older ones (a 1H feed costs
        24 credits/day per pair instead of 96, so several open week-long trades can't starve the scanner). Each set is
        fetched at most once per bar."""
        if young.get(sym, 0) >= 24: iv, n = "1h", int(min(5000, need.get(sym, 24) + 6))
        else:                        iv, n = "15min", int(min(5000, max(130, need.get(sym, 24) * 4 + 8)))     # at least 130: the wave test needs the history
        hit = _TRACK_CANDLES.get((sym, iv)); now_ts = time.time()
        if hit and hit[2] >= n and td_cache_fresh(iv, hit[0], now_ts): return hit[1]
        got = eng.get_values(sym, iv, n)[0]
        if got:
            _TRACK_CANDLES[(sym, iv)] = (now_ts, got, n); return got
        return hit[1] if hit else []

    for signal_id in list(tracked.keys()):
        entry = tracked[signal_id]
        sym = entry.get("symbol")
        try:
            sl = float(entry.get("sl")); tp = float(entry.get("tp"))
            bias = entry.get("bias",""); risk_amt = float(entry.get("risk_amt",0) or 0); rr = float(entry.get("rr",2.5) or 2.5)
        except (TypeError, ValueError):
            continue
        candles = candles_for(sym)
        if not candles:
            continue
        try:                                                  # latest price, shown on the dashboard progress gauge
            lp = float(candles[-1]["close"])
            if entry.get("last_px") != lp: entry["last_px"] = lp; entry["last_px_at"] = datetime.utcnow().isoformat(); dirty = True
        except Exception: pass
        mres = None
        if entry.get("smooth") and tm is not None and not entry.get("kept_original"):
            # SMOOTH MODE (unless the user tapped "I kept my original stop" - then their real trade runs to the ORIGINAL stop/target): replay the candles with the stop-tightening stages (breakeven at +1R, profit lock near the target)
            is_bull_t = "BULLISH" in str(bias).upper()
            mres = tm.manage(entry.get("entry"), sl, tp, is_bull_t, candles, _safe_dt(entry.get("time", "")),
                             lambda k: _safe_dt(str(k.get("time", "")).replace(" ", "T")), smooth=True)
            outcome, current = mres["outcome"], mres["price"]
            if not outcome and mres["stage"] > int(entry.get("stage", 0) or 0):
                try:
                    trig, lock = mres["rules"][mres["stage"] - 1]; d_ = 1.0 if is_bull_t else -1.0
                    rsk = abs(float(entry.get("entry")) - sl); new_sl = float(entry.get("entry")) + d_ * lock * rsk
                    entry["stage"] = mres["stage"]; entry["sl_live"] = new_sl; dirty = True
                    if entry.get("chat_id") and os.getenv("TELEGRAM_BOT_TOKEN"):
                        telegram_post("sendMessage", {"chat_id": entry["chat_id"], "text": tm.stage_message(sym, is_bull_t, float(entry.get("entry")), new_sl, trig, lock, tp, eng.price_decimals(sym)) + "\n\nTell me what you did, so your journal matches your real trade:",
                            "reply_markup": {"inline_keyboard": [[{"text": "✅ I moved my stop", "callback_data": f"MOVED_{signal_id}"}, {"text": "↩️ I kept my original stop", "callback_data": f"KEPT_{signal_id}"}]]}})
                except Exception as e: print(f"[SMOOTH ALERT] {sym}: {e}", file=sys.stderr)
        else:
            outcome, current = check_trade_outcome(entry, candles, sl, tp)

        if not outcome and tm is not None and (not entry.get("smooth") or entry.get("kept_original")):
            # PROFIT-LOCK TIP (advice only): the stop is still the original one, so suggest a safer stop once the profit is big enough for this market type
            try:
                if get_user_settings(entry.get("email", "")).get("profit_lock_tips", True):
                    _bull = "BULLISH" in str(bias).upper()
                    tip = tm.smart_lock_tip(sym, entry.get("entry"), sl, _bull, candles, _safe_dt(entry.get("time", "")),
                                            lambda k: _safe_dt(str(k.get("time", "")).replace(" ", "T")), entry.get("lock_tip_r", 0.0))
                    if tip:
                        entry["lock_tip_r"] = tip["lock_r"]; dirty = True
                        if entry.get("chat_id") and os.getenv("TELEGRAM_BOT_TOKEN"):
                            telegram_post("sendMessage", {"chat_id": entry["chat_id"], "text": tm.lock_tip_message(sym, _bull, tip, eng.price_decimals(sym))})
            except Exception as e: print(f"[LOCK TIP] {sym}: {e}", file=sys.stderr)

        if not outcome and not entry.get("half_sent"):
            # HALFWAY CHECK-IN: once price has travelled 50% of the way from entry to target, offer "close now" or "keep going" (one message per trade)
            try:
                if get_user_settings(entry.get("email", "")).get("halfway_prompt", True) and entry.get("chat_id") and os.getenv("TELEGRAM_BOT_TOKEN"):
                    _e0 = float(entry.get("entry")); _bull = "BULLISH" in str(bias).upper(); _d = 1.0 if _bull else -1.0; _opened = _safe_dt(entry.get("time", ""))
                    _after = [k for k in candles if _opened and _safe_dt(str(k.get("time", "")).replace(" ", "T")) and _safe_dt(str(k.get("time", "")).replace(" ", "T")) >= _opened]
                    _peak = (max(float(k["high"]) for k in _after) if _bull else min(float(k["low"]) for k in _after)) if _after else lp
                    _span = (tp - _e0) * _d; _risk = abs(_e0 - sl)
                    if _span > 0 and 0.5 * _span <= (lp - _e0) * _d < 0.9 * _span:      # fires only while price is CURRENTLY at 50% or more (and not almost at the target)
                        _dp = eng.price_decimals(sym); _cur_r = (lp - _e0) * _d / _risk if _risk else 0; _half = _e0 + _d * 0.5 * _span * 1.0
                        entry["half_sent"] = True; dirty = True
                        telegram_post("sendMessage", {"chat_id": entry["chat_id"], "text":
                            f"🎯 HALFWAY - {sym} {'BUY' if _bull else 'SELL'}\nPrice is now {lp:.{_dp}f}: {(lp - _e0) * _d / _span * 100:.0f}% of the way to your target ({_cur_r:+.1f}R). Halfway is {_half:.{_dp}f}.\n\nWhat do you want to do?\n🔒 Close now - take the profit on the table, the trade is closed in your journal at the live price (close it on your broker too).\n▶️ Continue - keep it running to the target {tp:.{_dp}f}.\n\nYour call - neither choice is a recommendation.",
                            "reply_markup": {"inline_keyboard": [[{"text": "🔒 Close now", "callback_data": f"CLOSE_{signal_id}"}, {"text": "▶️ Continue", "callback_data": f"HALFGO_{signal_id}"}]]}})
            except Exception as e: print(f"[HALFWAY] {sym}: {e}", file=sys.stderr)

        if not outcome and young.get(sym, 99) < 24:
            try: wave_test_check(entry.get("email", ""), entry.get("chat_id"), entry, sym, candles)
            except Exception as e: print(f"[WAVE] {sym}: {e}", file=sys.stderr)

        shift = None
        if not outcome and tm is not None:
            try:
                if get_user_settings(entry.get("email", "")).get("shift_guard", True):
                    shift = tm.shift_check(entry.get("entry"), sl, tp, "BULLISH" in str(bias).upper(), candles, _safe_dt(entry.get("time", "")),
                                           lambda k: _safe_dt(str(k.get("time", "")).replace(" ", "T")), sym)
            except Exception as e: print(f"[SHIFT] {sym}: {e}", file=sys.stderr)
        if shift:
            ok_, msg_, info_ = close_tracked_trade(entry.get("email"), signal_id, shift["price"], auto=True)
            if ok_:
                tracked.pop(signal_id, None); dirty = True
                resolved.append({"symbol": sym, "outcome": "SHIFT", "pnl": info_["pnl"], "email": entry.get("email")})
                if entry.get("chat_id") and os.getenv("TELEGRAM_BOT_TOKEN"):
                    try: requests.post(f"https://api.telegram.org/bot{os.getenv('TELEGRAM_BOT_TOKEN')}/sendMessage", json={"chat_id": entry["chat_id"], "text":
                        f"⚠️ MARKET SHIFT - {sym}: price had run to +{shift['peak_r']:.1f}R and has now turned back to {shift['cur_r']:+.1f}R.\nClose this trade now at market to secure what is left, instead of risking a full loss.\n\n{msg_}"}, timeout=10)
                    except Exception: pass
            continue

        if outcome:
            if outcome == "WIN": pnl = round(risk_amt * rr, 2)
            elif outcome == "LOSS": pnl = round(-risk_amt, 2)
            elif outcome == "LOCKED": pnl = round(risk_amt * (mres or {}).get("lock_r", 0), 2)
            else: pnl = 0.0                                    # BE: stopped at the moved-to-breakeven stop
            j_status = "WIN" if outcome == "LOCKED" else outcome
            j_result = {"BE": f"Auto-detected BE (stop at breakeven, as advised) @ {current}",
                        "LOCKED": f"Auto-detected WIN (stopped at locked profit +{(mres or {}).get('lock_r', 0):g}R) @ {current}"}.get(outcome, f"Auto-detected {outcome} @ {current}")
            hit_t = _HIT_TIME.pop(id(entry), None)
            if hit_t:
                try:
                    hd = _safe_dt(str(hit_t).replace(" ", "T"))
                    if hd and (now - hd).total_seconds() > 1800:     # detected well after it happened (data gap / feed limit): say so
                        j_result += f" [price touched it at {hd.strftime('%m-%d %H:%M')}, logged late]"
                except Exception: pass
            journal = load_json(JOURNAL_FILE, list)
            journal.append({
                "time": now.strftime("%m-%d %H:%M"), "symbol": sym,
                "status": j_status, "result": j_result,
                "pnl": pnl, "entry": entry.get("entry"), "sl": sl, "tp": tp,
                "date": now.strftime("%Y-%m-%d"), "currency": entry.get("currency","ZAR"),
                "email": entry.get("email"),
                **({"wave": entry.get("wave"), "wave_r": round(pnl / risk_amt, 2) if risk_amt else None} if entry.get("wave") else {}),
            })
            save_json(JOURNAL_FILE, _trim_journal(journal))
            if outcome in ("BE", "LOCKED") and entry.get("smooth"):
                try:
                    sd = load_json(SMOOTH_DONE_FILE, dict); sd[signal_id] = {"entry": dict(entry), "jtime": now.strftime("%m-%d %H:%M"), "symbol": sym, "email": entry.get("email"), "at": now.isoformat()}
                    for k_ in sorted(sd, key=lambda k: sd[k].get("at", ""))[:-200]: sd.pop(k_, None)
                    save_json(SMOOTH_DONE_FILE, sd)
                except Exception as e: print(f"[SMOOTH DONE] {e}", file=sys.stderr)
            try:
                ad = load_json(AUTO_DONE_FILE, dict); ad[signal_id] = {"entry": dict(entry), "jtime": now.strftime("%m-%d %H:%M"), "symbol": sym, "email": entry.get("email"), "outcome": j_status, "pnl": pnl, "at": now.isoformat()}
                for k_ in sorted(ad, key=lambda k: ad[k].get("at", ""))[:-300]: ad.pop(k_, None)
                save_json(AUTO_DONE_FILE, ad)
            except Exception as e: print(f"[AUTO DONE] {e}", file=sys.stderr)
            del tracked[signal_id]; dirty = True
            resolved.append({"symbol": sym, "outcome": outcome, "pnl": pnl, "email": entry.get("email")})
            emoji = {"WIN": "✅", "LOCKED": "✅", "BE": "🟰"}.get(outcome, "❌")
            word = {"LOCKED": "WIN (locked profit)", "BE": "BREAKEVEN"}.get(outcome, outcome)
            owner_chat = entry.get("chat_id")
            if owner_chat:
                bot=os.getenv("TELEGRAM_BOT_TOKEN")
                if bot:
                    try: requests.post(f"https://api.telegram.org/bot{bot}/sendMessage", json={"chat_id":owner_chat,"text":f"{emoji} {sym} {word} — closed @ {current}, PnL {pnl:+.2f}","reply_markup":{"inline_keyboard":[[{"text":"↩️ My trade is still open","callback_data":f"STILLOPEN_{signal_id}"}]]}}, timeout=10)
                    except Exception: pass

    if resolved or dirty:
        save_json(TRACK_FILE, tracked)
    return jsonify({"resolved": resolved, "still_open": len(tracked)})

@app.route("/cron/check-expiry")
def cron_check_expiry():
    """Clears (a) TAKEN trades that have sat open too long without hitting
    SL or TP (mode-aware: scalp expires faster than regular), and
    (b) PENDING signals nobody actioned (no TOOK/SKIP press) within a few
    hours, so they don't stay actionable indefinitely. Notifies only the
    specific owner of whatever got cleared — not a broadcast."""
    if request.args.get("secret")!=os.getenv("CRON_SECRET"): return jsonify({"error":"bad secret"})
    now = datetime.now()

    tracked = load_json(TRACK_FILE, dict)
    expired = []
    for signal_id in list(tracked.keys()):
        entry = tracked[signal_id]
        opened = _safe_dt(entry.get("time",""))
        mode = entry.get("mode","regular")
        max_age_hours = TRADE_EXPIRY_HOURS.get(mode, 168)
        if opened is None or (now - opened).total_seconds() > max_age_hours * 3600:
            journal = load_json(JOURNAL_FILE, list)
            journal.append({
                "time": now.strftime("%m-%d %H:%M"), "symbol": entry.get("symbol"), "status": "EXPIRED",
                "result": f"Auto-expired after {max_age_hours}h with no SL/TP hit",
                "pnl": 0, "entry": entry.get("entry"), "date": now.strftime("%Y-%m-%d"),
                "email": entry.get("email"),
            })
            save_json(JOURNAL_FILE, _trim_journal(journal))
            owner_chat = entry.get("chat_id")
            del tracked[signal_id]
            expired.append(entry.get("symbol"))
            if owner_chat:
                bot=os.getenv("TELEGRAM_BOT_TOKEN")
                if bot:
                    try: requests.post(f"https://api.telegram.org/bot{bot}/sendMessage", json={"chat_id":owner_chat,"text":f"⏳ {entry.get('symbol')} auto-expired (no SL/TP hit in {max_age_hours}h)"}, timeout=10)
                    except Exception: pass
    if expired:
        save_json(TRACK_FILE, tracked)

    pending = load_json(PENDING_FILE, dict)
    pending_expired = []
    for signal_id in list(pending.keys()):
        entry = pending[signal_id]
        sent_at = _safe_dt(entry.get("sent_at",""))
        if sent_at is None or (now - sent_at).total_seconds() > PENDING_EXPIRY_HOURS * 3600:
            owner_chat = entry.get("chat_id")
            del pending[signal_id]
            pending_expired.append(entry.get("symbol"))
            if owner_chat:
                bot=os.getenv("TELEGRAM_BOT_TOKEN")
                if bot:
                    try: requests.post(f"https://api.telegram.org/bot{bot}/sendMessage", json={"chat_id":owner_chat,"text":f"⌛ Signal for {entry.get('symbol')} expired - not taken within {TOOK_WINDOW_MINUTES} minutes, so it can no longer be entered."}, timeout=10)
                    except Exception: pass
    if pending_expired:
        save_json(PENDING_FILE, pending)

    return jsonify({"expired_tracked": expired, "expired_pending": pending_expired})

@app.route("/cron/daily-reset")
def cron_daily_reset():
    """Resets every user's daily signal-send counter. Call once a day (e.g.
    00:05 UTC). Note: get_daily_signal_count() already self-heals per-user
    on date change even if this never fires, so a missed run isn't
    catastrophic — but running it keeps the stored file tidy."""
    if request.args.get("secret")!=os.getenv("CRON_SECRET"): return jsonify({"error":"bad secret"})
    today = datetime.now().strftime("%Y-%m-%d")
    prev = load_json(DAILY_COUNT_FILE, dict)
    prev_counts = {email: v.get("count",0) for email, v in prev.items() if isinstance(v, dict) and v.get("date")==today}
    save_json(DAILY_COUNT_FILE, {})  # every user's count self-heals to 0 on next read anyway
    return jsonify({"reset": True, "date": today, "previous_counts": prev_counts, "limit": MAX_SIGNALS_PER_DAY})

MAX_HEADSUPS_PER_DAY = 6

def maybe_send_heads_up(email, chat_id, symbol, hu):
    """Telegram 'price is heading toward an order block' note - NOT a signal. Once per setup per day,
    at most MAX_HEADSUPS_PER_DAY per user per day."""
    try:
        today = datetime.now().strftime("%Y-%m-%d"); sent = load_json(HEADSUP_FILE, dict)
        sent = {k: v for k, v in sent.items() if k.split("|")[-1] >= (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")}
        key = f"{email}|{hu['key']}|{today}"
        if key in sent: return False
        if sum(1 for k in sent if k.startswith(email + "|") and k.endswith(today)) >= MAX_HEADSUPS_PER_DAY: return False
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": "📍 SETUP FORMING - NOT A SIGNAL\n" + hu["text"] + "\n\n⚠️ This is NOT an official signal: the bot has not confirmed an entry and gives no stop loss or take profit. You may take it at your own risk - or wait for the official signal."})
        if res.get("ok"):
            sent[key] = datetime.now().isoformat(); save_json(HEADSUP_FILE, sent); return True
    except Exception as e:
        print(f"[HEADS-UP] {symbol}: {e}", file=sys.stderr)
    return False

def alert_admin(key, text, every_hours=6):
    """Tell the admin on Telegram when something stops the bot from working (at most once per `every_hours` per kind)."""
    try:
        chat = (load_json(TG_FILE, dict).get("admin@agent35.com") or {}).get("chat_id") or os.getenv("TELEGRAM_CHAT_ID")
        if not chat: return False
        system = load_json(SYSTEM_FILE, dict); al = system.get("admin_alerts", {})
        last = _safe_dt(al.get(key, ""))
        if last and (datetime.now() - last).total_seconds() < every_hours * 3600: return False
        res = telegram_post("sendMessage", {"chat_id": chat, "text": text})
        if res.get("ok"):
            al[key] = datetime.now().isoformat(); system["admin_alerts"] = al; save_json(SYSTEM_FILE, system); return True
    except Exception as e:
        print(f"[ADMIN ALERT] {e}", file=sys.stderr)
    return False


# ---- WEEKLY LOG + FRIDAY SUMMARY: so a quiet week is explained instead of looking like a dead bot ----
_WEEK_LABELS = {"learning": "held back by pair learning (that pair's recent record was poor)",
                "fvg": "rejected: no fair value gap (the move was not strong enough)",
                "cost": "skipped: spread too large for the stop distance",
                "unconfirmed": "zone reached but price never confirmed with a 15m shift",
                "overrisk": "skipped: too big for your risk setting (turn on 'Trades bigger than my risk' in Settings to receive these)"}

def _week_start_str(now=None):
    now = now or datetime.now(); return (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")

def flush_week_events(events):
    """events: list of (email, kind, key). Stored as unique keys per kind so repeated scans of the same setup count once."""
    if not events: return
    try:
        wk = _week_start_str(); log = load_json(WEEKLOG_FILE, dict)
        for email, kind, key in events:
            rec = log.get(email)
            if not isinstance(rec, dict) or rec.get("week") != wk: rec = {"week": wk, "ev": {}}
            lst = rec["ev"].setdefault(kind, [])
            if key not in lst: lst.append(key)
            log[email] = rec
        save_json(WEEKLOG_FILE, log)
    except Exception as e: print(f"[WEEKLOG] {e}", file=sys.stderr)

def _setup_events_from(email, sym, r, today):
    """Which 'looked at but not sent' bucket (if any) this analysis belongs in."""
    d = r.get("details") or {}
    if d.get("cost_skip"): return [(email, "cost", f"{sym}|{today}")]
    w = d.get("waiting_for")
    if w == "fvg": return [(email, "fvg", f"{sym}|{today}")]
    if w == "confirmation": return [(email, "unconfirmed", f"{sym}|{today}")]
    return []

def build_weekly_summary(email, user_settings):
    wk = _week_start_str(); rec = (load_json(WEEKLOG_FILE, dict).get(email) or {})
    ev = rec.get("ev", {}) if rec.get("week") == wk else {}
    journal = [j for j in load_json(JOURNAL_FILE, list) if j.get("email") == email and str(j.get("date", "")) >= wk]
    wins = sum(1 for j in journal if j.get("status") == "WIN"); losses = sum(1 for j in journal if j.get("status") == "LOSS"); be = sum(1 for j in journal if j.get("status") == "BE")
    ccy = user_settings.get("currency", "ZAR")
    pnl = sum(convert_amount(j.get("pnl", 0) or 0, j.get("currency") or "ZAR", ccy) for j in journal if j.get("status") in ("WIN", "LOSS", "BE"))
    cur = CURRENCY_MAP.get(ccy, CURRENCY_MAP["ZAR"])["symbol"]
    sent_n = len(ev.get("sent", []))
    lines = ["📅 YOUR WEEK WITH AGENT 35", "", f"📨 Signals sent to you this week: {sent_n}"]
    if wins + losses + be:
        lines.append(f"📊 Your finished trades: {wins} won, {losses} lost" + (f", {be} breakeven" if be else "") + f" ({_sm(cur, pnl)})")
    elif sent_n:
        lines.append("📊 Your finished trades: none closed yet this week")
    held = [(k, len(ev.get(k, []))) for k in ("unconfirmed", "fvg", "cost", "learning", "overrisk") if ev.get(k)]
    if held:
        lines += ["", "🔍 Setups the bot looked at but did NOT send:"] + [f"• {n} {_WEEK_LABELS[k]}" for k, n in held]
    lines += ["", "The bot only sends a signal when a full setup confirms, and it holds back anything weak on purpose. A quiet week with no signal is the filter doing its job, not the bot being switched off." if sent_n == 0 else
              "Every signal above passed the full checklist. Weeks differ - judge the bot over many trades, not one week.",
              ]
    a45_block = a45_week_block(email, wk)
    if a45_block: lines += [""] + a45_block
    lines += ["", "Have a great weekend. Trade safe."]
    return "\n".join(lines)

# ---- AGENT 45 IN THE WEEKLY SUMMARY, MONTHLY SUMMARY AND YEAR REVIEW ----
PERIOD_FILE = os.path.join(BASE_DIR, "period_stats.json")          # per user, per month totals that survive the journal being trimmed
REPORTS_SENT_FILE = os.path.join(BASE_DIR, "reports_sent.json")    # monthly / yearly reports already sent

def _sm(sym, amt):
    return f"{'+' if amt >= 0 else '-'}{sym}{abs(amt):,.2f}"

def _a45_class(r):
    return "BE" if abs(r) < 0.1 else ("WIN" if r > 0 else "LOSS")

def a45_rows_for(email):
    try:
        return a45.user_journal(_a45_ctx, email) if a45 is not None else []
    except Exception: return []

def a45_enabled_for(email):
    try: return bool(a45 is not None and a45.get_settings(_a45_ctx, email).get("enabled"))
    except Exception: return False

def a45_week_block(email, wk):
    """Agent 45 lines for the Friday summary: only for users who use Agent 45 (switched on, or with scalps this week)."""
    rows = [r for r in a45_rows_for(email) if str(r.get("closed", ""))[:10] >= wk]
    if not rows and not a45_enabled_for(email): return []
    out = ["⚡ YOUR WEEK WITH AGENT 45"]
    if not rows: return out + ["No scalps closed this week."]
    c = [_a45_class(r["r"]) for r in rows]; w, l, be = c.count("WIN"), c.count("LOSS"), c.count("BE")
    net_r = sum(r["r"] for r in rows); money = sum(r["pnl"] for r in rows)
    out.append(f"📊 {len(rows)} scalps: {w} won, {l} lost" + (f", {be} breakeven" if be else "") + f" ({net_r:+.1f}R, {_sm('$', money)})")
    best = max(rows, key=lambda r: r["r"])
    if best["r"] > 0: out.append(f"Best scalp: {best['symbol']} {best['r']:+.1f}R")
    return out

def _blank_stats():
    return {"n": 0, "w": 0, "l": 0, "be": 0, "pnl_usd": 0.0, "r": 0.0, "pairs": {}}

def _add_stat(b, cls, pnl_usd, r, sym):
    b["n"] += 1; b[{"WIN": "w", "LOSS": "l", "BE": "be"}[cls]] += 1; b["pnl_usd"] += pnl_usd; b["r"] += r
    pr = b["pairs"].setdefault(sym, {"n": 0, "pnl_usd": 0.0}); pr["n"] += 1; pr["pnl_usd"] += pnl_usd

def rollup_period_stats():
    """Fold every user's journal rows into per-month totals (money kept in USD). The journals only keep each user's recent trades (2000 finished + 150 notes),
    so these totals are what the monthly and yearly reports are built from. A month's total is only replaced by a bigger count."""
    try:
        store = load_json(PERIOD_FILE, dict); changed = False
        per = {}
        for j in load_json(JOURNAL_FILE, list):
            em = j.get("email"); st = j.get("status"); mo = str(j.get("date", ""))[:7]
            if not em or st not in ("WIN", "LOSS", "BE") or len(mo) != 7: continue
            usd = convert_amount(j.get("pnl", 0) or 0, j.get("currency") or "ZAR", "USD")
            try: r = float(j.get("r", 0) or 0)
            except (TypeError, ValueError): r = 0.0
            _add_stat(per.setdefault(em, {}).setdefault(mo, {}).setdefault("a35", _blank_stats()), st, usd, r, j.get("symbol", "?"))
        if a45 is not None:
            for r in load_json(_a45_ctx.JOURNAL, list):
                em = r.get("email"); mo = str(r.get("closed", ""))[:7]
                if not em or len(mo) != 7: continue
                _add_stat(per.setdefault(em, {}).setdefault(mo, {}).setdefault("a45", _blank_stats()), _a45_class(r["r"]), float(r.get("pnl", 0) or 0), float(r["r"]), r.get("symbol", "?"))
        for em, months in per.items():
            for mo, prods in months.items():
                for prod, b in prods.items():
                    old = store.setdefault(em, {}).setdefault(mo, {}).get(prod)
                    if not old or b["n"] >= old["n"]:
                        store[em][mo][prod] = b; changed = True
        if changed: save_json(PERIOD_FILE, store)
    except Exception as e: print(f"[ROLLUP] {e}", file=sys.stderr)

def _merge_stats(blocks):
    out = _blank_stats()
    for b in blocks:
        if not b: continue
        for k in ("n", "w", "l", "be", "pnl_usd", "r"): out[k] += b[k]
        for sym, pr in b["pairs"].items():
            o = out["pairs"].setdefault(sym, {"n": 0, "pnl_usd": 0.0}); o["n"] += pr["n"]; o["pnl_usd"] += pr["pnl_usd"]
    return out

def _money(b, prod, ccy):
    """Agent 35 money in the user's currency; Agent 45 money is always dollars (its own USD account)."""
    if prod == "a45": return "$", b["pnl_usd"]
    return CURRENCY_MAP.get(ccy, CURRENCY_MAP["ZAR"])["symbol"], convert_amount(b["pnl_usd"], "USD", ccy)

def _stat_lines(title, prod, b, ccy):
    if not b or not b["n"]: return []
    sym, amt = _money(b, prod, ccy); wr = 100.0 * b["w"] / b["n"]
    out = [title, f"📊 {b['n']} trades: {b['w']} won, {b['l']} lost" + (f", {b['be']} breakeven" if b["be"] else "") + f" ({wr:.0f}% win rate)",
           f"💰 Result: {_sm(sym, amt)}" + (f" ({b['r']:+.1f}R)" if prod == "a45" else "")]
    pairs = sorted(b["pairs"].items(), key=lambda kv: -kv[1]["pnl_usd"])
    if len(pairs) >= 1 and pairs[0][1]["pnl_usd"] > 0:
        out.append(f"🏆 Best pair: {pairs[0][0]} ({_sm(sym, _money({'pnl_usd': pairs[0][1]['pnl_usd']}, prod, ccy)[1])})")
    if len(pairs) >= 2 and pairs[-1][1]["pnl_usd"] < 0:
        out.append(f"⚠️ Weakest pair: {pairs[-1][0]} ({_sm(sym, _money({'pnl_usd': pairs[-1][1]['pnl_usd']}, prod, ccy)[1])})")
    return out

def _month_name(key): return datetime.strptime(key + "-01", "%Y-%m-%d").strftime("%B %Y")

def build_monthly_report(email, month, ccy):
    mo = (load_json(PERIOD_FILE, dict).get(email) or {}).get(month) or {}
    a, b = mo.get("a35"), mo.get("a45")
    if not ((a and a["n"]) or (b and b["n"])): return None
    first = datetime.strptime(month + "-01", "%Y-%m-%d"); prev = (first - timedelta(days=1)).strftime("%Y-%m")
    pm = (load_json(PERIOD_FILE, dict).get(email) or {}).get(prev) or {}
    lines = [f"📆 YOUR {_month_name(month).upper()} REVIEW", ""]
    lines += _stat_lines("🎯 AGENT 35", "a35", a, ccy)
    if b and b["n"]: lines += ([""] if a and a["n"] else []) + _stat_lines("⚡ AGENT 45", "a45", b, ccy)
    cmp = []
    for prod, cur_b, lab in (("a35", a, "Agent 35"), ("a45", b, "Agent 45")):
        pb = pm.get(prod)
        if cur_b and cur_b["n"] and pb and pb["n"]:
            sym, now_amt = _money(cur_b, prod, ccy); _, was_amt = _money(pb, prod, ccy)
            cmp.append(f"{lab}: {_sm(sym, now_amt)} vs {_sm(sym, was_amt)} in {_month_name(prev).split()[0]} ({'up' if now_amt > was_amt else 'down'})")
    if cmp: lines += ["", "↔️ Compared with last month"] + cmp
    lines += ["", "Judge the bot over many trades, not one month. Trade safe."]
    return "\n".join(lines)

def build_year_review(email, year, ccy):
    store = load_json(PERIOD_FILE, dict).get(email) or {}
    def year_blocks(y):
        ms = {m: v for m, v in store.items() if m.startswith(f"{y}-")}
        return ms, _merge_stats([v.get("a35") for v in ms.values()]), _merge_stats([v.get("a45") for v in ms.values()])
    months, a, b = year_blocks(year)
    if not (a["n"] or b["n"]): return None
    lines = [f"🎆 YOUR {year} REVIEW", ""]
    lines += _stat_lines("🎯 AGENT 35", "a35", a, ccy)
    if b["n"]: lines += ([""] if a["n"] else []) + _stat_lines("⚡ AGENT 45", "a45", b, ccy)
    tot = {m: (v.get("a35") or _blank_stats())["pnl_usd"] + (v.get("a45") or _blank_stats())["pnl_usd"] for m, v in months.items()}
    if len(tot) >= 2:
        bm = max(tot, key=tot.get); wm = min(tot, key=tot.get)
        lines += ["", f"📈 Best month: {_month_name(bm).split()[0]}", f"📉 Weakest month: {_month_name(wm).split()[0]}"]
    prev_months, pa, pb = year_blocks(str(int(year) - 1))
    cmp = []
    for prod, cur_b, prev_b, lab in (("a35", a, pa, "Agent 35"), ("a45", b, pb, "Agent 45")):
        if cur_b["n"] and prev_b["n"] >= 20:
            sym, now_amt = _money(cur_b, prod, ccy); _, was_amt = _money(prev_b, prod, ccy)
            wr_now = 100.0 * cur_b["w"] / cur_b["n"]; wr_was = 100.0 * prev_b["w"] / prev_b["n"]
            cmp.append(f"{lab}: {_sm(sym, now_amt)} vs {_sm(sym, was_amt)} ({'up' if now_amt > was_amt else 'down'}), win rate {wr_now:.0f}% vs {wr_was:.0f}%, {cur_b['n']} vs {prev_b['n']} trades")
    if cmp: lines += ["", f"↔️ {year} compared with {int(year) - 1}"] + cmp
    lines += ["", f"Thank you for trading with us in {year}. Here's to a great {int(year) + 1}."]
    return "\n".join(lines)

def due_period_reports(now):
    """Reports due now: a month ends on its last day from 18:00 UTC; a year on 31 Dec from 18:00 UTC. For three days afterwards anything missed is sent."""
    import calendar
    out = []
    if now.day == calendar.monthrange(now.year, now.month)[1] and now.hour >= 18: out.append(("month", f"{now.year}-{now.month:02d}"))
    if now.day <= 3: out.append(("month", (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")))
    if now.month == 12 and now.day == 31 and now.hour >= 18: out.append(("year", str(now.year)))
    if now.month == 1 and now.day <= 3: out.append(("year", str(now.year - 1)))
    return out

def maybe_send_period_reports(email, chat_id, user_settings, now=None):
    """Called from the scan. Each report goes out once per user (remembered in reports_sent.json); a month or year with no trades sends nothing."""
    sent_any = False
    now = now or datetime.utcnow(); due = due_period_reports(now)
    if not due: return False
    try:
        sent = load_json(REPORTS_SENT_FILE, dict); ccy = user_settings.get("currency", "ZAR")
        for kind, key in due:
            sk = f"{email}|{kind}|{key}"
            if sk in sent: continue
            text = build_monthly_report(email, key, ccy) if kind == "month" else build_year_review(email, key, ccy)
            if text:
                res = telegram_post("sendMessage", {"chat_id": chat_id, "text": text})
                if not res.get("ok"): continue
                sent_any = True
            sent[sk] = now.isoformat()
        save_json(REPORTS_SENT_FILE, sent)
    except Exception as e: print(f"[REPORTS] {email}: {e}", file=sys.stderr)
    return sent_any

@app.route("/cron/report-preview")
def cron_report_preview():
    """Preview a report as text without sending: ?secret=...&kind=week|month|year&email=...&period=2026-12 (month) or 2026 (year)."""
    if request.args.get("secret") != os.getenv("CRON_SECRET"): return jsonify({"error": "bad secret"}), 403
    email = request.args.get("email", ""); kind = request.args.get("kind", "week"); period = request.args.get("period", "")
    us = get_user_settings(email); ccy = us.get("currency", "ZAR"); rollup_period_stats()
    if kind == "week": text = build_weekly_summary(email, us)
    elif kind == "month": text = build_monthly_report(email, period or datetime.utcnow().strftime("%Y-%m"), ccy)
    else: text = build_year_review(email, period or str(datetime.utcnow().year), ccy)
    return jsonify({"email": email, "kind": kind, "text": text})

def maybe_send_weekly_summary(email, chat_id, user_settings):
    """Friday after 15:00 UTC (17:00 SAST), once per user."""
    try:
        now = datetime.utcnow()
        if now.weekday() != 4 or now.hour < 15: return False
        today = now.strftime("%Y-%m-%d"); sent = load_json(HEADSUP_FILE, dict); key = f"{email}|WEEKLY|{today}"
        if key in sent: return False
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": build_weekly_summary(email, user_settings)})
        if res.get("ok"):
            sent = {k: v for k, v in sent.items() if k.split("|")[-1] >= (now - timedelta(days=2)).strftime("%Y-%m-%d")}
            sent[key] = now.isoformat(); save_json(HEADSUP_FILE, sent); return True
    except Exception as e: print(f"[WEEKLY] {email}: {e}", file=sys.stderr)
    return False

def _digest_line(sym, r):
    d = r.get("details") or {}
    if r.get("signal"): return f"• {sym}: SETUP READY ({r.get('direction') or r.get('bias')})"
    hu = d.get("heads_up")
    txt = (hu or {}).get("text") if hu else (r.get("reason") or d.get("reason") or "")
    txt = (txt or "no clear setup").split(". Pullback")[0]
    return f"• {sym}: {txt[:170]}"

def maybe_send_digest(email, chat_id, lines):
    """One 'market watch' message per user per day so a quiet week doesn't look like a dead bot."""
    try:
        now = datetime.utcnow()
        if now.hour < 5: return False
        today = now.strftime("%Y-%m-%d"); sent = load_json(HEADSUP_FILE, dict)
        key = f"{email}|DIGEST|{today}"
        if key in sent: return False
        body = "\n".join(lines[:12])
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": "🔭 DAILY MARKET WATCH (not a signal)\nThe bot is running and scanning. Where each pair stands:\n" + body + "\n\nSignals only fire when a full setup confirms - quiet days are normal."})
        if res.get("ok"):
            sent = {k: v for k, v in sent.items() if k.split("|")[-1] >= (now - timedelta(days=2)).strftime("%Y-%m-%d")}
            sent[key] = now.isoformat(); save_json(HEADSUP_FILE, sent); return True
    except Exception as e:
        print(f"[DIGEST] {email}: {e}", file=sys.stderr)
    return False

# ================= PAIR LEARNING (shadow tracking) =================
# Every signal the engine produces is also logged as a private paper trade (independent of any user), resolved against candles the
# scans have ALREADY fetched (zero extra API credits), and its result in R is added to that pair's record. See pair_learning.py.
SHADOW_MAX_OPEN = 40
SHADOW_EXPIRY_H = {"CONT": 168, "PB": 168, "SCALP": 6}
_NEUTRAL = {"trading_mode": "regular", "trade_news": True, "rr_ratio": 2.0, "min_risk_reward": 1.5}

def news_state(sym):
    """'before' (high-impact news for this pair in the next 2h), 'after' (released in the last 2h) or 'quiet'. Used as a learning feature."""
    try:
        ccy = nc.currencies_for_symbol(sym)
        if not ccy: return "quiet"
        now = datetime.utcnow()
        for e in nc.upcoming_high_impact(hours_ahead=2, lookback_minutes=120):
            if e.get("currency") in ccy:
                return "before" if e["time"] >= now else "after"
    except Exception: pass
    return "quiet"

def setup_features(sym, r, when=None):
    """The learning features of a signal (direction, session, score band, checklist items, news state)."""
    when = when or datetime.utcnow()
    entry, sl, tp = float(r.get("entry") or 0), float(r.get("stop_loss") or 0), float(r.get("take_profit") or 0)
    rr = abs(tp - entry) / abs(entry - sl) if entry and sl and entry != sl else 2.0
    return pl.features_of(r.get("bias", ""), when.hour, r.get("score") or 0, rr, (r.get("details") or {}).get("checklist"), news_state(sym))

def _cdt(k): return _safe_dt(str(k.get("time", "")).replace(" ", "T"))

def shadow_open(sym, r, kind):
    try:
        entry, sl, tp = float(r.get("entry") or 0), float(r.get("stop_loss") or 0), float(r.get("take_profit") or 0)
        bull = "BULLISH" in str(r.get("bias", "")).upper()
        if not (entry and sl and tp) or (bull and not (sl < entry < tp)) or ((not bull) and not (tp < entry < sl)): return False
        sh = load_json(SHADOW_FILE, dict)
        if len(sh) >= SHADOW_MAX_OPEN or any(v.get("symbol") == sym for v in sh.values()): return False
        now = datetime.utcnow()
        sh[f"{sym}|{int(now.timestamp())}"] = {"symbol": sym, "kind": kind, "bias": "BULLISH" if bull else "BEARISH", "entry": entry, "sl": sl, "tp": tp,
                                                "time": now.isoformat(), "last_check": now.isoformat(), "score": r.get("score"), "feats": setup_features(sym, r, now)}
        save_json(SHADOW_FILE, sh); return True
    except Exception as e:
        print(f"[SHADOW OPEN] {sym}: {e}", file=sys.stderr); return False

def _shadow_candles(sym, since):
    """Finest cached candles that reach back to `since` (so a gap between scans cannot hide a hit); else the coarsest we have."""
    best = []
    for iv in ("5min", "15min", "1h"):
        c = eng.cached_candles(sym, iv) if hasattr(eng, "cached_candles") else []
        if not c: continue
        best = c
        first = _cdt(c[0])
        if first and since and first <= since: return c
    return best

def shadow_resolve():
    """Settle open shadow trades whose SL/TP has been touched (or that expired). Returns how many were settled."""
    if pl is None: return 0
    sh = load_json(SHADOW_FILE, dict)
    if not sh: return 0
    stats = load_json(PAIR_STATS_FILE, dict); n_done = 0; changed = False
    for sid in list(sh.keys()):
        v = sh[sid]
        try:
            sym, kind = v["symbol"], v["kind"]; entry, sl, tp = float(v["entry"]), float(v["sl"]), float(v["tp"])
            bull = v["bias"] == "BULLISH"; opened = _safe_dt(v["time"]); since = _safe_dt(v.get("last_check") or v["time"])
            candles = _shadow_candles(sym, since)
            risk = abs(entry - sl); out = None; px = None; last_t = since
            for k in candles:
                kt = _cdt(k)
                if not kt or kt < since or (opened and kt < opened): continue
                last_t = max(last_t, kt)
                hi, lo = float(k["high"]), float(k["low"])
                if (lo <= sl) if bull else (hi >= sl): out, px = "LOSS", sl; break
                if (hi >= tp) if bull else (lo <= tp): out, px = "WIN", tp; break
            if not out and (datetime.utcnow() - opened).total_seconds() / 3600 >= SHADOW_EXPIRY_H.get(kind, 168):
                out, px = "EXPIRED", (float(candles[-1]["close"]) if candles else entry)
            if not out:
                v["last_check"] = last_t.isoformat(); changed = True; continue
            d = 1.0 if bull else -1.0
            r_gross = (px - entry) * d / risk if risk else 0.0
            sp = eng.est_spread(sym, entry) if hasattr(eng, "est_spread") else None
            r_net = r_gross - ((sp / risk) if (sp and risk) else 0.0)
            pl.record(stats, sym, kind, r_net, datetime.utcnow().isoformat())
            if v.get("feats"): pl.record_features(stats, sym, kind, v["feats"], r_net)
            rec = stats[pl.key(sym, kind)]; lg = rec.setdefault("log", [])
            lg.append({"t": datetime.utcnow().strftime("%m-%d %H:%M"), "dir": "BUY" if bull else "SELL", "out": out, "r": round(r_net, 2)}); rec["log"] = lg[-10:]
            del sh[sid]; n_done += 1; changed = True
        except Exception as e:
            print(f"[SHADOW RESOLVE] {sid}: {e}", file=sys.stderr)
    if changed:
        save_json(SHADOW_FILE, sh)
        if n_done: save_json(PAIR_STATS_FILE, stats)
    return n_done

def learning_pass(regular_syms, scalp_syms, t0, budget_s):
    """Run after a scan: settle old shadow trades, then log new engine signals for the pairs that were just analysed (candles are cached, so no credits)."""
    out = {"settled": 0, "opened": 0}
    if pl is None or not LEARNING_ON: return out
    try: out["settled"] = shadow_resolve()
    except Exception as e: print(f"[LEARNING] resolve: {e}", file=sys.stderr)
    open_syms = {v.get("symbol") for v in load_json(SHADOW_FILE, dict).values()}
    jobs = [(s, "regular") for s in sorted(regular_syms)] + [(s, "scalp") for s in sorted(scalp_syms - regular_syms)]
    for sym, mode in jobs:
        if time.monotonic() - t0 > budget_s: break
        if sym in open_syms: continue
        try:
            r = cached_analysis(sym, {**_NEUTRAL, "trading_mode": mode, "pullback_trades": mode == "regular"})
            if (r.get("details") or {}).get("data_error") or not r.get("signal"): continue
            kind = "SCALP" if mode == "scalp" else ("PB" if r.get("pullback") else "CONT")
            if shadow_open(sym, r, kind): out["opened"] += 1; open_syms.add(sym)
        except Exception as e:
            print(f"[LEARNING] {sym}: {e}", file=sys.stderr)
    return out

def maybe_send_learning_notice(email, chat_id, sym, kind, why):
    """Tell the user (max once per pair per day) why a setup on their watchlist was held back, so it is never silent."""
    try:
        today = datetime.utcnow().strftime("%Y-%m-%d"); sent = load_json(HEADSUP_FILE, dict); key = f"{email}|LEARN|{sym}|{kind}|{today}"
        if key in sent: return False
        res = telegram_post("sendMessage", {"chat_id": chat_id, "text": f"🧠 {sym}: a setup was found but held back.\n{why}.\nThis is the bot's pair learning - it only sends what has been working on each pair. (Sent once a day.)"})
        if res.get("ok"): sent[key] = datetime.utcnow().isoformat(); save_json(HEADSUP_FILE, sent); return True
    except Exception as e: print(f"[LEARN NOTICE] {e}", file=sys.stderr)
    return False

@app.route("/pair-learning")
def pair_learning_page():
    """What the bot has learned about each pair: its record per setup type, and what that changes (sent / only best setups / paused)."""
    if not session.get("user"): return redirect("/login")
    is_admin = session.get("user") == "admin@agent35.com"
    if pl is None:
        return pro_layout("<div style='max-width:900px;margin:0 auto;padding:14px'><h1 style='font-size:20px;font-weight:900'>Pair learning</h1><p style='color:#94a3b8'>pair_learning.py is not deployed on the server yet.</p></div>", "Pair learning", is_admin=is_admin)
    stats = load_json(PAIR_STATS_FILE, dict); shadow = load_json(SHADOW_FILE, dict)
    syms = sorted(set(pl.PRIORS) | {(k.split("|")[1] if k.startswith("FEAT|") else k.split("|")[0]) for k in stats})
    icon = {"strong": "⭐", "proven": "⭐", "normal": "🟢", "learning": "🔵", "weak": "🟡", "paused": "⏸️", "blocked": "⛔"}
    what = {"strong": "sent - proven pair", "proven": "sent to users who turned pullbacks on", "normal": "sent", "learning": "sent (still learning)" , "weak": "only 7/10 or better",
            "paused": "paused - resumes when it recovers", "blocked": "not sent - not proven"}
    def cell(sym, kind):
        ev = pl.evaluate(stats, sym, kind)
        if ev["n"] == 0 and ev["status"] == "learning" and kind != "CONT": return "<td style='color:#64748b'>-</td>"
        return f"<td>{icon.get(ev['status'], '')} <b>{ev['avg']:+.2f}R</b> <span style='color:#64748b'>({ev['n']} trades, {ev['live_n']} live)</span><br><span style='font-size:11px;color:#94a3b8'>{what.get(ev['status'], '')}</span></td>"
    def rules_html(s):
        rl = pl.learned_rules(stats, s)
        return "".join(f"🚫 skips {_esc(pl.FEATURE_LABELS.get(fv, fv))} ({m:+.2f}R, {n} trades)<br>" for fv, n, m in rl)
    rows = "".join(f"<tr><td style='font-weight:800'>{_esc(s)}</td>{cell(s,'CONT')}{cell(s,'PB')}{cell(s,'SCALP')}<td style='color:#94a3b8;font-size:12px'>{rules_html(s)}{'<br>tracking a setup now' if any(v.get('symbol')==s for v in shadow.values()) else ''}</td></tr>" for s in syms)
    last = (load_json(SYSTEM_FILE, dict)).get("last_learning") or {}
    content = f"""<div style='max-width:1000px;margin:0 auto;padding:14px'>
<h1 style='font-size:22px;font-weight:900;margin:0'>🧠 Pair learning</h1>
<p style='color:#94a3b8;font-size:13px;line-height:1.5;margin:8px 0 14px'>The bot privately tracks every setup it finds on every pair (no money involved) and keeps the score in R (profit in units of risk, after spread). It starts from the Mar-Nov 2026 backtests and updates with live results. It only ever becomes <b>more selective</b>: proven pairs are tagged ⭐, weak pairs need 7/10+, and a losing pair is paused until its record recovers. Pullback trades are only sent on pairs where they have proven positive. Pairs not listed here are still learning and use the standard rules.</p>
<div class='card' style='overflow-x:auto'><table style='width:100%;font-size:13px;border-collapse:collapse'><tr style='text-align:left;color:#64748b'><th>Pair</th><th>Regular</th><th>Pullback</th><th>Scalp</th><th>Learned rules / status</th></tr>{rows}</table></div>
<p style='color:#64748b;font-size:11px;margin-top:10px'>Paper trades open now: {len(shadow)} · last learning pass: {_esc(str(last.get('at',''))[:19]) or 'not yet'} (settled {last.get('settled', 0)}, new {last.get('opened', 0)}). Past results do not guarantee future results.</p></div>"""
    return pro_layout(content, "Pair learning", is_admin=is_admin)

@app.route("/cron/scan")
def cron_scan():
    """FIXED: scans EACH linked user's own watchlist using THEIR OWN
    settings, and only sends a signal to them for symbols THEY actually
    watch — no more grabbing one arbitrary user's settings and broadcasting
    the result to everyone. Users without a linked Telegram are skipped
    here (nothing to send a TOOK/SKIP button to); they can still use the
    dashboard's manual Send button, which tracks immediately for them.

    Daily signal cap is PER-USER (see get_daily_signal_count) — one user
    hitting their limit only stops THEIR sends for the rest of the day, it
    no longer stops the scan for everyone else. That was the bug behind
    signals going silent system-wide partway through the day."""
    if request.args.get("secret")!=os.getenv("CRON_SECRET"): return jsonify({"error":"bad secret"})
    system=load_json(SYSTEM_FILE, dict); system["last_scan"]=datetime.now().isoformat(); system["total_scans"]=system.get("total_scans",0)+1; save_json(SYSTEM_FILE, system)

    tg_users = load_json(TG_FILE, dict)
    sent=[]; skipped=[]; daily_counts={}
    scan_stats = {"analyzed": 0, "data_errors": 0, "deferred": [], "last_data_error": None}; cursors = {}
    if hasattr(eng, "td_set_patience"): eng.td_set_patience(60)    # wait for a free per-minute slot rather than skipping pairs
    seen_analysis = {}
    regular_syms, scalp_syms = set(), set()
    _pstats = load_json(PAIR_STATS_FILE, dict) if pl is not None else {}

    # FAIRNESS + TIME LIMIT. Users used to be scanned in one fixed order with no time limit while the server kills any request after 120s
    # (gunicorn --timeout). A slow scan (cold data, per-minute waits) died partway through, so whoever was LAST in the list was never
    # reached - scan after scan - while everyone before them kept getting signals. Now: the starting user rotates every scan, the scan
    # stops cleanly at ~100s, and the next scan starts at the first user it did not reach.
    _t0 = time.monotonic(); SCAN_DEADLINE_S = float(os.getenv("SCAN_DEADLINE_S", "100"))
    _users = list(tg_users.items()); _n = len(_users)
    _start = (int((load_json(SYSTEM_FILE, dict)).get("scan_user_cursor", 0)) % _n) if _n else 0
    _users = _users[_start:] + _users[:_start]
    reached = set(); not_reached = []; next_cursor = None; week_events = []; _today_u = datetime.utcnow().strftime("%Y-%m-%d")
    for _ui, (email, chat_data) in enumerate(_users):
        if time.monotonic() - _t0 > SCAN_DEADLINE_S:
            not_reached = [e for e, _ in _users[_ui:]]; next_cursor = (_start + _ui) % _n; break
        reached.add(email)
        chat_id = chat_data.get("chat_id")
        if not chat_id: continue
        # FIXED: this used to skip any user without a saved settings row
        # (`if not user_settings: continue`). Linking Telegram does NOT create
        # that row — only pressing Save on the Settings page does — so a user
        # who linked Telegram and never touched Settings was silently skipped
        # by every scan, forever: "connected, but nothing ever sends".
        # get_user_settings() returns the same defaults the dashboard shows.
        user_settings = get_user_settings(email)

        if user_tracked_count(email) >= MAX_TRACKED:
            skipped.append(f"{email} AT_LIMIT"); continue
        if get_daily_signal_count(email) >= MAX_SIGNALS_PER_DAY:
            skipped.append(f"{email} DAILY_LIMIT_REACHED"); continue

        if not user_session_open(user_settings):
            skipped.append(f"{email} OUTSIDE_CHOSEN_SESSIONS"); continue
        paused, why = protection_status(email)
        if paused:
            skipped.append(f"{email} PROTECTION_PAUSE: {why}"); maybe_send_pause_notice(email, chat_id, why); continue
        digest_lines = []
        syms_all = user_settings.get("symbols", [])[:MAX_SYMBOLS_PER_USER]
        cur = (system.get("scan_cursor") or {}).get(email)
        start = syms_all.index(cur) if cur in syms_all else 0
        order = syms_all[start:] + syms_all[:start]        # resume where the last run ran out of data budget
        stopped_at = None
        for sym in order:
            if time.monotonic() - _t0 > SCAN_DEADLINE_S: skipped.append(f"{email} SCAN_TIME_LIMIT (remaining pairs next run)"); break
            if get_daily_signal_count(email) >= MAX_SIGNALS_PER_DAY:
                skipped.append(f"{email} DAILY_LIMIT_REACHED"); break
            if user_tracked_count(email) >= MAX_TRACKED: break
            if not _market_open_now(sym): continue           # weekend / closed market: no data credits spent
            if user_has_open_or_pending(email, sym): continue
            if symbol_in_cooldown(email, sym): skipped.append(f"{email}:{sym} COOLDOWN_AFTER_LOSS"); continue
            try:
                r = cached_analysis(sym, user_settings)
                scan_stats["analyzed"] += 1
                seen_analysis[sym] = {"reason": str(r.get("reason") or "")[:300], "bias": r.get("bias"), "score": r.get("score"), "signal": bool(r.get("signal")),
                                      "stage": (r.get("details") or {}).get("waiting_for") or (r.get("details") or {}).get("phase") or "", "at": datetime.now().isoformat()}
                if (r.get("details") or {}).get("data_error"):
                    scan_stats["data_errors"] += 1; scan_stats["deferred"].append(sym); scan_stats["last_data_error"] = r.get("reason")
                    if stopped_at is None: stopped_at = sym
                    if not td_available(): break      # out of calls for now: stop, the next run continues from here
                    continue
                (scalp_syms if user_settings.get("trading_mode") == "scalp" else regular_syms).add(sym)
                digest_lines.append(_digest_line(sym, r))
                if not r.get('signal'): week_events += _setup_events_from(email, sym, r, _today_u)
                if not r.get('signal'):
                    hu = (r.get('details') or {}).get('heads_up')
                    if hu and maybe_send_heads_up(email, chat_id, sym, hu): sent.append(f"{email}:{sym} heads-up")
                    continue
                if pl is not None and LEARNING_ON:         # PAIR LEARNING gate: only send what has been working on this pair
                    _kind = "PB" if r.get("pullback") else ("SCALP" if user_settings.get("trading_mode") == "scalp" else "CONT")
                    _ok_l, _why = pl.gate(_pstats, sym, _kind, r.get("score"))
                    if not _ok_l:
                        shadow_open(sym, r, _kind)               # a setup the record would hold back is ALWAYS paper-tracked, so it still teaches the pair
                    if not _ok_l and not LEARNING_BLOCKS:
                        r = {**r, "learn_note": f"🧪 TEST PERIOD: the bot's record on {sym} would normally hold this back ({_why}). It is sent anyway so live results can teach the bot - treat it as lower confidence."}
                        _ok_l = True; _why = ""
                    if not _ok_l:
                        skipped.append(f"{email}:{sym} HELD_BY_PAIR_LEARNING: {_why}"); week_events.append((email, "learning", f"{sym}|{_today_u}"))
                        if sym in seen_analysis: seen_analysis[sym]["reason"] = f"SETUP FOUND BUT HELD BACK by pair learning: {_why}"
                        maybe_send_learning_notice(email, chat_id, sym, _kind, _why); continue
                    if _why: r = {**r, "learn_note": _why}
                    if _kind != "PB":                          # per-pair feature learning: hold back setups of a type that keeps losing on THIS pair
                        _ok_f, _why_f = pl.gate_features(_pstats, sym, _kind, setup_features(sym, r))
                        if not _ok_f:
                            shadow_open(sym, r, _kind)
                        if not _ok_f and not LEARNING_BLOCKS:
                            r = {**r, "learn_note": f"🧪 TEST PERIOD: this type of {sym} setup has been losing in the bot's record ({_why_f}). It is sent anyway so live results can teach the bot - treat it as lower confidence."}
                            _ok_f = True
                        if not _ok_f:
                            skipped.append(f"{email}:{sym} HELD_BY_PAIR_LEARNING: {_why_f}"); week_events.append((email, "learning", f"{sym}|{_today_u}"))
                            if sym in seen_analysis: seen_analysis[sym]["reason"] = f"SETUP FOUND BUT HELD BACK by pair learning: {_why_f}"
                            maybe_send_learning_notice(email, chat_id, sym, _kind + "-F", _why_f); continue
                if user_settings.get("one_per_group", True):
                    _cor = correlated_open_trade(email, sym)
                    if _cor:
                        skipped.append(f"{email}:{sym} CORRELATED_WITH_OPEN_{_cor}")
                        if sym in seen_analysis: seen_analysis[sym]["reason"] = f"SETUP FOUND but you already have {_cor} open - {sym} moves with it, so stacking them would double the same bet"
                        continue
                ok, info = dispatch_signal_to_user(email, chat_id, sym, r, user_settings)
                if ok:
                    sent.append(f"{email}:{sym}"); week_events.append((email, "sent", f"{sym}|{datetime.utcnow().strftime('%Y%m%d%H%M')}"))
                    try: contradiction_heads_up(email, chat_id, sym, r, user_settings)
                    except Exception as e: print(f"[CONTRA] {sym}: {e}", file=sys.stderr)
                else:
                    skipped.append(f"{email}:{sym} {info.get('error')}")
                    if info.get("over_risk"): week_events.append((email, "overrisk", f"{sym}|{_today_u}"))
                    if sym in seen_analysis: seen_analysis[sym]["reason"] = f"SETUP FOUND BUT NOT DELIVERED to {email[:3]}***: {info.get('error')}"
            except Exception as e:
                skipped.append(f"{email}:{sym} ERROR:{e}")
        cursors[email] = stopped_at or ""
        if digest_lines and maybe_send_digest(email, chat_id, digest_lines): sent.append(f"{email}: daily market watch")
        daily_counts[email] = get_daily_signal_count(email)

    flush_week_events(week_events)
    # Friday summary (after 15:00 UTC): sent from the scan itself, so no extra cron job is needed
    if datetime.utcnow().weekday() == 4 and datetime.utcnow().hour >= 15:
        for _e, _cd in tg_users.items():
            if time.monotonic() - _t0 > SCAN_DEADLINE_S + 8: break
            if _cd.get("chat_id") and maybe_send_weekly_summary(_e, _cd["chat_id"], get_user_settings(_e)): sent.append(f"{_e}: weekly summary")
    rollup_period_stats()
    if due_period_reports(datetime.utcnow()):
        for _e, _cd in tg_users.items():
            if time.monotonic() - _t0 > SCAN_DEADLINE_S + 8: break
            if _cd.get("chat_id") and maybe_send_period_reports(_e, _cd["chat_id"], get_user_settings(_e)): sent.append(f"{_e}: period report")
    learn = learning_pass(regular_syms, scalp_syms, _t0, SCAN_DEADLINE_S + 12)
    # record how healthy this run was, so /health (and the admin alert) can say when the data feed is the reason for silence
    system = load_json(SYSTEM_FILE, dict)
    system["last_learning"] = {**learn, "at": datetime.now().isoformat()}
    system["scan_cursor"] = cursors
    system["scan_user_cursor"] = next_cursor if next_cursor is not None else ((_start + 1) % _n if _n else 0)   # rotate the start every scan
    system["last_scan_seconds"] = round(time.monotonic() - _t0, 1)
    if hasattr(eng, "td_set_patience"): eng.td_set_patience(0)
    la = system.get("last_analysis", {}); la.update(seen_analysis); system["last_analysis"] = la
    scan_stats["deferred"] = sorted(set(scan_stats["deferred"]))
    system["last_scan_stats"] = {**scan_stats, "time": datetime.now().isoformat(), "feed": td_status()}
    save_json(SYSTEM_FILE, system)
    # Admin-only alert (users never get it). Off switch: DATA_FEED_ALERTS=off. A per-minute limit clears by itself on the next run, so it is never
    # alerted; only a real outage / daily-limit problem is, and then once every 6 hours at most.
    _err = str(scan_stats.get("last_data_error") or "").lower()
    _self_heals = ("minute" in _err) and "daily" not in _err
    if os.getenv("DATA_FEED_ALERTS", "off").lower() == "on" and not _self_heals and scan_stats["analyzed"] and scan_stats["data_errors"] >= max(2, scan_stats["analyzed"] // 2):
        alert_admin("data_feed", f"⚠️ Agent 35 data feed problem: {scan_stats['data_errors']} of {scan_stats['analyzed']} symbols had no data this scan "
                    f"({scan_stats['last_data_error']}). Signals are paused for the affected pairs. Feed: {td_status()['calls_today']}/{td_status()['daily_limit']} credits used today.")
    # Remember, per user, why this scan did or did not send to them (shown on /system-check, so "user X got nothing" is answerable at a glance)
    try:
        sysd = load_json(SYSTEM_FILE, dict); us_scan = sysd.get("user_scan", {}); nowi = datetime.now().isoformat()
        for email in tg_users:
            rec = us_scan.get(email, {})
            mine = [x.split(" ", 1)[1] if " " in x else x for x in skipped if x.startswith(email)]
            if email in not_reached: mine = ["NOT REACHED: the scan hit its time limit before this user (starts with them next scan)"] + mine
            got = [x for x in sent if x.startswith(email + ":") and not any(w in x for w in ("heads-up", "daily market watch", "weekly summary", "period report"))]
            rec.update({"scan_at": nowi, "skips": mine[:4]})
            if got: rec["last_signal"] = nowi; rec["last_signal_pairs"] = [g.split(":", 1)[1] for g in got][:3]
            us_scan[email] = rec
        sysd["user_scan"] = us_scan; save_json(SYSTEM_FILE, sysd)
    except Exception as e: print(f"[USER SCAN NOTE] {e}", file=sys.stderr)
    return jsonify({"sent":sent,"skipped":skipped,"daily_counts":daily_counts,"daily_limit_per_user":MAX_SIGNALS_PER_DAY,"scan":scan_stats})


@app.after_request
def _cron_heartbeat(resp):
    """Remember when each /cron/ job last ran (only calls that carried the right secret), so the System Check page can
    show which cron-job.org jobs are alive, dead, or pointing at a wrong URL."""
    try:
        if request.path.startswith("/cron/") and request.args.get("secret") == os.getenv("CRON_SECRET") and os.getenv("CRON_SECRET"):
            system = load_json(SYSTEM_FILE, dict); runs = system.get("cron_runs", {})
            runs[request.path] = {"at": datetime.now().isoformat(), "status": resp.status_code}
            system["cron_runs"] = runs; save_json(SYSTEM_FILE, system)
    except Exception as e:
        print(f"[HEARTBEAT] {e}", file=sys.stderr)
    return resp

EXPECTED_CRONS = [("/cron/scan", 30, "finds signals"), ("/cron/track-check", 5, "detects TP / SL hits"),
                  ("/cron/news-check", 10, "news alerts + digests"), ("/cron/check-expiry", 60, "clears stale trades"),
                  ("/cron/daily-reset", 1440, "resets daily counters"), ("/cron/a45-scan", 2, "Agent 45 scalp scan (run every minute)")]

@app.route("/system-check")
def system_check():
    """Admin-only: one page that says whether every part of the bot is alive and in sync, and what is blocking signals."""
    if session.get("user") != "admin@agent35.com": return redirect("/login")
    now = datetime.now(); system = load_json(SYSTEM_FILE, dict); issues = []; rows = []
    def row(name, ok, detail):
        rows.append(f"<tr><td>{'🟢' if ok is True else ('🟡' if ok is None else '🔴')}</td><td><b>{_esc(name)}</b></td><td>{detail}</td></tr>")
    # --- environment ---
    if ENGINE_OUTDATED:
        row("Engine file", False, "smc_trading_engine_v24.py on the server is OLDER than app.py - the data-credit guard is missing, so credits run out and signals stop. Upload BOTH files and redeploy.")
        issues.append("The engine file on the server is outdated (missing the Twelve Data credit guard). Deploy smc_trading_engine_v24.py together with app.py.")
    row("Supabase storage", supabase is not None, "active - data survives redeploys" if supabase else "NOT active - data is wiped on every redeploy")
    if not supabase: issues.append("Supabase is not active: users, trades and settings are lost on redeploy.")
    row("Smooth mode + pair learning files", (tm is not None and pl is not None), "trade_mgmt.py and pair_learning.py loaded" if (tm is not None and pl is not None) else "MISSING - upload trade_mgmt.py and pair_learning.py next to app.py (Smooth mode / pair learning are disabled until then)")
    if pl is not None:
        _ll = system.get("last_learning") or {}
        row("Pair learning", None if LEARNING_ON else False, (f"on ({'blocking' if LEARNING_BLOCKS else 'TEST PERIOD - nothing blocked, everything tracked'}) - {len(load_json(SHADOW_FILE, dict))} paper trades open, last pass {_esc(str(_ll.get('at',''))[:19]) or 'not yet'} (settled {_ll.get('settled',0)}, new {_ll.get('opened',0)}). <a href='/pair-learning' style='color:#3b82f6'>per-pair record</a>") if LEARNING_ON else "switched OFF (PAIR_LEARNING=off)")
    row("Telegram bot token", bool(os.getenv("TELEGRAM_BOT_TOKEN")), "set" if os.getenv("TELEGRAM_BOT_TOKEN") else "missing")
    row("Cron secret", bool(os.getenv("CRON_SECRET")), "set" if os.getenv("CRON_SECRET") else "missing - every cron job is rejected")
    # --- data feed ---
    fd = td_status(); pct = round(100 * fd["calls_today"] / max(1, fd["daily_limit"]))
    feed_ok = not fd["paused"] and fd["calls_today"] < fd["daily_limit"] * 0.9
    row("Twelve Data feed (this server's own count)", feed_ok, f"{fd['calls_today']}/{fd['daily_limit']} credits used today UTC ({pct}%), {fd['keys']} key(s), quota hits today {fd['quota_hits_today']}, errors {fd['errors_today']}" + (f"<br>PAUSED: {_esc(fd['paused_reason'])} - {_esc(str(fd['last_error'])[:160])}" if fd["paused"] else "") + (f"<br>last error: {_esc(str(fd['last_error'])[:160])}" if fd["last_error"] and not fd["paused"] else ""))
    if not feed_ok: issues.append("The Twelve Data credits are (nearly) used up or the feed is paused - the bot goes silent until 00:00 UTC (02:00 SAST) when credits reset. That matches signals only appearing around 2-3am.")
    if request.args.get("probe") and eng.KEYS:
        try:
            u = requests.get("https://api.twelvedata.com/api_usage", params={"apikey": eng.KEYS[0]}, timeout=12).json()
            used = u.get("current_usage", u.get("daily_usage")); lim = u.get("plan_limit", u.get("plan_daily_limit"))
            bad = isinstance(used, (int, float)) and isinstance(lim, (int, float)) and used >= lim * 0.9
            row("Twelve Data (their own counter)", not bad, f"used {used} of {lim} {'(credits include any other tool/backtest using the same key)' if used is not None else _esc(str(u)[:200])}")
            if bad: issues.append("Twelve Data says the key is at/near its limit - something else may be using the same key too.")
        except Exception as e:
            row("Twelve Data (their own counter)", None, f"probe failed: {_esc(str(e)[:120])}")
    else:
        row("Twelve Data (their own counter)", None, "<a href='/system-check?probe=1' style='color:#3b82f6'>run the free usage probe</a> (does not cost credits)")
    # --- cron jobs ---
    runs = system.get("cron_runs", {})
    for path, mins, what in EXPECTED_CRONS:
        r = runs.get(path); last = _safe_dt(r["at"]) if r else None
        if not last: row(f"cron {path}", False, f"NEVER seen ({what}) - check the cron-job.org URL: it must be https://YOUR-APP.onrender.com{path}?secret=..."); issues.append(f"{path} has never run - {what} is not working."); continue
        age = (now - last).total_seconds() / 60; ok = age <= mins * 3 + 5 and r.get("status") == 200
        row(f"cron {path}", ok, f"last ran {int(age)} min ago, HTTP {r.get('status')} (expected every ~{mins} min) - {what}")
        if not ok: issues.append(f"{path} is stale or failing (last {int(age)} min ago, HTTP {r.get('status')}).")
    # --- last scan ---
    st = system.get("last_scan_stats") or {}
    if st:
        ok = st.get("data_errors", 0) < max(2, st.get("analyzed", 0) // 2)
        row("Last scan", ok, f"{_esc(str(st.get('time',''))[:19])}: analysed {st.get('analyzed')}, no-data {st.get('data_errors')}" + (f" ({_esc(', '.join(st.get('deferred', [])[:8]))})" if st.get("deferred") else "") + (f"<br>{_esc(str(st.get('last_data_error'))[:160])}" if st.get("last_data_error") else ""))
    else:
        row("Last scan", None, "no scan recorded yet since the last deploy")
    if system.get("last_scan_seconds") is not None: row("Last scan duration", system["last_scan_seconds"] < 100, f"{system['last_scan_seconds']}s (the scan stops itself at 100s; the server kills requests at 120s)")
    la = system.get("last_analysis") or {}
    if la:
        lines = "<br>".join(f"<b>{_esc(k)}</b> ({_esc(str(v.get('at',''))[11:16])}): {_esc(str(v.get('reason',''))[:230])}" for k, v in sorted(la.items()))
        row("Why each pair has / has no signal (last scan)", None, lines)
    # --- news ---
    try:
        cs = nc.status_summary(); row("News calendar", bool(cs.get("event_count")), f"{cs.get('event_count')} events, source {_esc(str(cs.get('source')))}" + (f"<br>{_esc(str(cs.get('last_error'))[:160])}" if cs.get("error") else ""))
    except Exception as e: row("News calendar", None, _esc(str(e)[:120]))
    # --- engine ---
    row("Engine thresholds", True, f"regular and scalp both need {REGULAR_MIN_SCORE}/10; pullback trades are OFF by default (opt-in, proven pairs only); max risk {MAX_RISK_PERCENT:g}%")
    # --- users ---
    tg = load_json(TG_FILE, dict); tracked = load_json(TRACK_FILE, dict); pending = load_json(PENDING_FILE, dict); urows = []
    for email, d in tg.items():
        us = get_user_settings(email); tr = [(i, v) for i, v in tracked.items() if v.get("email") == email]; pe = [v for v in pending.values() if v.get("email") == email]
        cnt = get_daily_signal_count(email); blockers = []
        if not d.get("chat_id"): blockers.append("no Telegram chat linked")
        if len(tr) >= MAX_TRACKED: blockers.append(f"AT TRACKING LIMIT {len(tr)}/{MAX_TRACKED} - no new signals until a trade closes")
        if cnt >= MAX_SIGNALS_PER_DAY: blockers.append("daily signal cap reached")
        pz, pwhy = protection_status(email)
        if pz: blockers.append("protection pause: " + pwhy)
        old = [v for _, v in tr if (_safe_dt(v.get("time", "")) and (now - _safe_dt(v["time"])).total_seconds() > TRADE_EXPIRY_HOURS.get(v.get("mode", "regular"), 168) * 3600)]
        if old: blockers.append(f"{len(old)} tracked trade(s) older than the expiry (run /cron/check-expiry)")
        if blockers: issues.append(f"{_mask_email(email)}: " + "; ".join(blockers))
        trs = "<br>".join(f"{_esc(v.get('symbol',''))} {_esc(str(v.get('bias',''))[:4])} since {_esc(str(v.get('time',''))[5:16])}" for _, v in tr) or "-"
        _us = (load_json(SYSTEM_FILE, dict).get("user_scan") or {}).get(email, {})
        _sess = "" if user_session_open(us) else "sessions closed right now; "
        trs += f"<br><span style='color:#94a3b8'>{_sess}last signal sent: {_esc(str(_us.get('last_signal') or 'never since tracking began')[:16])}<br>last scan said: {_esc('; '.join(_us.get('skips') or ['nothing blocked'])[:260])}</span>"
        if not _us.get("last_signal"): blockers.append("has not been sent a signal since this tracking began - see the 'last scan said' note")
        urows.append(f"<tr><td>{'🟢' if not blockers else '🔴'}</td><td>{_esc(_mask_email(email))}</td><td>{us.get('trading_mode')} · {len(us.get('symbols', []))} pairs · pullback {'on' if us.get('pullback_trades', False) else 'off'} · news-avoid {'off' if us.get('trade_news', True) else 'on'}</td><td>tracked {len(tr)}/{MAX_TRACKED}, pending {len(pe)}, today {cnt}/{MAX_SIGNALS_PER_DAY}<br>{trs}</td><td>{_esc('; '.join(blockers)) or 'ok'}</td></tr>")
    verdict = ("<div style='background:rgba(239,68,68,.12);border:1px solid #ef4444;border-radius:12px;padding:14px;margin-bottom:14px'><b>Problems found:</b><ul style='margin:8px 0 0 18px'>" + "".join(f"<li>{_esc(i)}</li>" for i in issues) + "</ul></div>") if issues else "<div style='background:rgba(16,185,129,.12);border:1px solid #10b981;border-radius:12px;padding:14px;margin-bottom:14px'><b>Everything checked is healthy.</b> If signals are still quiet, the market has no setup that passes the checklist.</div>"
    body = f"""<div style='max-width:1000px;margin:24px auto;padding:0 12px'><h2 style='margin:0 0 4px'>System check</h2><p style='color:#94a3b8;font-size:12px;margin:0 0 14px'>{now.strftime('%Y-%m-%d %H:%M:%S')} server time</p>{verdict}
<div class='card' style='overflow-x:auto'><table style='width:100%;font-size:13px;border-collapse:collapse'>{''.join(rows)}</table></div>
<h3 style='margin:18px 0 8px'>Users</h3><div class='card' style='overflow-x:auto'><table style='width:100%;font-size:12px;border-collapse:collapse'><tr><td></td><td><b>User</b></td><td><b>Settings</b></td><td><b>Trades</b></td><td><b>Blockers</b></td></tr>{''.join(urows) or '<tr><td>No linked users</td></tr>'}</table></div></div>"""
    return pro_layout(body, "Admin", is_admin=True)

@app.route("/health")
def health():
    tracked=load_json(TRACK_FILE, dict)
    # FIXED: "threshold" used to be a hardcoded 5, left over from before
    # min_score was lowered to 2 — a stale value in a health/status endpoint
    # is exactly the kind of drift that makes a running system misleading
    # to debug. Now reads the real live value straight from the engine's
    # own confluence config instead of a second, hand-maintained number.
    system = load_json(SYSTEM_FILE, dict)
    return jsonify({"ok":True,"last_scan":system.get("last_scan"),"total_scans":system.get("total_scans",0),"calendar":nc.status_summary(),"cron_secret_set":bool(os.getenv("CRON_SECRET")),"telegram_token_set":bool(os.getenv("TELEGRAM_BOT_TOKEN")),"twelve_data_keys":len(eng.KEYS),"version":"V24 - per-user signal delivery & tracking","symbols_available":len(ALL_SYMBOLS),"symbols_watched":watched_symbols_summary(),"tracked_total_all_users":len(tracked),"per_user_limit":MAX_TRACKED,"data_feed":td_status(),"last_scan_stats":system.get("last_scan_stats"),"last_track_check":system.get("last_track_check"),"min_score":eng.DEFAULT_WEIGHTS.get("min_score"),"max_opposing":eng.DEFAULT_WEIGHTS.get("max_opposing"),"modes":["regular"]})

@app.route("/debug-signal")
def debug_signal():
    """Diagnostic view: shows the full score breakdown for one symbol so you
    can see exactly which confluence factors are present/missing, instead of
    only seeing the final score/reason. Use ?symbol=EURUSD&mode=regular"""
    if not session.get("user"): return redirect("/login")
    email=session.get("user"); is_admin=email=="admin@agent35.com"
    sym = request.args.get("symbol", "EURUSD").upper()
    mode_override = request.args.get("mode")
    user_set = get_user_settings(email)
    if mode_override in ("regular", "scalp"):
        user_set = dict(user_set); user_set["trading_mode"] = mode_override
    try:
        r = eng.full_multi_tf_analysis(sym, user_set)  # bypass cache for a live read
    except Exception as e:
        r = {"error": str(e)}
    details = r.get("details", {})
    votes = details.get("votes", {})
    notes = details.get("notes", {})
    errors = details.get("strategy_errors", {})

    top_skip = {"details", "votes", "notes", "strategy_errors"}
    rows = "".join([f"<tr><td style='color:#94a3b8'>{k}</td><td style='font-weight:700'>{v}</td></tr>" for k,v in r.items() if k not in top_skip])

    strat_rows = ""
    for name, vote in votes.items():
        color = "#10b981" if vote == "BULLISH" else "#ef4444" if vote == "BEARISH" else "#64748b"
        label = vote or "—"
        note = notes.get(name, "")
        strat_rows += f"<tr><td style='font-weight:700'>{name}</td><td style='color:{color};font-weight:700'>{label}</td><td style='color:#94a3b8;font-size:11px'>{note}</td></tr>"

    error_html = ""
    if errors:
        err_rows = "".join([f"<tr><td style='font-weight:700;color:#ef4444'>{name}</td><td style='color:#fca5a5'>{err}</td></tr>" for name,err in errors.items()])
        error_html = f"""<div class='table-card' style='margin-top:12px;border:1px solid #ef444455'>
<h3 style='font-size:13px;margin:0 0 10px;color:#ef4444'>⚠️ Strategy Errors (these strategies could NOT vote due to a crash, not just a missed setup)</h3>
<table><tr><th>Strategy</th><th>Error</th></tr>{err_rows}</table></div>"""

    other_details = "".join([f"<tr><td style='color:#94a3b8'>{k}</td><td style='font-weight:700'>{v}</td></tr>" for k,v in details.items() if k not in ("votes","notes","strategy_errors")])

    content=f"""<div style='max-width:900px;margin:0 auto;padding:14px'>
<h1 style='font-size:18px;font-weight:900'>Signal Debug - {sym}</h1>
<p style='color:#64748b;font-size:12px'>Live (uncached) analysis. Change symbol/mode via ?symbol=XXX&mode=regular|scalp</p>
<div class='table-card'><h3 style='font-size:13px;margin:0 0 10px'>Top-Level Result</h3><table>{rows}</table></div>
<div class='table-card' style='margin-top:12px'><h3 style='font-size:13px;margin:0 0 10px'>Per-Strategy Votes ({sum(1 for v in votes.values() if v)}/{len(votes)} voted)</h3><table><tr><th>Strategy</th><th>Vote</th><th>Note</th></tr>{strat_rows}</table></div>
{error_html}
<div class='table-card' style='margin-top:12px'><h3 style='font-size:13px;margin:0 0 10px'>Other Details</h3><table>{other_details if other_details else "<tr><td colspan=2>None</td></tr>"}</table></div>
</div>"""
    return pro_layout(content, "All Signals", is_admin=is_admin)

@app.route("/backup-now")
def backup_now():
    if not session.get("user"): return redirect("/login")
    save_json(SYSTEM_FILE, load_json(SYSTEM_FILE, dict))
    return redirect("/dashboard")

@app.route("/master")
def master_redirect():
    return redirect("/creator") if session.get("user")=="admin@agent35.com" else redirect("/login")

# ================= AGENT 45 (scalping mode - same site, separate account settings; shares only the Telegram link) =================
try:
    import agent45 as a45
    def _a45_send(chat_id, text, markup=None):
        pl = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if markup: pl["reply_markup"] = markup
        return bool(telegram_post("sendMessage", pl).get("ok"))
    a45.configure(ALL_SYMBOLS, eng.get_values, eng.est_spread, eng.td_budget_status)      # same pairs and same Twelve Data feed as Agent 35
    _a45_ctx = a45.Ctx(load_json, save_json, _a45_send, BASE_DIR, TG_FILE)
    a45.register(app, _a45_ctx, pro_layout, alert, lambda: request.args.get("secret") == os.getenv("CRON_SECRET"), lambda: bool(session.get("user")))
except Exception as _e:
    a45 = None; print(f"[STARTUP] agent45.py not loaded - Agent 45 mode disabled: {_e}", file=sys.stderr)

# ================= AUTO-TRADE (demo-first MT5 auto-execution via MetaApi; see autotrade.py) =================
try:
    import autotrade as at
    def _at_notify(email, text):
        cid = get_user_chat_id(email)
        if cid: telegram_post("sendMessage", {"chat_id": cid, "text": text}, timeout=5)
    _at_ctx = at.Ctx(load_json, save_json, BASE_DIR, _at_notify)
    at.register(app, _at_ctx, pro_layout, lambda: request.args.get("secret") == os.getenv("CRON_SECRET"))
    AUTOTRADE_HOOK = lambda email, src, sid, sym, side, entry, sl, tp, lot, wave: at.on_signal(_at_ctx, email, src, sid, sym, side, entry, sl, tp, lot, wave)
    if a45 is not None: a45.SIGNAL_HOOK = lambda email, sid, sym, side, entry, sl, tp, wave: AUTOTRADE_HOOK(email, "A45", sid, sym, side, entry, sl, tp, None, wave)
except Exception as _e:
    print(f"[STARTUP] autotrade.py not loaded - Auto-Trade disabled: {_e}", file=sys.stderr)

if __name__=="__main__":
    app.run(host="0.0.0.0", port=10000)
