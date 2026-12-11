"""5paisa data source for Indian (NSE) symbols. Falls back to Yahoo whenever 5paisa is not logged in or fails.

Credentials come from environment variables / the local .env file (never committed):
  FIVEPAISA_APP_NAME, _APP_SOURCE, _USER_ID, _PASSWORD, _USER_KEY, _ENCRYPTION_KEY, _CLIENT_CODE, _PIN
The session needs a TOTP code (authenticator app) once per session: an admin enters it through the app
(top bar button) or POST /api/5paisa/login {"totp": "123456"}.
"""
import base64, json, os, threading, time
from datetime import datetime, timedelta
from flask import jsonify, request

BASE = os.environ.get("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE, ".5paisa_token")
IST = 19800  # seconds
INDEX_CODES = {"^NSEI": ("NIFTY 50", 999920000), "^NSEBANK": ("NIFTY BANK", 999920005)}
_INTERVALS = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "60m": "60m", "1h": "60m", "1d": "1d"}
_RANGE_DAYS = {"1d": 5, "5d": 7, "1mo": 31, "3mo": 93, "6mo": 184, "1y": 367, "2y": 735, "5y": 1830, "10y": 3660, "max": 3660}

_lock = threading.Lock()
_state = {"client": None, "exp": 0, "error": None, "fails": 0, "pause_until": 0, "since": None}
_codes = {}           # symbol -> scrip code
_feed_cache = {}      # symbol -> (time, quote)
_last_call = [0.0]

def _env():
    e = {}
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(p):
        for l in open(p, encoding="utf8"):
            l = l.strip()
            if l.startswith("FIVEPAISA_") and "=" in l:
                k, _, v = l.partition("="); e[k] = v.strip()
    for k, v in os.environ.items():
        if k.startswith("FIVEPAISA_"): e[k] = v
    return e

def configured():
    e = _env()
    return all(e.get("FIVEPAISA_" + k) for k in ("APP_NAME", "APP_SOURCE", "USER_ID", "PASSWORD", "USER_KEY", "ENCRYPTION_KEY", "CLIENT_CODE", "PIN"))

def _new_client():
    from py5paisa import FivePaisaClient
    e = _env()
    return FivePaisaClient(cred={"APP_NAME": e["FIVEPAISA_APP_NAME"], "APP_SOURCE": e["FIVEPAISA_APP_SOURCE"],
        "USER_ID": e["FIVEPAISA_USER_ID"], "PASSWORD": e["FIVEPAISA_PASSWORD"],
        "USER_KEY": e["FIVEPAISA_USER_KEY"], "ENCRYPTION_KEY": e["FIVEPAISA_ENCRYPTION_KEY"]}), e

def _jwt_exp(tok):
    try:
        p = tok.split(".")[1]; p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp", 0))
    except Exception:
        return 0

def active():
    return bool(_state["client"]) and time.time() < _state["exp"] - 60 and time.time() >= _state["pause_until"]

def login(totp):
    if not configured():
        return False, "5paisa credentials are not configured on this server"
    with _lock:
        try:
            c, e = _new_client()
            c.get_totp_session(e["FIVEPAISA_CLIENT_CODE"], str(totp).strip(), e["FIVEPAISA_PIN"])
            tok = getattr(c, "access_token", None)
            if not tok:
                _state["error"] = "Login failed: wrong or expired TOTP code, PIN, or 2FA not enabled"
                return False, _state["error"]
            _state.update(client=c, exp=_jwt_exp(tok) or time.time() + 6 * 3600, error=None, fails=0, pause_until=0, since=time.time())
            try: open(TOKEN_FILE, "w").write(tok)
            except Exception: pass
            return True, None
        except Exception as ex:
            _state["error"] = "Login error: %s" % ex
            return False, _state["error"]

def restore():
    """Reuse a saved token after a local restart (if still valid)."""
    try:
        if not (configured() and os.path.exists(TOKEN_FILE)): return
        tok = open(TOKEN_FILE).read().strip(); exp = _jwt_exp(tok)
        if exp > time.time() + 120:
            c, e = _new_client(); c.set_access_token(tok, e["FIVEPAISA_CLIENT_CODE"])
            _state.update(client=c, exp=exp, error=None, since=time.time())
    except Exception as ex:
        _state["error"] = "restore failed: %s" % ex

def _throttle():
    with _lock:
        w = _last_call[0] + 0.12 - time.time()
        if w > 0: time.sleep(w)
        _last_call[0] = time.time()

def _fail(msg):
    _state["fails"] += 1; _state["error"] = msg
    if _state["fails"] >= 8:  # circuit breaker: let Yahoo carry on for a minute
        _state["pause_until"] = time.time() + 60; _state["fails"] = 0

def feed(sym):
    """Live quote dict from 5paisa for an NSE symbol (RELIANCE), cached 3 s."""
    hit = _feed_cache.get(sym)
    if hit and time.time() - hit[0] < 3: return hit[1]
    _throttle()
    r = _state["client"].fetch_market_feed([{"Exch": "N", "ExchType": "C", "Symbol": sym}])
    d = (r or {}).get("Data") or []
    if not d: return None
    _feed_cache[sym] = (time.time(), d[0]); _codes.setdefault(sym, d[0].get("Token"))
    return d[0]

def _code(sym):
    if sym in _codes and _codes[sym]: return _codes[sym]
    q = feed(sym)
    return q and q.get("Token")

def yahoo_chart(ysym, params):
    """Build a Yahoo-v8-shaped chart response from 5paisa. Returns None to let the caller use Yahoo."""
    try:
        ensure()
        if not active(): return None
        interval = _INTERVALS.get(params.get("interval", "1d"))
        if not interval: return None
        if ysym in INDEX_CODES: name, code = INDEX_CODES[ysym]; nse = None
        elif ysym.endswith(".NS") and ysym[:-3].replace("-", "").replace("&", "").isalnum(): nse = ysym[:-3]; name = nse; code = _code(nse)
        else: return None
        if not code: return None
        days = _RANGE_DAYS.get(params.get("range", "1y"), 367)
        today = datetime.utcnow() + timedelta(seconds=IST)
        _throttle()
        df = _state["client"].historical_data("N", "C", int(code), interval, (today - timedelta(days=days)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"))
        if df is None or isinstance(df, str) or getattr(df, "empty", True):
            _fail("no candles for %s" % ysym); return None
        rows = []
        for r in df.itertuples(index=False):
            try:
                t = int((datetime.strptime(str(r.Datetime)[:19].replace(" ", "T"), "%Y-%m-%dT%H:%M:%S") - datetime(1970, 1, 1)).total_seconds()) - IST
                rows.append((t, float(r.Open), float(r.High), float(r.Low), float(r.Close), float(r.Volume or 0)))
            except Exception:
                continue
        if not rows: return None
        if params.get("range") == "1d" and interval != "1d":
            last_day = datetime.utcfromtimestamp(rows[-1][0] + IST).date()
            rows = [x for x in rows if datetime.utcfromtimestamp(x[0] + IST).date() == last_day]
        closes = [x[4] for x in rows]; hi = [x[2] for x in rows]; lo = [x[3] for x in rows]
        meta = {"symbol": ysym, "longName": name, "shortName": name, "currency": "INR", "exchangeName": "NSE",
                "regularMarketPrice": closes[-1], "chartPreviousClose": closes[-2] if len(closes) > 1 else closes[-1],
                "previousClose": closes[-2] if len(closes) > 1 else closes[-1], "regularMarketDayHigh": hi[-1], "regularMarketDayLow": lo[-1],
                "regularMarketVolume": rows[-1][5], "fiftyTwoWeekHigh": max(hi), "fiftyTwoWeekLow": min(lo), "gmtoffset": IST, "dataSource": "5paisa"}
        if nse and interval != "1d":  # exact live price and previous close for the main chart / watchlist
            try:
                q = feed(nse)
                if q and q.get("LastRate"):
                    meta.update(regularMarketPrice=q["LastRate"], chartPreviousClose=q.get("PClose") or meta["chartPreviousClose"],
                                previousClose=q.get("PClose") or meta["previousClose"], regularMarketDayHigh=q.get("High") or hi[-1],
                                regularMarketDayLow=q.get("Low") or lo[-1], regularMarketVolume=q.get("TotalQty") or meta["regularMarketVolume"])
            except Exception:
                pass
        _state["fails"] = 0
        return {"chart": {"result": [{"meta": meta, "timestamp": [x[0] for x in rows], "indicators": {"quote": [{
            "open": [x[1] for x in rows], "high": [x[2] for x in rows], "low": [x[3] for x in rows],
            "close": [x[4] for x in rows], "volume": [x[5] for x in rows]}]}}], "error": None}}
    except Exception as ex:
        _fail("%s: %s" % (ysym, ex)); return None

OPT_NAMES = {"^NSEI": "NIFTY", "^NSEBANK": "BANKNIFTY"}

def option_symbol(ysym):
    if ysym in OPT_NAMES: return OPT_NAMES[ysym]
    if ysym.endswith(".NS"): return ysym[:-3]
    return None

def option_chain(ysym, want=None):
    """NSE option chain from 5paisa in a Yahoo-like shape: (spot, [expiry epoch s], chosen expiry, calls, puts). Raises ValueError with a user message."""
    import re
    ensure()
    if not active(): raise ValueError("5paisa is not logged in: an admin must click the 5paisa button and enter the TOTP")
    name = option_symbol(ysym)
    if not name: raise ValueError("Option chains need an NSE symbol (e.g. RELIANCE.NS, ^NSEI)")
    c = _state["client"]; _throttle()
    ex = c.get_expiry("N", name)
    exps = sorted(int(re.search(r"\d+", x["ExpiryDate"]).group()) // 1000 for x in (ex or {}).get("Expiry") or [])
    if not exps: raise ValueError("No listed options for %s on NSE" % name)
    spot = ((ex.get("lastrate") or [{}])[0]).get("LTP")
    if ysym in OPT_NAMES:
        q = (_state["client"].fetch_market_feed([{"Exch": "N", "ExchType": "C", "Symbol": "NIFTY" if ysym == "^NSEI" else "NIFTY BANK"}]) or {}).get("Data") or []
        spot = (q[0].get("LastRate") if q else None) or spot
    if not spot: raise ValueError("No spot price for %s" % name)
    pick = min(exps, key=lambda e: abs(e - want)) if want else exps[0]
    _throttle()
    r = c.get_option_chain("N", name, pick * 1000)
    calls, puts = [], []
    for o in (r or {}).get("Options") or []:
        row = {"strike": float(o["StrikeRate"]), "lastPrice": o.get("LastRate") or None, "bid": None, "ask": None,
               "openInterest": o.get("OpenInterest") or 0, "volume": o.get("Volume") or 0,
               "percentChange": ((o["LastRate"] / o["PreviousClose"] - 1) * 100) if o.get("LastRate") and o.get("PreviousClose") else None}
        row["inTheMoney"] = (row["strike"] < spot) if o.get("CPType") == "CE" else (row["strike"] > spot)
        (calls if o.get("CPType") == "CE" else puts).append(row)
    if not calls and not puts: raise ValueError("5paisa returned no option rows for %s" % name)
    return spot, exps, pick, calls, puts

def totp_now(secret):
    """RFC 6238 TOTP (stdlib only) so the server can log in by itself when FIVEPAISA_TOTP_SECRET is set."""
    import hmac, hashlib, struct
    sec = secret.replace(" ", "").upper()
    key = base64.b32decode(sec + "=" * (-len(sec) % 8))
    h = hmac.new(key, struct.pack(">Q", int(time.time() // 30)), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7fffffff) % 1000000)

_auto = {"last": 0}
def ensure():
    """Optional hands-free login: needs FIVEPAISA_TOTP_SECRET (the key shown next to the authenticator QR code)."""
    sec = _env().get("FIVEPAISA_TOTP_SECRET")
    if not sec or active() or not configured() or time.time() - _auto["last"] < 90: return
    _auto["last"] = time.time()
    try: login(totp_now(sec))
    except Exception as ex: _state["error"] = "auto-login failed: %s" % ex

def account_equity():
    """Best-effort account balance from 5paisa (None when the API returns nothing)."""
    try:
        m = _state["client"].margin()
        row = m[0] if isinstance(m, list) and m else (m if isinstance(m, dict) else {})
        for k in ("NetAvailableMargin", "AvailableMargin", "Ledger", "TotalBalance"):
            v = row.get(k) if isinstance(row, dict) else None
            if isinstance(v, (int, float)) and v > 0: return float(v)
    except Exception:
        pass
    return None

def register(app):
    from flask import session
    restore()
    def _loop():
        while True:
            try: ensure()
            except Exception: pass
            time.sleep(60)
    threading.Thread(target=_loop, daemon=True).start()

    @app.route("/api/5paisa/account")
    def fp_account():
        if not app.config.get("IS_ADMIN", lambda: False)(): return jsonify(error="Admin access required"), 403
        ensure()
        return jsonify(equity=account_equity() if active() else None)

    @app.route("/api/5paisa/status")
    def fp_status():
        ensure()
        left = max(0, int(_state["exp"] - time.time()))
        return jsonify(configured=configured(), active=active(), expires_in=left if _state["client"] else 0,
                       error=_state["error"], source="5paisa" if active() else "yahoo")

    @app.route("/api/5paisa/login", methods=["POST"])
    def fp_login():
        if not app.config.get("IS_ADMIN", lambda: False)():
            return jsonify(error="Admin access required"), 403
        totp = str((request.get_json(silent=True) or {}).get("totp", "")).strip()
        if not (totp.isdigit() and len(totp) == 6):
            return jsonify(error="Enter the current 6-digit TOTP code"), 400
        ok, err = login(totp)
        return (jsonify(ok=True), 200) if ok else (jsonify(error=err), 400)
