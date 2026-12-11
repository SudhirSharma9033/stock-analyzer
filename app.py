"""Live stock analysis server: proxies Yahoo Finance data (no API key needed)."""
import time
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor
import requests
import fivepaisa
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder="static", static_url_path="")
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
HOSTS = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
_cache = {}

def yget(path, params, ttl=3):
    key = (path, tuple(sorted(params.items())))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    if path.startswith("/v8/finance/chart/"):  # Indian symbols: use 5paisa when logged in, else fall through to Yahoo
        from urllib.parse import unquote
        d = fivepaisa.yahoo_chart(unquote(path.rsplit("/", 1)[1]), params)
        if d:
            _cache[key] = (time.time(), d)
            return d
    last = None
    for h in HOSTS:
        try:
            r = S.get(f"https://{h}{path}", params=params, timeout=10)
            r.raise_for_status()
            data = r.json()
            _cache[key] = (time.time(), data)
            return data
        except Exception as e:
            last = e
    raise last

def parse_chart(sym, interval, rng):
    d = yget(f"/v8/finance/chart/{quote(sym)}", {"interval": interval, "range": rng,
             "includePrePost": "false"}, ttl=2)
    res = d["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = []
    for i, t in enumerate(res.get("timestamp") or []):
        o, h, l, c, v = (q[k][i] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        bars.append({"time": t, "open": o, "high": h, "low": l, "close": c, "volume": v or 0})
    return res["meta"], bars

def is_in(sym):
    sym = (sym or "").upper()
    return sym.endswith((".NS", ".BO")) or sym.startswith(("^NSE", "^BSE", "^CNX", "^INDIA"))

@app.before_request
def india_only():
    if request.path in ("/api/chart", "/api/news", "/api/analysis", "/api/optionchain", "/api/valuation"):
        syms = request.args.get("symbol") or request.args.get("symbols") or ""
        if syms and not all(is_in(x) for x in syms.split(",") if x.strip()):
            return jsonify(error="Only Indian (NSE/BSE) stocks are supported, e.g. RELIANCE.NS, TCS.NS, ^NSEI"), 400
    elif request.path == "/api/quotes":
        if request.args.get("symbols") and not all(is_in(x) for x in request.args["symbols"].split(",") if x.strip()):
            return jsonify(error="Only Indian (NSE/BSE) stocks are supported"), 400

@app.route("/")
def index():
    return send_from_directory("static", "index.html")

@app.route("/api/chart")
def chart():
    sym = request.args.get("symbol", "RELIANCE.NS").upper()
    try:
        meta, bars = parse_chart(sym, request.args.get("interval", "5m"), request.args.get("range", "5d"))
    except Exception as e:
        return jsonify(error=str(e)), 502
    return jsonify(meta={k: meta.get(k) for k in (
        "symbol", "longName", "shortName", "currency", "exchangeName", "regularMarketPrice",
        "chartPreviousClose", "previousClose", "regularMarketDayHigh", "regularMarketDayLow",
        "regularMarketVolume", "fiftyTwoWeekHigh", "fiftyTwoWeekLow", "gmtoffset", "dataSource")}, bars=bars)

@app.route("/api/quotes")
def quotes():
    syms = [s.strip().upper() for s in request.args.get("symbols", "").split(",") if s.strip()][:40]
    def one(s):
        try:
            m, bars = parse_chart(s, "5m", "1d")
            prev = m.get("chartPreviousClose") or m.get("previousClose")
            p = m.get("regularMarketPrice")
            return {"symbol": s, "price": p, "prev": prev,
                    "change": p - prev if p and prev else None,
                    "pct": (p - prev) / prev * 100 if p and prev else None,
                    "spark": [b["close"] for b in bars][-60:]}
        except Exception:
            return {"symbol": s, "error": True}
    with ThreadPoolExecutor(8) as ex:
        return jsonify(list(ex.map(one, syms)))

@app.route("/api/search")
def search():
    q = request.args.get("q", "")
    try:
        d = yget("/v1/finance/search", {"q": q, "quotesCount": 25, "newsCount": 0}, ttl=30)
    except Exception as e:
        return jsonify(error=str(e)), 502
    return jsonify([{"symbol": x["symbol"], "name": x.get("shortname") or x.get("longname", ""),
                     "exch": x.get("exchDisp", "")} for x in d.get("quotes", []) if x.get("symbol") and is_in(x["symbol"])][:8])

@app.route("/api/news")
def news():
    sym = request.args.get("symbol", "RELIANCE.NS")
    try:
        d = yget("/v1/finance/search", {"q": sym, "quotesCount": 0, "newsCount": 10}, ttl=60)
    except Exception as e:
        return jsonify(error=str(e)), 502
    return jsonify([{"title": n["title"], "publisher": n.get("publisher"), "link": n["link"],
                     "time": n.get("providerPublishTime")} for n in d.get("news", [])])


US = {}  # US/crypto lists removed: this app is India-only
# Official NSE constituent lists (fetched live): display name -> file slug
INDIA = {
 "NIFTY 50": "nifty50", "NIFTY NEXT 50": "niftynext50", "NIFTY 100": "nifty100", "NIFTY 200": "nifty200",
 "NIFTY MIDCAP 100": "niftymidcap100", "NIFTY MIDCAP 150": "niftymidcap150", "NIFTY SMALLCAP 100": "niftysmallcap100",
 "NIFTY SMALLCAP 250": "niftysmallcap250", "NIFTY LARGEMIDCAP 250": "niftylargemidcap250", "NIFTY MIDSMALLCAP 400": "niftymidsmallcap400",
 "NIFTY 500": "nifty500", "NIFTY BANK": "niftybank", "NIFTY PSU BANK": "niftypsubank", "NIFTY FINANCIAL SERVICES": "niftyfinance",
 "NIFTY IT": "niftyit", "NIFTY PHARMA": "niftypharma", "NIFTY HEALTHCARE": "niftyhealthcare", "NIFTY AUTO": "niftyauto",
 "NIFTY FMCG": "niftyfmcg", "NIFTY METAL": "niftymetal", "NIFTY ENERGY": "niftyenergy", "NIFTY OIL & GAS": "niftyoilgas",
 "NIFTY REALTY": "niftyrealty", "NIFTY MEDIA": "niftymedia", "NIFTY CONSUMER DURABLES": "niftyconsumerdurables",
 "NIFTY COMMODITIES": "niftycommodities", "NIFTY CONSUMPTION": "niftyconsumption", "NIFTY MNC": "niftymnc", "NIFTY PSE": "niftypse",
}
PERIODS = {"1D": 1, "1W": 5, "1M": 21, "3M": 63, "6M": 126, "1Y": 252}
_lists, _ranks = {}, {}

def india_members(name):
    hit = _lists.get(name)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    try:
        r = S.get(f"https://nsearchives.nseindia.com/content/indices/ind_{INDIA[name]}list.csv", timeout=15)
        r.raise_for_status()
        import csv, io
        rows = [(x["Symbol"].strip() + ".NS", x["Company Name"].strip(), x.get("Industry", "").strip())
                for x in csv.DictReader(io.StringIO(r.text)) if x.get("Symbol")]
    except Exception:  # NSE blocks some cloud IPs: fall back to the bundled snapshot
        import json, os
        snap = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "nse_lists.json"), encoding="utf8"))
        rows = [tuple(x) for x in snap[name]]
    _lists[name] = (time.time(), rows)
    return rows

@app.route("/api/indices")
def indices():
    return jsonify({"India (NSE)": list(INDIA)})

@app.route("/api/index")
def index_rank():
    name = request.args.get("name", "NIFTY 50")
    if name in _ranks and time.time() - _ranks[name][0] < 300 and not request.args.get("fresh"):
        return jsonify(_ranks[name][1])
    try:
        if name in INDIA:
            members = india_members(name)
        elif name in US:
            members = [(t, t, "") for t in US[name]]
        else:
            return jsonify(error="unknown index"), 404
    except Exception as e:
        return jsonify(error="could not load constituents: %s" % e), 502
    def one(m):
        sym, nm, ind = m
        try:
            d = yget(f"/v8/finance/chart/{quote(sym)}", {"interval": "1d", "range": "1y"}, ttl=120)
            res = d["chart"]["result"][0]
            c = [x for x in res["indicators"]["quote"][0]["close"] if x is not None]
            price = res["meta"].get("regularMarketPrice") or c[-1]
            c[-1] = price
            rois = {}
            for k, n in PERIODS.items():
                if k == "1D":
                    base = res["meta"].get("chartPreviousClose") or (c[-2] if len(c) > 1 else None)
                elif k == "1Y":
                    base = c[0]
                else:
                    base = c[-1 - n] if len(c) > n else None
                rois[k] = (price - base) / base * 100 if base else None
            return {"symbol": sym, "name": nm, "industry": ind, "price": price, "rois": rois}
        except Exception:
            return None
    with ThreadPoolExecutor(24) as ex:
        out = [r for r in ex.map(one, members) if r]
    _ranks[name] = (time.time(), {"items": out, "total": len(members)})
    return jsonify(_ranks[name][1])


def members_of(name):
    if name in INDIA: return india_members(name)
    if name in US: return [(t, t, "") for t in US[name]]
    raise KeyError(name)

_scans = {}
@app.route("/api/scan")
def scan():
    """Rank stocks by how likely/capable they are of a ~5% single-day move (heuristic, not a prediction)."""
    name = request.args.get("name", "NIFTY 200")
    if name in _scans and time.time() - _scans[name][0] < 300 and not request.args.get("fresh"):
        return jsonify(_scans[name][1])
    try:
        members = members_of(name)
    except Exception as e:
        return jsonify(error=str(e)), 502
    def one(m):
        sym, nm, ind = m
        try:
            d = yget(f"/v8/finance/chart/{quote(sym)}", {"interval": "1d", "range": "6mo"}, ttl=120)
            res = d["chart"]["result"][0]; q = res["indicators"]["quote"][0]
            rows = [(q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i] or 0)
                    for i in range(len(q["close"])) if None not in (q["open"][i], q["high"][i], q["low"][i], q["close"][i])]
            if len(rows) < 40: return None
            O, H, L, C, V = map(list, zip(*rows))
            price = res["meta"].get("regularMarketPrice") or C[-1]; C[-1] = price
            tr = [max(H[i]-L[i], abs(H[i]-C[i-1]), abs(L[i]-C[i-1])) for i in range(1, len(C))]
            atrp = sum(tr[-14:]) / 14 / price * 100
            last60 = range(len(C) - 60, len(C))
            hit5 = sum(1 for i in last60 if i > 0 and (H[i] / C[i-1] - 1) >= .05) / 60 * 100
            up5 = sum(1 for i in last60 if i > 0 and (C[i] / C[i-1] - 1) >= .05) / 60 * 100
            avgv = sum(V[-21:-1]) / 20 or 1
            volx = V[-1] / avgv
            sma20 = sum(C[-20:]) / 20
            gains = [max(C[i]-C[i-1], 0) for i in range(len(C)-14, len(C))]
            losses = [max(C[i-1]-C[i], 0) for i in range(len(C)-14, len(C))]
            ag, al = sum(gains)/14, sum(losses)/14
            rsi = 100 - 100 / (1 + ag / (al or 1e-9))
            hi20 = max(H[-20:]); near = (hi20 - price) / hi20 * 100
            today = (price / C[-2] - 1) * 100
            tags, sc = [], 0
            sc += min(hit5 * 4, 30)
            sc += min(atrp * 6, 25)
            sc += min(volx * 8, 20)
            if price > sma20: sc += 8; tags.append("Above SMA20")
            if 50 <= rsi <= 70: sc += 10; tags.append("Strong momentum")
            elif rsi > 78: sc -= 8; tags.append("Overbought")
            elif rsi < 30: sc += 4; tags.append("Oversold bounce?")
            if near <= 2: sc += 7; tags.append("Near 20d high")
            if volx >= 1.5: tags.append("Volume surge")
            if atrp >= 3: tags.append("High volatility")
            if today >= 4.5: tags.append("Already moved"); sc -= 10
            a = atrp / 100 * price
            return {"symbol": sym, "name": nm, "price": price, "today": today, "atrp": atrp, "hit5": hit5, "up5": up5,
                    "volx": volx, "rsi": rsi, "score": max(0, min(100, sc)), "tags": tags,
                    "entry": price, "target": price * 1.05, "stop": price - min(a * 0.8, price * .03)}
        except Exception:
            return None
    with ThreadPoolExecutor(24) as ex:
        out = [r for r in ex.map(one, members) if r]
    out.sort(key=lambda x: -x["score"])
    _scans[name] = (time.time(), {"items": out, "total": len(members)})
    return jsonify(_scans[name][1])

import auth
auth.register(app)
fivepaisa.register(app)
import analysis, orderflow
orderflow.register(app, yget, lambda n: members_of(n))
analysis.register(app, yget, S)

if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 8050)); host = os.environ.get("HOST", "127.0.0.1")
    print(f"Open http://{host}:{port}")
    app.run(host=host, port=port, threaded=True)
