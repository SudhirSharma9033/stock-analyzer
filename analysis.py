"""Multi-factor stock analysis: chart, breakout, news sentiment, social, financials, global, domestic, company."""
import os, re, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from flask import jsonify, request

POS = set("""beat beats surge surges soar soars jump jumps rally rallies gain gains rise rises rose record growth profit profits upgrade upgraded upgrades
outperform bullish strong stronger boost boosts breakout expands expansion win wins wins approval approved buy dividend buyback raises raised high highs
positive optimistic recovery rebound climbs climb tops topped accelerates milestone partnership order orders""".split())
NEG = set("""miss misses fall falls fell drop drops plunge plunges slump slumps crash loss losses downgrade downgraded downgrades underperform bearish weak weaker
cut cuts cutting probe lawsuit fraud fine fined penalty sell selloff decline declines slows slowdown warning warns risk risks default debt layoffs
recall ban banned investigation resigns resign lower lowest negative pessimistic tumbles tumble slides slide concern concerns""".split())

def sma(a, n): return sum(a[-n:]) / n if len(a) >= n else None
def ema_series(a, n):
    k = 2 / (n + 1); out = []; p = None
    for v in a:
        p = v if p is None else v * k + p * (1 - k); out.append(p)
    return out
def rsi(c, n=14):
    g = l = 0
    for i in range(1, n + 1):
        d = c[i] - c[i-1]; g += max(d, 0); l += max(-d, 0)
    g /= n; l /= n
    for i in range(n + 1, len(c)):
        d = c[i] - c[i-1]; g = (g*(n-1) + max(d, 0)) / n; l = (l*(n-1) + max(-d, 0)) / n
    return 100 - 100 / (1 + g / (l or 1e-9))
def clamp(x, lo=-1, hi=1): return max(lo, min(hi, x))
def label(s): return "Bullish" if s > .2 else "Bearish" if s < -.2 else "Neutral"
def pct(a, b): return (a / b - 1) * 100 if b else 0


# ---------------- valuation models (intrinsic vs extrinsic) ----------------
VAL = {True: {"r": .12, "tg": .05, "Y": 7.2, "pe": 22}, False: {"r": .09, "tg": .03, "Y": 5.0, "pe": 20}}  # India / US assumptions
def is_india(sym): return sym.endswith((".NS", ".BO")) or sym.startswith("^NSE") or sym.startswith("^BSE")
def dcf_cash(c0, g, r, tg, n=10):
    """10-year DCF of a per-share cash stream: growth g fading linearly to tg, then Gordon terminal value."""
    v = 0; c = c0
    for t in range(1, n + 1):
        c *= 1 + g + (tg - g) * (t - 1) / (n - 1); v += c / (1 + r) ** t
    return v + c * (1 + tg) / (r - tg) / (1 + r) ** n
def value_models(q, india, target=None, fcf_ps=None):
    """q = Yahoo quote dict. Returns intrinsic/extrinsic estimates and gaps vs price (percent)."""
    P = VAL[bool(india)]; px = q.get("regularMarketPrice"); eps = q.get("epsTrailingTwelveMonths"); fe = q.get("epsForward"); bv = q.get("bookValue")
    out = {"price": px, "intr": {}, "extr": {}, "intrinsic": None, "extrinsic": None, "iv_pct": None, "ev_pct": None, "gap": None, "verdict": None}
    if not px: return out
    if eps and eps > 0:
        g = clamp((fe / eps - 1) if fe and fe > 0 else .06, -.05, .15)
        out["growth"] = g * 100
        out["intr"]["Earnings DCF (10y, 85% cash conversion)"] = dcf_cash(eps * .85, g, P["r"], P["tg"])
        out["intr"]["Graham growth formula"] = eps * (8.5 + 2 * max(g, 0) * 100) * 4.4 / P["Y"]
        if bv and bv > 0: out["floor"] = (22.5 * eps * bv) ** .5
    if fcf_ps and fcf_ps > 0:
        g2 = clamp(out.get("growth", 6) / 100, 0, .12)
        out["intr"]["Free-cash-flow DCF (10y)"] = dcf_cash(fcf_ps, g2, P["r"], P["tg"])
    base_eps = fe if fe and fe > 0 else eps if eps and eps > 0 else None
    if base_eps: out["extr"][f"Market multiple ({P['pe']}× forward EPS)"] = base_eps * P["pe"]
    if target and target > 0: out["extr"]["Analyst consensus target"] = target
    avg = lambda d: sum(d.values()) / len(d) if d else None
    out["intrinsic"], out["extrinsic"] = avg(out["intr"]), avg(out["extr"])
    out["iv_pct"] = pct(out["intrinsic"], px) if out["intrinsic"] else None
    out["ev_pct"] = pct(out["extrinsic"], px) if out["extrinsic"] else None
    gaps = [x for x in (out["iv_pct"], out["ev_pct"]) if x is not None]
    out["gap"] = sum(gaps) / len(gaps) if gaps else None
    out["verdict"] = None if out["gap"] is None else "Undervalued" if out["gap"] > 15 else "Overvalued" if out["gap"] < -15 else "Fairly valued"
    return out

# ---------------- options Greeks (Black-Scholes) ----------------
def _ncdf(x): return .5 * (1 + __import__("math").erf(x / 2 ** .5))
def _npdf(x): m = __import__("math"); return m.exp(-x * x / 2) / (2 * m.pi) ** .5
def bs(S0, K, T, r, sig, call=True):
    m = __import__("math"); sq = sig * T ** .5; d1 = (m.log(S0 / K) + (r + sig * sig / 2) * T) / sq; d2 = d1 - sq; disc = m.exp(-r * T)
    price = S0 * _ncdf(d1) - K * disc * _ncdf(d2) if call else K * disc * _ncdf(-d2) - S0 * _ncdf(-d1)
    th = -S0 * _npdf(d1) * sig / (2 * T ** .5) - (r * K * disc * _ncdf(d2) if call else -r * K * disc * _ncdf(-d2))
    return {"price": price, "delta": _ncdf(d1) if call else _ncdf(d1) - 1, "gamma": _npdf(d1) / (S0 * sq), "theta": th / 365,
            "vega": S0 * _npdf(d1) * T ** .5 / 100, "rho": (K * T * disc * _ncdf(d2) if call else -K * T * disc * _ncdf(-d2)) / 100}
def implied_vol(S0, K, T, r, mkt, call=True):
    lo, hi = .01, 3.0
    if not mkt or mkt <= 0 or mkt < bs(S0, K, T, r, lo, call)["price"] - 1e-9 or mkt > bs(S0, K, T, r, hi, call)["price"]: return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs(S0, K, T, r, mid, call)["price"] > mkt: hi = mid
        else: lo = mid
    return (lo + hi) / 2

def option_iv(o, S0, T, r, call):
    """Implied vol of one listed option: Yahoo's value when sane, else solved from bid/ask mid or last price."""
    v = o.get("impliedVolatility")
    if v and .05 < v < 3: return v
    bid, ask, last = o.get("bid") or 0, o.get("ask") or 0, o.get("lastPrice") or 0
    return implied_vol(S0, o["strike"], T, r, (bid + ask) / 2 if bid and ask else last, call)

def register(app, yget, S):
    crumb = {"v": None, "t": 0}

    def get_crumb(force=False):
        if crumb["v"] and not force and time.time() - crumb["t"] < 1800: return crumb["v"]
        try: S.get("https://fc.yahoo.com", timeout=8)
        except Exception: pass
        t = S.get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=8).text
        if not t or len(t) > 40 or " " in t or "<" in t:  # an error message, not a crumb: do not cache it, retry next call
            crumb["v"] = None; return ""
        crumb["v"] = t; crumb["t"] = time.time(); return t

    def summary(sym):
        mods = "financialData,defaultKeyStatistics,summaryDetail,assetProfile,recommendationTrend,earnings,calendarEvents"
        for attempt in (0, 1):
            r = S.get(f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{quote(sym)}",
                      params={"modules": mods, "crumb": get_crumb(attempt == 1)}, timeout=12)
            if r.status_code == 200: return r.json()["quoteSummary"]["result"][0]
        return {}

    def daily(sym, rng="1y"):
        d = yget(f"/v8/finance/chart/{quote(sym)}", {"interval": "1d", "range": rng}, ttl=60)
        res = d["chart"]["result"][0]; q = res["indicators"]["quote"][0]
        rows = [(q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i] or 0)
                for i in range(len(q["close"])) if None not in (q["open"][i], q["high"][i], q["low"][i], q["close"][i])]
        O, H, L, C, V = map(list, zip(*rows))
        px = res["meta"].get("regularMarketPrice")
        if px: C[-1] = px
        return O, H, L, C, V, res["meta"]

    def mkt(sym):
        try:
            O, H, L, C, V, m = daily(sym, "6mo")
            return {"sym": sym, "price": C[-1], "d1": pct(C[-1], C[-2]), "w1": pct(C[-1], C[-6]), "m1": pct(C[-1], C[-22]),
                    "m3": pct(C[-1], C[-64]) if len(C) > 64 else None, "sma50": sma(C, 50), "above50": C[-1] > (sma(C, 50) or 0)}
        except Exception: return None

    # ---------------- sections ----------------
    def chart_section(O, H, L, C, V):
        px = C[-1]; pts = []; s = 0
        s20, s50, s200 = sma(C, 20), sma(C, 50), sma(C, 200)
        for nm, v, w in (("SMA20", s20, .2), ("SMA50", s50, .2), ("SMA200", s200, .2)):
            if v: up = px > v; s += w if up else -w; pts.append(f"Price {'above' if up else 'below'} {nm} ({v:,.2f})")
        if s50 and s200: up = s50 > s200; s += .1 if up else -.1; pts.append("SMA50 above SMA200 (golden-cross regime)" if up else "SMA50 below SMA200 (death-cross regime)")
        e12, e26 = ema_series(C, 12), ema_series(C, 26); m = [a - b for a, b in zip(e12, e26)]; sg = ema_series(m, 9); h = m[-1] - sg[-1]
        s += .15 if h > 0 else -.15; pts.append(f"MACD histogram {'positive' if h > 0 else 'negative'} ({'rising' if h > m[-2]-sg[-2] else 'falling'})")
        r = rsi(C)
        if r > 75: s -= .2; pts.append(f"RSI {r:.0f}: overbought, pullback risk")
        elif r >= 50: s += .15; pts.append(f"RSI {r:.0f}: healthy bullish momentum")
        elif r < 30: s += .1; pts.append(f"RSI {r:.0f}: oversold, bounce possible")
        else: s -= .1; pts.append(f"RSI {r:.0f}: weak momentum")
        hi, lo = max(H[-252:]), min(L[-252:]); pos = (px - lo) / (hi - lo) * 100 if hi > lo else 50
        pts.append(f"At {pos:.0f}% of 52-week range ({lo:,.2f} – {hi:,.2f})")
        return {"score": clamp(s), "points": pts, "data": {"rsi": r, "sma20": s20, "sma50": s50, "sma200": s200, "range_pos": pos}}

    def breakout_section(O, H, L, C, V):
        px = C[-1]; pts = []; s = 0
        h20, l20 = max(H[-21:-1]), min(L[-21:-1]); h55 = max(H[-56:-1]) if len(H) > 56 else h20
        avgv = sum(V[-21:-1]) / 20 or 1; vx = V[-1] / avgv
        status = "No clear setup"
        if px > h55: s = .9; status = "55-day breakout"; pts.append(f"Closed above 55-day high ({h55:,.2f}) — major breakout")
        elif px > h20: s = .75 if vx >= 1.3 else .45; status = "20-day breakout"; pts.append(f"Above 20-day high ({h20:,.2f}) with volume {vx:.1f}× average" + (" — confirmed" if vx >= 1.3 else " — weak volume, may fail"))
        elif px < l20: s = -.8; status = "Breakdown"; pts.append(f"Closed below 20-day low ({l20:,.2f}) — breakdown")
        else:
            near = (h20 - px) / px * 100
            s = ((px - l20) / (h20 - l20) - .5) * .4 if h20 > l20 else 0
            if near < 1.5: s = .3; status = "Testing resistance"; pts.append(f"Within {near:.1f}% of 20-day high ({h20:,.2f}) — breakout watch above it")
            else: pts.append(f"Inside 20-day range {l20:,.2f} – {h20:,.2f}")
        # Bollinger squeeze
        bw = []
        for i in range(len(C) - 120, len(C)):
            w = C[i-19:i+1]; m = sum(w) / 20; sd = (sum((x-m)**2 for x in w) / 20) ** .5; bw.append(4 * sd / m * 100)
        rank = sum(1 for x in bw if x <= bw[-1]) / len(bw) * 100
        if rank <= 20: pts.append(f"Bollinger squeeze (bandwidth in lowest {rank:.0f}% of 6 months) — volatility expansion likely soon"); status += " + squeeze"
        rng7 = [H[i] - L[i] for i in range(-7, 0)]
        if rng7[-1] == min(rng7): pts.append("NR7 (narrowest range in 7 days) — compression before a move")
        if vx >= 1.5: pts.append(f"Volume surge {vx:.1f}× 20-day average")
        # key levels
        res_ = [x for x in (h20, h55, max(H[-252:])) if x > px]; sup = [x for x in (l20, min(L[-56:-1]), sma(C, 50) or 0) if x < px and x > 0]
        R = min(res_) if res_ else None; Sp = max(sup) if sup else None
        pts.append(f"Nearest resistance {R:,.2f}" if R else "At all-time/52w high — no overhead resistance")
        if Sp: pts.append(f"Nearest support {Sp:,.2f}")
        return {"score": clamp(s), "points": pts, "status": status, "data": {"resistance": R, "support": Sp, "vol_x": vx, "squeeze_pct": rank}}

    def news_section(sym, name=None):
        d = yget("/v1/finance/search", {"q": sym, "quotesCount": 0, "newsCount": 15}, ttl=120)
        if not d.get("news") and name:
            d = yget("/v1/finance/search", {"q": re.sub(r"\b(ltd|limited|inc|corp|corporation)\.?$", "", name, flags=re.I).strip(), "quotesCount": 0, "newsCount": 15}, ttl=120)
        items = []; tot = 0
        for n in d.get("news", []):
            w = re.findall(r"[a-z]+", n["title"].lower()); p = sum(x in POS for x in w); q = sum(x in NEG for x in w)
            sc = (p - q) / (p + q + 1) if (p or q) else 0; tot += sc
            items.append({"title": n["title"], "link": n["link"], "publisher": n.get("publisher"), "score": sc})
        if not items: return {"score": 0, "points": ["No recent headlines found"], "items": [], "na": True}
        avg = tot / len(items); pos = sum(1 for i in items if i["score"] > 0); neg = sum(1 for i in items if i["score"] < 0)
        return {"score": clamp(avg * 2.5), "points": [f"{len(items)} recent headlines: {pos} positive, {neg} negative, {len(items)-pos-neg} neutral",
                f"Average headline sentiment {avg:+.2f} (keyword model)"], "items": items}

    def social_section(sym):
        pts = []; tok = os.environ.get("X_BEARER_TOKEN")
        base = sym.split(".")[0]; res = {"score": 0, "points": pts, "na": True, "items": []}
        try:  # StockTwits: public stream with user-tagged Bullish/Bearish
            r = S.get(f"https://api.stocktwits.com/api/2/streams/symbol/{quote(sym)}.json", timeout=8)
            if r.status_code == 200:
                m = r.json()["messages"]; b = sum(1 for x in m if (x["entities"].get("sentiment") or {}).get("basic") == "Bullish")
                br = sum(1 for x in m if (x["entities"].get("sentiment") or {}).get("basic") == "Bearish")
                if b + br:
                    ratio = b / (b + br); res.update(score=clamp((ratio - .5) * 2), na=False)
                    pts.append(f"StockTwits (last {len(m)} posts): {b} bullish vs {br} bearish ({ratio*100:.0f}% bullish)")
                res["items"] = [{"title": x["body"][:160], "publisher": "@" + x["user"]["username"],
                                 "link": f"https://stocktwits.com/{x['user']['username']}/message/{x['id']}"} for x in m[:6]]
        except Exception: pass
        if tok:  # X (Twitter) API v2 recent search – needs your own paid/free-tier token
            try:
                r = S.get("https://api.twitter.com/2/tweets/search/recent", headers={"Authorization": "Bearer " + tok},
                          params={"query": f"(${base} OR #{base}) lang:en -is:retweet", "max_results": 50}, timeout=10)
                tw = r.json().get("data", []); t = 0
                for x in tw:
                    w = re.findall(r"[a-z]+", x["text"].lower()); t += (sum(i in POS for i in w) - sum(i in NEG for i in w))
                if tw:
                    sc = clamp(t / len(tw)); res.update(score=clamp((res["score"] + sc) / 2 if not res["na"] else sc), na=False)
                    pts.append(f"X/Twitter (last {len(tw)} tweets): net keyword sentiment {sc:+.2f}")
                    res["items"] += [{"title": x["text"][:160], "publisher": "X", "link": f"https://x.com/i/web/status/{x['id']}"} for x in tw[:4]]
            except Exception: pass
        if res["na"]:
            pts.append("No social data for this symbol. StockTwits covers mainly US tickers; X/Twitter needs your own API token "
                       "(set X_BEARER_TOKEN env var and restart) — direct scraping of X is not possible.")
        return res

    def fin_section(sm, px):
        fd = sm.get("financialData", {}); sd = sm.get("summaryDetail", {}); ks = sm.get("defaultKeyStatistics", {})
        g = lambda d, k: (d.get(k) or {}).get("raw") if isinstance(d.get(k), dict) else d.get(k)
        s = 0; pts = []; data = {}
        rg, pm, roe, de, cr = g(fd, "revenueGrowth"), g(fd, "profitMargins"), g(fd, "returnOnEquity"), g(fd, "debtToEquity"), g(fd, "currentRatio")
        eg = g(fd, "earningsGrowth"); fpe = g(sd, "forwardPE"); tpe = g(sd, "trailingPE"); tgt = g(fd, "targetMeanPrice")
        if rg is not None: s += .25 if rg > .1 else .1 if rg > 0 else -.2; pts.append(f"Revenue growth {rg*100:+.1f}%")
        if eg is not None: s += .15 if eg > .1 else .05 if eg > 0 else -.15; pts.append(f"Earnings growth {eg*100:+.1f}%")
        if pm is not None: s += .2 if pm > .15 else .1 if pm > .05 else -.3 if pm < 0 else 0; pts.append(f"Net profit margin {pm*100:.1f}%")
        if roe is not None: s += .2 if roe > .15 else .05 if roe > .08 else -.1; pts.append(f"Return on equity {roe*100:.1f}%")
        if de is not None: s += .15 if de < 50 else -.2 if de > 150 else 0; pts.append(f"Debt/Equity {de:.0f}%")
        if cr is not None: s += .05 if cr > 1.2 else -.1 if cr < 1 else 0; pts.append(f"Current ratio {cr:.2f}")
        if fpe: s += .1 if 0 < fpe < 25 else -.15 if fpe > 50 else 0; pts.append(f"Forward P/E {fpe:.1f}" + (f" (trailing {tpe:.1f})" if tpe else ""))
        up = None
        if tgt and px: up = pct(tgt, px); s += .2 if up > 15 else .1 if up > 5 else -.2 if up < -5 else 0; pts.append(f"Analyst mean target {tgt:,.2f} ({up:+.1f}% vs price)")
        if not pts: return {"score": 0, "points": ["Fundamentals unavailable (index, crypto or ETF?)"], "na": True, "data": {}}
        data = {"mcap": g(sd, "marketCap"), "pe": tpe, "fpe": fpe, "div": g(sd, "dividendYield"), "beta": g(sd, "beta"), "target": tgt, "upside": up,
                "roe": roe, "margin": pm, "rev_growth": rg, "de": de}
        return {"score": clamp(s), "points": pts, "data": data}

    def global_section(india):
        syms = ["^GSPC", "^IXIC", "^VIX", "^N225", "^FTSE", "CL=F", "GC=F", "DX-Y.NYB", "^TNX"]
        with ThreadPoolExecutor(9) as ex: M = {x["sym"]: x for x in ex.map(mkt, syms) if x}
        s = 0; pts = []; rows = []
        for k, nm in (("^GSPC", "S&P 500"), ("^IXIC", "Nasdaq"), ("^N225", "Nikkei"), ("^FTSE", "FTSE 100"), ("^VIX", "VIX (fear)"),
                      ("CL=F", "Crude oil"), ("GC=F", "Gold"), ("DX-Y.NYB", "US Dollar idx"), ("^TNX", "US 10Y yield")):
            if k in M: rows.append({"name": nm, "price": M[k]["price"], "d1": M[k]["d1"], "m1": M[k]["m1"]})
        if "^GSPC" in M: up = M["^GSPC"]["above50"]; s += .3 if up else -.3; pts.append(f"S&P 500 {'above' if up else 'below'} its 50-day average; 1M {M['^GSPC']['m1']:+.1f}%")
        if "^VIX" in M:
            v = M["^VIX"]["price"]; s += .3 if v < 18 else -.4 if v > 25 else 0; pts.append(f"VIX {v:.1f}: " + ("calm, risk-on" if v < 18 else "elevated fear, risk-off" if v > 25 else "moderate"))
        if india:
            if "CL=F" in M: o = M["CL=F"]["m1"]; s += -.2 if o > 10 else .1 if o < -8 else 0; pts.append(f"Crude oil 1M {o:+.1f}% — India imports ~85% of its oil" + (" (headwind)" if o > 10 else ""))
            if "DX-Y.NYB" in M: d = M["DX-Y.NYB"]["m1"]; s += -.15 if d > 2 else .1 if d < -2 else 0; pts.append(f"US Dollar index 1M {d:+.1f}% — {'strong dollar pressures emerging-market flows' if d > 2 else 'neutral for EM flows'}")
        if "^TNX" in M: y = M["^TNX"]["m1"]; s += -.1 if y > 5 else .05 if y < -5 else 0; pts.append(f"US 10Y yield {M['^TNX']['price']:.2f}% (1M {y:+.1f}%)")
        return {"score": clamp(s), "points": pts, "rows": rows}

    def domestic_section(sym, C, india, sm):
        idx = ["^NSEI", "^NSEBANK", "^INDIAVIX", "INR=X"] if india else ["^GSPC", "^IXIC", "^RUT", "^VIX"]
        with ThreadPoolExecutor(4) as ex: M = {x["sym"]: x for x in ex.map(mkt, idx) if x}
        main = M.get(idx[0]); s = 0; pts = []; rows = []
        names = {"^NSEI": "NIFTY 50", "^NSEBANK": "BANK NIFTY", "^INDIAVIX": "India VIX", "INR=X": "USD/INR", "^GSPC": "S&P 500", "^IXIC": "Nasdaq", "^RUT": "Russell 2000", "^VIX": "VIX"}
        for k in idx:
            if k in M: rows.append({"name": names[k], "price": M[k]["price"], "d1": M[k]["d1"], "m1": M[k]["m1"]})
        if main:
            s += .35 if main["above50"] else -.35; pts.append(f"{names[idx[0]]} {'above' if main['above50'] else 'below'} 50-day average; 1M {main['m1']:+.1f}%")
            if main["m3"] is not None and len(C) > 64:
                rs = pct(C[-1], C[-64]) - main["m3"]; s += .2 if rs > 0 else -.2
                pts.append(f"3M relative strength vs {names[idx[0]]}: {rs:+.1f}% ({'outperforming' if rs > 0 else 'lagging'} the market)")
        vk = "^INDIAVIX" if india else "^VIX"
        if vk in M: v = M[vk]["price"]; hi = 22 if india else 25; lo = 15 if india else 18; s += .2 if v < lo else -.3 if v > hi else 0; pts.append(f"{names[vk]} {v:.1f}: " + ("low volatility" if v < lo else "high volatility" if v > hi else "moderate"))
        if india and "INR=X" in M: pts.append(f"USD/INR {M['INR=X']['price']:.2f} (1M {M['INR=X']['m1']:+.1f}%) — " + ("rupee weakening, helps exporters (IT/pharma), hurts importers" if M['INR=X']['m1'] > 1 else "rupee stable"))
        sec = (sm.get("assetProfile") or {}).get("sector")
        if sec: pts.append(f"Sector: {sec}")
        return {"score": clamp(s), "points": pts, "rows": rows}

    def company_section(sm, C):
        ap = sm.get("assetProfile", {}); fd = sm.get("financialData", {}); rt = (sm.get("recommendationTrend", {}).get("trend") or [{}])[0]
        pts = []; s = 0
        g = lambda k: (fd.get(k) or {}).get("raw") if isinstance(fd.get(k), dict) else fd.get(k)
        key = fd.get("recommendationKey"); n = g("numberOfAnalystOpinions")
        m = {"strong_buy": .8, "buy": .5, "hold": 0, "underperform": -.5, "sell": -.8}
        if key in m: s += m[key]; pts.append(f"Analyst consensus: {key.replace('_', ' ').upper()} ({n} analysts)")
        if rt:
            b = rt.get("strongBuy", 0) + rt.get("buy", 0); h = rt.get("hold", 0); sl = rt.get("sell", 0) + rt.get("strongSell", 0)
            pts.append(f"Ratings split: {b} buy / {h} hold / {sl} sell")
        r6 = pct(C[-1], C[-127]) if len(C) > 127 else None
        if r6 is not None: s += .15 if r6 > 10 else -.15 if r6 < -10 else 0; pts.append(f"6-month return {r6:+.1f}%")
        profile = {"sector": ap.get("sector"), "industry": ap.get("industry"), "employees": ap.get("fullTimeEmployees"),
                   "website": ap.get("website"), "about": (ap.get("longBusinessSummary") or "")[:420]}
        ce = (sm.get("calendarEvents", {}).get("earnings", {}).get("earningsDate") or [{}])[0].get("fmt")
        if ce: pts.append(f"Next earnings date: {ce} (event risk)")
        if not pts: pts = ["No company profile data"]
        return {"score": clamp(s), "points": pts, "profile": profile}


    # ---------------- time-series analysis (5y daily history) ----------------
    def ts_section(sym):
        import math, datetime
        d = yget(f"/v8/finance/chart/{quote(sym)}", {"interval": "1d", "range": "5y"}, ttl=600)
        res = d["chart"]["result"][0]; q = res["indicators"]["quote"][0]; T = res["timestamp"]
        rows = [(T[i], q["close"][i]) for i in range(len(T)) if q["close"][i]]
        if len(rows) < 250: return {"score": 0, "points": ["Not enough history (needs about 1 year of daily data)"], "na": True}
        dates = [datetime.datetime.utcfromtimestamp(t) for t, _ in rows]; C = [c for _, c in rows]; n = len(C)
        lg = [math.log(c) for c in C]; r = [lg[i] - lg[i-1] for i in range(1, n)]
        mean = lambda a: sum(a) / len(a)
        sd = lambda a: (sum((x - mean(a)) ** 2 for x in a) / max(len(a) - 1, 1)) ** .5
        yrs = (dates[-1] - dates[0]).days / 365.25; pts = []; s = 0
        # 1) trend: regression of log price on time over the last 250 days
        m = min(250, n); y = lg[-m:]; xm = (m - 1) / 2; ym = mean(y)
        sxx = sum((i - xm) ** 2 for i in range(m)); b = sum((i - xm) * (y[i] - ym) for i in range(m)) / sxx
        ss_t = sum((v - ym) ** 2 for v in y) or 1e-12; ss_r = sum((y[i] - (ym + b * (i - xm))) ** 2 for i in range(m)); r2 = 1 - ss_r / ss_t
        ann = (math.exp(b * 252) - 1) * 100; resid_z = (y[-1] - (ym + b * (m - 1 - xm))) / ((ss_r / m) ** .5 or 1e-9)
        s += clamp(ann / 60) * .3 * (.5 + r2 / 2)
        pts.append(f"1-year trend line: {ann:+.0f}% per year (fit R² {r2:.2f} — {'clean trend' if r2 > .7 else 'noisy trend' if r2 > .4 else 'weak trend'}); price is {resid_z:+.1f}σ from the line")
        # 2) risk profile
        vol = sd(r) * 252 ** .5 * 100; cagr = (C[-1] / C[0]) ** (1 / yrs) - 1 if yrs > .5 else 0
        peak = C[0]; mdd = 0
        for c in C: peak = max(peak, c); mdd = min(mdd, c / peak - 1)
        dd = C[-1] / max(C) - 1; sharpe = (mean(r) * 252) / (sd(r) * 252 ** .5 or 1e-9)
        pts.append(f"{yrs:.1f}-year history: CAGR {cagr*100:+.1f}%, volatility {vol:.0f}% a year, Sharpe-like ratio {sharpe:.2f}, worst drawdown {mdd*100:.0f}%, now {dd*100:.0f}% below the peak")
        s += clamp(sharpe / 1.5) * .15
        # 3) volatility regime: 20-day vol vs its own 5-year distribution
        v20 = [sd(r[i-20:i]) * 252 ** .5 * 100 for i in range(20, len(r) + 1)]; vr = sum(1 for x in v20 if x <= v20[-1]) / len(v20) * 100
        pts.append(f"Volatility regime: 20-day vol {v20[-1]:.0f}% sits at the {vr:.0f} percentile of its 5-year range ({'calm, expansion risk' if vr < 20 else 'stressed' if vr > 80 else 'normal'})")
        if vr > 85: s -= .1
        # 4) persistence: lag-1/5 autocorrelation and Hurst exponent (R/S)
        def acf(k):
            mu = mean(r); den = sum((x - mu) ** 2 for x in r) or 1e-12
            return sum((r[i] - mu) * (r[i-k] - mu) for i in range(k, len(r))) / den
        a1, a5 = acf(1), acf(5)
        pairs = []
        for w in (8, 16, 32, 64, 128, 256):
            rs = []
            for i in range(0, len(r) - w + 1, w):
                seg = r[i:i+w]; mu = mean(seg); cum = 0; lo = hi = 0
                for x in seg: cum += x - mu; lo = min(lo, cum); hi = max(hi, cum)
                sg = sd(seg)
                if sg > 0: rs.append((hi - lo) / sg)
            if rs: pairs.append((math.log(w), math.log(mean(rs))))
        H = None
        if len(pairs) >= 4:
            xs = mean([p[0] for p in pairs]); ys = mean([p[1] for p in pairs]); H = sum((p[0] - xs) * (p[1] - ys) for p in pairs) / (sum((p[0] - xs) ** 2 for p in pairs) or 1e-9)
        if H is not None:
            kind = "trending (moves tend to continue)" if H > .55 else "mean-reverting (moves tend to reverse)" if H < .45 else "close to a random walk"
            pts.append(f"Hurst exponent {H:.2f}: {kind}; autocorrelation lag-1 {a1:+.2f}, lag-5 {a5:+.2f}")
        mom = pct(C[-1], C[-64]) if n > 64 else 0
        if H is not None and H > .55: s += clamp(mom / 25) * .2
        elif H is not None and H < .45: s -= clamp(resid_z / 2.5) * .2
        # 5) seasonality: average return of this calendar month and weekday, per year
        bym = {}
        for i in range(1, n): bym.setdefault((dates[i].year, dates[i].month), []).append(r[i-1])
        mon = {}
        for (yy, mm), v in bym.items(): mon.setdefault(mm, []).append(sum(v))
        months = [{"m": mm, "avg": mean(mon[mm]) * 100 if mm in mon else 0, "win": (sum(1 for x in mon[mm] if x > 0) / len(mon[mm]) * 100) if mm in mon else 0, "n": len(mon.get(mm, []))} for mm in range(1, 13)]
        cm = dates[-1].month; nm = cm % 12 + 1; mn = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        c0, c1 = months[cm-1], months[nm-1]
        if c1["n"] >= 3:
            pts.append(f"Seasonality: {mn[nm]} has averaged {c1['avg']:+.1f}% and risen in {c1['win']:.0f}% of the last {c1['n']} years (this month, {mn[cm]}: {c0['avg']:+.1f}%, up {c0['win']:.0f}% of the time)")
            s += clamp(c1["avg"] / 8) * .06 * (1 if c1["n"] >= 4 else .5)
        # 6) forecast: damped Holt trend on log price, band from residual volatility
        al, be, ph = .5, .1, .94; lev = lg[0]; tr = (lg[min(20, n-1)] - lg[0]) / min(20, n-1); err = []
        for v in lg[1:]:
            fc = lev + ph * tr; err.append(v - fc); nl = al * v + (1 - al) * fc; tr = be * (nl - lev) + (1 - be) * ph * tr; lev = nl
        sig = sd(err[-250:]); HZ = 20; path = []; cum = 0
        for h in range(1, HZ + 1):
            cum += ph ** h; path.append(lg[-1] + cum * tr)
        # empirical 20-day forward-return distribution from this stock's own history
        fw = sorted((lg[i + HZ] - lg[i]) for i in range(n - HZ)); P = lambda p: fw[min(len(fw) - 1, int(p * len(fw)))]
        up_prob = sum(1 for x in fw if x > 0) / len(fw) * 100
        f20 = (math.exp(path[-1] - lg[-1]) - 1) * 100; lo20 = (math.exp(path[-1] - 1.28 * sig * HZ ** .5 - lg[-1]) - 1) * 100; hi20 = (math.exp(path[-1] + 1.28 * sig * HZ ** .5 - lg[-1]) - 1) * 100
        pts.append(f"20-trading-day forecast (damped-trend model): {f20:+.1f}% to ~{C[-1]*math.exp(path[-1]-lg[-1]):,.2f}; 80% range {lo20:+.1f}% … {hi20:+.1f}%")
        pts.append(f"Historical 20-day outcomes for this stock: up {up_prob:.0f}% of the time, median {(math.exp(P(.5))-1)*100:+.1f}%, bad case (10th pct) {(math.exp(P(.1))-1)*100:+.1f}%, good case (90th pct) {(math.exp(P(.9))-1)*100:+.1f}%")
        s += clamp(f20 / (sig * HZ ** .5 * 100 or 1)) * .3
        # chart payload: last 180 closes + forecast cone
        k = min(180, n); fd = []; d0 = dates[-1]
        while len(fd) < HZ:
            d0 += datetime.timedelta(days=1)
            if d0.weekday() < 5: fd.append(d0)
        hist = [[dates[i].strftime("%Y-%m-%d"), C[i]] for i in range(n - k, n)]
        cone = [[fd[h].strftime("%Y-%m-%d"), math.exp(path[h]), math.exp(path[h] - 1.28 * sig * (h + 1) ** .5), math.exp(path[h] + 1.28 * sig * (h + 1) ** .5)] for h in range(HZ)]
        pts.append("Statistical model on past prices only: it extrapolates history and cannot see news, earnings or market shocks")
        return {"score": clamp(s), "points": pts, "ts": {"hist": hist, "cone": cone, "months": months, "cur_month": cm, "next_month": nm,
                "hurst": H, "vol": vol, "vol_pct": vr, "cagr": cagr * 100, "mdd": mdd * 100, "f20": f20, "lo20": lo20, "hi20": hi20, "up_prob": up_prob, "trend_ann": ann, "r2": r2}}


    def quote_from_summary(sym, sm):
        raw = lambda mod, k: (lambda v: v.get("raw") if isinstance(v, dict) else v)((sm.get(mod) or {}).get(k))
        return {"symbol": sym, "regularMarketPrice": raw("financialData", "currentPrice") or raw("summaryDetail", "previousClose"),
                "epsTrailingTwelveMonths": raw("defaultKeyStatistics", "trailingEps"), "epsForward": raw("defaultKeyStatistics", "forwardEps"),
                "bookValue": raw("defaultKeyStatistics", "bookValue"), "sharesOutstanding": raw("defaultKeyStatistics", "sharesOutstanding"),
                "currency": raw("financialData", "financialCurrency") or raw("summaryDetail", "currency")}

    def qs_quote(sym):
        """Fallback when the bulk quote endpoint is blocked (Render gets 401): same fields from quoteSummary."""
        sm = summary(sym)
        return quote_from_summary(sym, sm) if sm else None

    def fund_quotes(syms):
        out = {}
        try:
            for attempt in (() if os.environ.get("FORCE_QS") else (0, 1)):
                r = S.get("https://query1.finance.yahoo.com/v7/finance/quote", params={"symbols": ",".join(syms), "crumb": get_crumb(attempt == 1)}, timeout=12)
                if r.status_code == 200:
                    for q in r.json()["quoteResponse"]["result"]: out[q["symbol"]] = q
                    break
        except Exception: pass
        miss = [x for x in syms if x not in out or not out[x].get("regularMarketPrice") or not (out[x].get("epsTrailingTwelveMonths") or out[x].get("epsForward"))]
        if miss:
            def one(x):
                try: return x, qs_quote(x)
                except Exception: return x, None
            with ThreadPoolExecutor(8) as ex:
                for x, q in ex.map(one, miss):
                    if q: out[x] = q
        return out

    vcache = {}
    @app.route("/api/valuation")
    def valuation_batch():
        syms = [x for x in request.args.get("symbols", "").upper().split(",") if x][:60]; res = {}; need = []
        if request.args.get("debug") and syms:
            dbg = {}
            try: r = S.get("https://query1.finance.yahoo.com/v7/finance/quote", params={"symbols": syms[0], "crumb": get_crumb()}, timeout=12); dbg["v7"] = [r.status_code, r.text[:300]]
            except Exception as e: dbg["v7"] = repr(e)
            try: q2 = qs_quote(syms[0]); dbg["qs"] = q2; dbg["qs_ok"] = bool(q2)
            except Exception as e: dbg["qs"] = repr(e)
            def probe(name, fn):
                try: r = fn(); dbg[name] = [r.status_code, r.text[:160]]
                except Exception as e: dbg[name] = repr(e)[:160]
            cr = get_crumb(True); dbg["crumb"] = cr[:40]
            for host in ("query1", "query2"):
                probe(host + "_qs", lambda: S.get(f"https://{host}.finance.yahoo.com/v10/finance/quoteSummary/{quote(syms[0])}", params={"modules": "financialData", "crumb": cr}, timeout=12))
            probe("nocrumb_qs", lambda: S.get(f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{quote(syms[0])}", params={"modules": "financialData"}, timeout=12))
            probe("timeseries", lambda: S.get(f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{quote(syms[0])}", params={"type": "trailingEps,trailingDilutedEPS,trailingPeRatio", "period1": int(time.time()) - 86400 * 800, "period2": int(time.time())}, timeout=12))
            probe("quote_v6", lambda: S.get("https://query2.finance.yahoo.com/v6/finance/quote", params={"symbols": syms[0], "crumb": cr}, timeout=12))
            return jsonify(dbg)
        for x in syms:
            h = vcache.get(x)
            if h and time.time() - h[0] < 900: res[x] = h[1]
            else: need.append(x)
        if need:
            try: Q = fund_quotes(need)
            except Exception as e: return jsonify(error=str(e)), 502
            for x in need:
                if x in Q:
                    m = value_models(Q[x], is_india(x)); r = {k: m.get(k) for k in ("price", "intrinsic", "extrinsic", "iv_pct", "ev_pct", "gap", "verdict")}
                    vcache[x] = (time.time(), r); res[x] = r
        return jsonify(res)

    def valuation_section(sym, sm, india):
        q = quote_from_summary(sym, sm) if sm else {}
        if not (q.get("epsTrailingTwelveMonths") or q.get("epsForward")):
            try: q = fund_quotes([sym]).get(sym) or q
            except Exception: pass
        fd = sm.get("financialData", {}); raw = lambda k: (fd.get(k) or {}).get("raw") if isinstance(fd.get(k), dict) else fd.get(k)
        sh = q.get("sharesOutstanding"); fcf = raw("freeCashflow"); fps = fcf / sh if fcf and sh else None
        m = value_models(q, india, raw("targetMeanPrice"), fps); cu = q.get("currency") or ""
        if m["gap"] is None: return {"score": 0, "points": ["Not enough earnings / cash-flow data to value this symbol (loss-making, index, ETF or crypto?)"], "na": True}
        pts = []; rows = [{"name": "Market price", "price": m["price"]}]
        for k, v in m["intr"].items(): rows.append({"name": "Intrinsic · " + k, "price": v, "pct": pct(v, m["price"])})
        if m.get("floor"): rows.append({"name": "Graham Number (conservative floor)", "price": m["floor"], "pct": pct(m["floor"], m["price"])})
        for k, v in m["extr"].items(): rows.append({"name": "Extrinsic · " + k, "price": v, "pct": pct(v, m["price"])})
        if m["intrinsic"]: pts.append(f"Intrinsic value (from the company's own earnings and cash flow): {m['intrinsic']:,.2f} {cu} — {m['iv_pct']:+.0f}% vs price")
        if m["extrinsic"]: pts.append(f"Extrinsic value (what the market and analysts imply): {m['extrinsic']:,.2f} {cu} — {m['ev_pct']:+.0f}% vs price")
        pts.append(f"Verdict: {m['verdict']} (blended gap {m['gap']:+.0f}%). Assumed growth {m.get('growth', 6):.0f}% fading to {VAL[bool(india)]['tg']*100:.0f}%, discount rate {VAL[bool(india)]['r']*100:.0f}%")
        return {"score": clamp(m["gap"] / 40), "points": pts, "rows": rows, "val": {k: m.get(k) for k in ("price", "intrinsic", "extrinsic", "iv_pct", "ev_pct", "gap", "verdict")}}


    def greeks_section(sym, C, india):
        import math, datetime
        px = C[-1]; r = .066 if india else .043
        rets = [math.log(C[i] / C[i-1]) for i in range(1, len(C))]
        hv = lambda n: (sum((x - sum(rets[-n:]) / n) ** 2 for x in rets[-n:]) / (n - 1)) ** .5 * 252 ** .5
        hv20, hv60 = hv(20), hv(60); chain = None; exp_days = 30; src = "theoretical"
        try:
            base = f"https://query1.finance.yahoo.com/v7/finance/options/{quote(sym)}"
            r0 = S.get(base, params={"crumb": get_crumb()}, timeout=10).json()["optionChain"]["result"]
            if r0:
                now = time.time(); exps = r0[0]["expirationDates"]; pick = min((e for e in exps if (e - now) / 86400 >= 14), default=None, key=lambda e: abs((e - now) / 86400 - 30))
                if pick:
                    ch = r0[0]["options"][0] if r0[0]["options"][0]["expirationDate"] == pick else S.get(base, params={"date": pick, "crumb": get_crumb()}, timeout=10).json()["optionChain"]["result"][0]["options"][0]
                    chain = ch; exp_days = max((pick - now) / 86400, 1); src = "market"
        except Exception as e:
            print('greeks chain error', sym, repr(e)); chain = None
        T = exp_days / 365; pts = []; rows = []; sig_atm = hv20; pcr_oi = pcr_vol = None; iv_src = "20-day historical volatility"
        if chain and chain.get("calls") and chain.get("puts"):
            nearest = lambda L: min(L, key=lambda o: abs(o["strike"] - px))
            def iv_of(o, call):
                v = o.get("impliedVolatility")
                if v and .05 < v < 3: return v
                bid, ask, last = o.get("bid") or 0, o.get("ask") or 0, o.get("lastPrice") or 0
                return implied_vol(px, o["strike"], T, r, (bid + ask) / 2 if bid and ask else last, call)
            ivs = [x for x in (iv_of(nearest(chain["calls"]), True), iv_of(nearest(chain["puts"]), False)) if x]
            if ivs: sig_atm = sum(ivs) / len(ivs); iv_src = "market implied volatility"
            oi = lambda L: sum(o.get("openInterest") or 0 for o in L); vo = lambda L: sum(o.get("volume") or 0 for o in L)
            if oi(chain["calls"]): pcr_oi = oi(chain["puts"]) / oi(chain["calls"])
            if vo(chain["calls"]): pcr_vol = vo(chain["puts"]) / vo(chain["calls"])
        for lab, k in (("ATM", 1.0), ("5% OTM", 1.05), ("5% ITM", .95)):
            K = round(px * k, 2 if px < 1000 else 0)
            for call in (True, False):
                if lab == "5% OTM" and not call: K2 = round(px * .95, 2 if px < 1000 else 0)
                elif lab == "5% ITM" and not call: K2 = round(px * 1.05, 2 if px < 1000 else 0)
                else: K2 = K
                g = bs(px, K2, T, r, sig_atm, call); rows.append({"label": f"{lab} {'Call' if call else 'Put'}", "strike": K2, **g})
        em = px * sig_atm * T ** .5; s = 0
        pts.append(f"Greeks use {iv_src} of {sig_atm*100:.0f}% for a {exp_days:.0f}-day option ({'live option chain' if src == 'market' else 'theoretical Black-Scholes: no listed options data for this symbol'}); risk-free rate {r*100:.1f}%")
        atm = rows[0]; pts.append(f"ATM call: delta {atm['delta']:.2f}, gamma {atm['gamma']:.4f}, theta {atm['theta']:.2f}/day ({abs(atm['theta'])/atm['price']*100:.1f}% of premium decays daily), vega {atm['vega']:.2f} per 1% vol")
        pts.append(f"{'Market-implied' if src == 'market' else 'Expected'} {exp_days:.0f}-day move: ±{em:,.2f} ({em/px*100:.1f}%) → {px-em:,.2f} … {px+em:,.2f} (1 standard deviation)")
        ratio = sig_atm / hv20 if hv20 else 1
        pts.append(f"Volatility: {iv_src.split(' ')[0]} {sig_atm*100:.0f}% vs 20-day realised {hv20*100:.0f}% vs 60-day {hv60*100:.0f}%" + (f" — options are {'expensive (fear premium)' if ratio > 1.25 else 'cheap' if ratio < .85 else 'fairly priced'} relative to recent movement" if src == "market" else ""))
        if src == "market": 
            if ratio > 1.4: s -= .15
            elif ratio < .85: s += .05
        if pcr_oi is not None:
            pts.append(f"Put/Call ratio: open interest {pcr_oi:.2f}" + (f", volume {pcr_vol:.2f}" if pcr_vol else "") + (" — heavy put positioning (hedging or bearish bets)" if pcr_oi > 1.2 else " — call-heavy positioning (bullish bets)" if pcr_oi < .7 else " — balanced"))
            s += -.25 if pcr_oi > 1.3 else .25 if pcr_oi < .6 else 0
        return {"score": clamp(s), "points": pts, "greeks": rows, "na": src != "market",
                "gdata": {"iv": sig_atm * 100, "hv20": hv20 * 100, "hv60": hv60 * 100, "move": em, "move_pct": em / px * 100, "days": exp_days, "source": src, "pcr_oi": pcr_oi}}


    @app.route("/api/optionchain")
    def optionchain():
        sym = request.args.get("symbol", "").upper(); want = request.args.get("expiry", type=int)
        if is_india(sym):  # NSE options come from 5paisa (Yahoo has none)
            import fivepaisa
            try:
                spot, exps, pick, calls, puts = fivepaisa.option_chain(sym, want)
            except ValueError as e: return jsonify(error=str(e)), 404
            except Exception as e: return jsonify(error=f"5paisa option data unavailable: {e}"), 502
            ch = {"expirationDate": pick, "calls": calls, "puts": puts}
        else:
            base = f"https://query1.finance.yahoo.com/v7/finance/options/{quote(sym)}"
            try:
                cr = get_crumb()
                if not cr: return jsonify(error="Yahoo is not issuing a data key to this server right now (rate-limited). Try again in a few minutes."), 503
                j = S.get(base, params={"crumb": cr, **({"date": want} if want else {})}, timeout=12).json()["optionChain"]["result"]
                if not j or not j[0].get("expirationDates"): return jsonify(error=f"No listed options for {sym}"), 404
                o = j[0]; spot = o["quote"].get("regularMarketPrice"); exps = o["expirationDates"]; ch = o["options"][0]
            except Exception as e: return jsonify(error=f"Option data unavailable: {e}"), 502
        now = time.time(); T = max((ch["expirationDate"] - now) / 86400, .5) / 365; r = .07 if is_india(sym) else .043
        strikes = sorted({c["strike"] for c in ch["calls"]} | {p["strike"] for p in ch["puts"]})
        cm = {c["strike"]: c for c in ch["calls"]}; pm = {p["strike"]: p for p in ch["puts"]}
        def side(x, call):
            if not x: return None
            iv = option_iv(x, spot, T, r, call); g = bs(spot, x["strike"], T, r, iv, call) if iv else None
            return {"last": x.get("lastPrice"), "bid": x.get("bid"), "ask": x.get("ask"), "iv": iv * 100 if iv else None, "oi": x.get("openInterest") or 0, "vol": x.get("volume") or 0,
                    "chg": x.get("percentChange"), "delta": g["delta"] if g else None, "gamma": g["gamma"] if g else None, "theta": g["theta"] if g else None, "vega": g["vega"] if g else None, "itm": bool(x.get("inTheMoney"))}
        rows = [{"strike": k, "call": side(cm.get(k), True), "put": side(pm.get(k), False)} for k in strikes]
        near = [x for x in rows if abs(x["strike"] / spot - 1) <= .15] or rows
        coi = sum(x["call"]["oi"] for x in rows if x["call"]); poi = sum(x["put"]["oi"] for x in rows if x["put"])
        cvo = sum(x["call"]["vol"] for x in rows if x["call"]); pvo = sum(x["put"]["vol"] for x in rows if x["put"])
        pain = {K: sum((x["call"]["oi"] if x["call"] else 0) * max(K - x["strike"], 0) + (x["put"]["oi"] if x["put"] else 0) * max(x["strike"] - K, 0) for x in rows) for K in strikes}
        maxpain = min(pain, key=pain.get) if strikes and (coi + poi) else None
        top = lambda key, n=3: [x["strike"] for x in sorted((x for x in rows if x[key] and x[key]["oi"]), key=lambda x: -x[key]["oi"])[:n]]
        atm = min(rows, key=lambda x: abs(x["strike"] - spot)); ivs = [v for v in (atm["call"] and atm["call"]["iv"], atm["put"] and atm["put"]["iv"]) if v]
        atm_iv = sum(ivs) / len(ivs) if ivs else None
        def iv_at(k, key):
            c = min((x for x in rows if x[key] and x[key]["iv"]), key=lambda x: abs(x["strike"] - spot * k), default=None); return c[key]["iv"] if c else None
        skew = (iv_at(.95, "put") - iv_at(1.05, "call")) if iv_at(.95, "put") and iv_at(1.05, "call") else None
        em = spot * (atm_iv / 100) * T ** .5 if atm_iv else None
        unusual = [{"strike": x["strike"], "type": t, "vol": x[t.lower()]["vol"], "oi": x[t.lower()]["oi"]} for x in rows for t in ("Call", "Put")
                   if x[t.lower()] and x[t.lower()]["vol"] >= 500 and x[t.lower()]["vol"] > 2 * max(x[t.lower()]["oi"], 1)]
        unusual = sorted(unusual, key=lambda u: -u["vol"])[:6]
        pcr = poi / coi if coi else None; notes = []
        if pcr is not None: notes.append(f"Put/Call open-interest ratio {pcr:.2f}: " + ("more puts than calls — hedging or bearish positioning (also a contrarian bullish sign when extreme)" if pcr > 1.2 else "more calls than puts — bullish positioning (crowded optimism if extreme)" if pcr < .7 else "balanced positioning"))
        if maxpain: notes.append(f"Max pain {maxpain:,.2f} ({(maxpain/spot-1)*100:+.1f}% from price): the strike where option buyers lose the most at expiry; price is often pulled toward it into expiry")
        c1, p1 = top("call", 1), top("put", 1)
        if c1: notes.append(f"Largest call open interest at {c1[0]:,.2f} — acts as a resistance / call wall")
        if p1: notes.append(f"Largest put open interest at {p1[0]:,.2f} — acts as a support / put wall")
        if skew is not None: notes.append(f"IV skew (5% OTM put minus 5% OTM call): {skew:+.1f} pts — " + ("puts priced richer: the market is paying for downside protection" if skew > 4 else "calls priced richer: upside demand" if skew < -2 else "roughly symmetric"))
        if em: notes.append(f"Expected move to expiry (1σ): ±{em:,.2f} ({em/spot*100:.1f}%) → {spot-em:,.2f} … {spot+em:,.2f}")
        if unusual: notes.append("Unusual activity (volume above 2× open interest): " + ", ".join(f"{u['strike']:g} {u['type']} ({u['vol']:,} vol)" for u in unusual[:3]))
        return jsonify(symbol=sym, spot=spot, expiry=ch["expirationDate"], days=round((ch["expirationDate"] - now) / 86400, 1),
                       expiries=[{"t": e, "days": round((e - now) / 86400)} for e in exps], rows=near, atm=atm["strike"],
                       summary={"pcr_oi": pcr, "pcr_vol": pvo / cvo if cvo else None, "call_oi": coi, "put_oi": poi, "call_vol": cvo, "put_vol": pvo, "max_pain": maxpain,
                                "call_wall": top("call"), "put_wall": top("put"), "atm_iv": atm_iv, "skew": skew, "move": em, "unusual": unusual}, notes=notes)

    @app.route("/api/analysis")
    def analysis():
        sym = request.args.get("symbol", "").upper()
        try:
            O, H, L, C, V, meta = daily(sym)
        except Exception as e:
            return jsonify(error=f"No price data for {sym}: {e}"), 502
        if len(C) < 60: return jsonify(error="Not enough history for analysis"), 422
        india = sym.endswith((".NS", ".BO")) or sym.startswith("^NSE") or sym.startswith("^BSE")
        with ThreadPoolExecutor(8) as ex:
            f_sm = ex.submit(lambda: summary(sym)); f_news = ex.submit(news_section, sym, meta.get("longName") or meta.get("shortName")); f_soc = ex.submit(social_section, sym)
            f_glob = ex.submit(global_section, india); f_ts = ex.submit(ts_section, sym); f_gk = ex.submit(greeks_section, sym, C, india)
            sm = {}
            try: sm = f_sm.result()
            except Exception: pass
            f_dom = ex.submit(domestic_section, sym, C, india, sm)
            f_val = ex.submit(valuation_section, sym, sm, india)
            sec = {"chart": chart_section(O, H, L, C, V), "breakout": breakout_section(O, H, L, C, V),
                   "financial": fin_section(sm, C[-1]), "company": company_section(sm, C)}
            for k, f in (("news", f_news), ("social", f_soc), ("global", f_glob), ("domestic", f_dom), ("timeseries", f_ts), ("valuation", f_val), ("greeks", f_gk)):
                try: sec[k] = f.result()
                except Exception as e: sec[k] = {"score": 0, "points": [f"unavailable: {e}"], "na": True}
        W = {"chart": .17, "breakout": .10, "news": .06, "social": .03, "financial": .15, "global": .08, "domestic": .08, "company": .11, "timeseries": .09, "valuation": .10, "greeks": .03}
        used = {k: w for k, w in W.items() if not sec[k].get("na")}
        tot = sum(used.values()); score = sum(sec[k]["score"] * w for k, w in used.items()) / tot * 100
        for k in sec: sec[k]["label"] = ("Reference" if k == "greeks" and sec[k].get("greeks") else "No data") if sec[k].get("na") else label(sec[k]["score"]); sec[k]["weight"] = W[k]
        rec = "STRONG BUY" if score >= 40 else "BUY" if score >= 15 else "HOLD / NEUTRAL" if score > -15 else "REDUCE" if score > -40 else "SELL / AVOID"
        agree = sum(1 for k in used if (sec[k]["score"] > .15) == (score > 0) and abs(sec[k]["score"]) > .15)
        conf = "High" if agree >= len(used) * .7 else "Medium" if agree >= len(used) * .45 else "Low"
        px = C[-1]; tr = [max(H[i]-L[i], abs(H[i]-C[i-1]), abs(L[i]-C[i-1])) for i in range(1, len(C))]; atr = sum(tr[-14:]) / 14
        bd = sec["breakout"]["data"]; stop = px - 2 * atr
        if bd.get("support") and bd["support"] * .99 > stop: stop = bd["support"] * .99
        t1 = px + 2 * atr; t2 = bd["resistance"] if bd.get("resistance") and bd["resistance"] > t1 * 1.01 else px + 3.5 * atr
        plan = {"price": px, "entry_zone": [px - .3 * atr, px + .3 * atr], "stop": stop, "target1": t1, "target2": t2,
                "rr": (t1 - px) / (px - stop) if px > stop else None, "atr": atr, "horizon": "Swing: 1–4 weeks" if abs(score) >= 15 else "Wait for a clearer setup"}
        pos = [f"{k.title()}: " + sec[k]["points"][0] for k in used if sec[k]["score"] > .3 and sec[k]["points"]]
        neg = [f"{k.title()}: " + sec[k]["points"][0] for k in used if sec[k]["score"] < -.3 and sec[k]["points"]]
        return jsonify(symbol=sym, name=meta.get("longName") or meta.get("shortName"), currency=meta.get("currency"), region="India" if india else "Global/US",
                       score=score, recommendation=rec, confidence=conf, sections=sec, plan=plan, bullish=pos, bearish=neg,
                       generated=time.strftime("%Y-%m-%d %H:%M:%S"))
