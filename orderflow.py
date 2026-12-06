"""Live order-flow estimation from intraday bars (free data has no Level-2 book, so flow is a volume-weighted proxy)."""
import statistics, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from flask import jsonify, request

def register(app, yget, members_of):
    cache = {}

    @app.route("/api/orderflow")
    def orderflow():
        name = request.args.get("name", "NIFTY 50"); top = int(request.args.get("top", 24))
        key = (name, top)
        if key in cache and time.time() - cache[key][0] < 15: return jsonify(cache[key][1])
        try: members = members_of(name)
        except Exception as e: return jsonify(error=str(e)), 502
        def one(m):
            sym, nm, ind = m
            try:
                d = yget(f"/v8/finance/chart/{quote(sym)}", {"interval": "5m", "range": "1d"}, ttl=12)
                res = d["chart"]["result"][0]; q = res["indicators"]["quote"][0]; ts = res.get("timestamp") or []
                bars = [(ts[i], q["open"][i], q["close"][i], q["volume"][i] or 0) for i in range(len(ts))
                        if q["open"][i] is not None and q["close"][i] is not None]
                if len(bars) < 6: return None
                val = [v * c for _, o, c, v in bars]; sgn = [1 if c >= o else -1 for _, o, c, v in bars]
                med = statistics.median([v for *_, v in bars]) or 1
                buy = sum(x for x, s in zip(val, sgn) if s > 0); sell = sum(x for x, s in zip(val, sgn) if s < 0)
                last = bars[-6:]; recent = sum(v * c * (1 if c >= o else -1) for _, o, c, v in last)
                blocks = [{"t": t, "x": round(v / med, 1), "value": v * c, "side": "BUY" if c >= o else "SELL", "price": c}
                          for t, o, c, v in bars if v >= 3 * med and v > 0][-4:]
                prev = res["meta"].get("chartPreviousClose") or bars[0][1]
                return {"symbol": sym, "name": nm, "sector": ind or "Stocks", "price": bars[-1][2], "chg": (bars[-1][2] / prev - 1) * 100,
                        "traded": buy + sell, "buy": buy, "sell": sell, "net": buy - sell, "recent": recent, "buy_pct": buy / (buy + sell or 1) * 100,
                        "blocks": blocks, "last_t": bars[-1][0]}
            except Exception: return None
        with ThreadPoolExecutor(24) as ex: items = [r for r in ex.map(one, members) if r]
        items.sort(key=lambda x: -x["traded"]); items = items[:top]
        sec = {}
        for it in items:
            s = sec.setdefault(it["sector"], {"sector": it["sector"], "net": 0, "buy": 0, "sell": 0, "traded": 0, "n": 0}); s["net"] += it["net"]; s["buy"] += it["buy"]; s["sell"] += it["sell"]; s["traded"] += it["traded"]; s["n"] += 1
        events = sorted(({**b, "symbol": it["symbol"], "name": it["name"]} for it in items for b in it["blocks"]), key=lambda e: -e["t"])[:25]
        tot = sum(i["traded"] for i in items) or 1; net = sum(i["net"] for i in items)
        out = {"items": items, "sectors": list(sec.values()), "events": events, "net": net, "buy": sum(i["buy"] for i in items), "sell": sum(i["sell"] for i in items), "traded": tot,
               "inr": name.startswith("NIFTY") or name == "SENSEX", "generated": time.time()}
        cache[key] = (time.time(), out); return jsonify(out)
