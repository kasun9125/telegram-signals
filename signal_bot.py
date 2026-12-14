#!/usr/bin/env python3
"""
Signal Desk Telegram bot — runs on GitHub Actions every ~15 minutes.
Checks the positive-verdict signal streams from both desks and sends a
Telegram message when a NEW signal fires. Pure stdlib, no dependencies.

Setup: add repo secrets TG_TOKEN (bot token from @BotFather) and
TG_CHAT_ID (your channel/chat id). State is kept in state.json (committed).
"""
import json, os, time, urllib.request, urllib.parse

CONFIG = {"balance_eur": 38.0, "risk_pct": 0.5, "fx": 1.08}
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
TEST_MODE = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

TFMS = {"1D": 86400000, "4H": 14400000, "3H": 10800000, "2H": 7200000, "1H": 3600000}
STREAMS = [
    {"market": "BTCUSDT", "label": "BTC",    "strat": "breakout", "tf": "4H", "dec": 1, "unit": "BTC"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "breakout", "tf": "3H", "dec": 2, "unit": "oz"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "breakout", "tf": "2H", "dec": 2, "unit": "oz"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "breakout", "tf": "1H", "dec": 2, "unit": "oz"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "turtle",   "tf": "4H", "dec": 2, "unit": "oz"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "turtle",   "tf": "3H", "dec": 2, "unit": "oz"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "turtle",   "tf": "2H", "dec": 2, "unit": "oz"},
    {"market": "XAUUSD",  "label": "GOLD",   "strat": "turtle",   "tf": "1H", "dec": 2, "unit": "oz"},
    {"market": "NAS100",  "label": "NAS100", "strat": "turtle",   "tf": "1D", "dec": 1, "unit": "contracts", "small": True},
]

def get_json(url, timeout=25, headers=None):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def binance_klines(symbol, interval, limit=600):
    url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}"
    rows = get_json(url)
    out = [{"t": int(r[0]), "open": float(r[1]), "high": float(r[2]),
            "low": float(r[3]), "close": float(r[4]), "vol": float(r[5])} for r in rows]
    return out

def yahoo_chart(symbol, interval, rng):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval={interval}&range={rng}"
    j = get_json(url)
    res = j["chart"]["result"][0]
    ts, q = res["timestamp"], res["indicators"]["quote"][0]
    out = []
    for i in range(len(ts)):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if o is None or h is None or l is None or c is None:
            continue
        v = q.get("volume", [None] * len(ts))[i] or 0
        out.append({"t": ts[i] * 1000, "open": o, "high": h, "low": l, "close": c, "vol": v})
    return out

YMAP = {"1D": ("1d", "1y"), "4H": ("1h", "3mo"), "3H": ("1h", "3mo"), "2H": ("1h", "3mo"), "1H": ("1h", "3mo")}
BMAP = {"1D": "1d", "4H": "4h", "3H": "1h", "2H": "1h", "1H": "1h"}

def get_bars(market, tf):
    """Returns completed bars for the requested timeframe."""
    if market == "BTCUSDT":
        bars = binance_klines("BTCUSDT", BMAP[tf], 600)
        return resample(bars, TFMS[tf])
    if market == "XAUUSD":
        iv, rng = YMAP[tf]
        try:
            bars = yahoo_chart("XAUUSD=X", iv, rng)
            if len(bars) < 250:
                raise ValueError("short")
            return resample(bars, TFMS[tf])
        except Exception:
            bars = binance_klines("PAXGUSDT", BMAP[tf], 600)  # gold-token fallback
            return resample(bars, TFMS[tf])
    if market == "NAS100":
        bars = yahoo_chart("^NDX", "1d", "1y")
        return resample(bars, TFMS[tf])
    raise ValueError("unknown market")

def resample(bars, step):
    groups, order = {}, []
    for b in bars:
        k = (b["t"] // step) * step
        if k not in groups:
            groups[k] = {"t": k, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "vol": b["vol"]}
            order.append(k)
        else:
            g = groups[k]
            g["high"] = max(g["high"], b["high"]); g["low"] = min(g["low"], b["low"]); g["close"] = b["close"]; g["vol"] += b["vol"]
    now_boundary = (int(time.time() * 1000) // step) * step
    return [groups[k] for k in sorted(order) if k < now_boundary]

def ema(vals, p):
    out = [None] * len(vals)
    if len(vals) < p:
        return out
    k = 2 / (p + 1); s = sum(vals[:p]) / p; out[p - 1] = s
    for i in range(p, len(vals)):
        s = vals[i] * k + s * (1 - k); out[i] = s
    return out

def atr(bars, p=14):
    out = [None] * len(bars); trs = []; pc = None
    for i, b in enumerate(bars):
        tr = (b["high"] - b["low"]) if pc is None else max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc))
        trs.append(tr); pc = b["close"]
        if i == p - 1:
            out[i] = sum(trs[:p]) / p
        elif i >= p:
            out[i] = (out[i - 1] * (p - 1) + tr) / p
    return out

def roll(bars, p, field, fn):
    out = [None] * len(bars)
    for i in range(p - 1, len(bars)):
        out[i] = fn(b[field] for b in bars[i - p + 1:i + 1])
    return out

def vol_ratio(bars, i, p=20):
    if i < p:
        return 1.0
    avg = sum(b["vol"] for b in bars[i - p:i]) / p
    return (bars[i]["vol"] / avg) if avg > 0 else 1.0

def signal_breakout(bars, tf):
    """Donchian-55 breakout + EMA200 trend filter. Stop 2.5xATR, target 2.5R."""
    i = len(bars) - 1
    if i < 201:
        return None
    e = ema([b["close"] for b in bars], 200)
    a = atr(bars, 14)
    hh, ll = roll(bars, 55, "high", max), roll(bars, 55, "low", min)
    b, prev = bars[i], bars[i - 1]
    side = None
    if prev["close"] > e[i - 1] and b["close"] > hh[i - 1]:
        side = "long"
    elif prev["close"] < e[i - 1] and b["close"] < ll[i - 1]:
        side = "short"
    entry = b["close"]; atrv = a[i]
    stop = entry - 2.5 * atrv if side == "long" else (entry + 2.5 * atrv if side == "short" else None)
    risk = abs(entry - stop) if side else None
    target = (entry + 2.5 * risk if side == "long" else entry - 2.5 * risk) if side else None
    mag = max(0.0, ((b["close"] - hh[i - 1]) if side == "long" else (ll[i - 1] - b["close"]) if side == "short" else 0) / atrv) if side else 0
    return {"side": side, "entry": entry, "stop": stop, "target": target, "risk": risk,
            "trail": None, "signal_time": b["t"] + TFMS[tf], "mag": mag, "vol_ratio": vol_ratio(bars, i)}

def signal_turtle(bars, tf):
    """Turtle S1: 20-bar breakout entry, 2xATR stop, opposite 10-bar exit."""
    i = len(bars) - 1
    if i < 34:
        return None
    a = atr(bars, 14)
    hh, ll = roll(bars, 20, "high", max), roll(bars, 20, "low", min)
    xh, xl = roll(bars, 10, "high", max), roll(bars, 10, "low", min)
    b = bars[i]
    side = None
    if b["close"] > hh[i - 1]:
        side = "long"
    elif b["close"] < ll[i - 1]:
        side = "short"
    entry = b["close"]; atrv = a[i]
    stop = entry - 2.0 * atrv if side == "long" else (entry + 2.0 * atrv if side == "short" else None)
    risk = abs(entry - stop) if side else None
    target = (entry + 2 * risk if side == "long" else entry - 2 * risk) if side else None
    trail = (xl[i - 1] if side == "long" else xh[i - 1]) if side else None
    mag = max(0.0, ((b["close"] - hh[i - 1]) if side == "long" else (ll[i - 1] - b["close"]) if side == "short" else 0) / atrv) if side else 0
    return {"side": side, "entry": entry, "stop": stop, "target": target, "risk": risk,
            "trail": trail, "signal_time": b["t"] + TFMS[tf], "mag": mag, "vol_ratio": vol_ratio(bars, i)}

def strength(sig, tf):
    """Same scoring as the website, verdict fixed to 'positive' (bot only watches green streams)."""
    now = int(time.time() * 1000)
    if now - sig["signal_time"] >= TFMS[tf]:
        return 0, "STALE"
    if sig["risk"] / sig["entry"] < 0.0006:
        return 0, "TOO TIGHT"
    sc = 35 + 15 + min(20, sig["mag"] * 25)
    sc += 12 if sig["vol_ratio"] >= 1 else (6 if sig["vol_ratio"] >= 0.8 else 0)
    sc = round(min(100, sc))
    label = "STRONG" if sc >= 70 else ("MODERATE" if sc >= 45 else "WEAK")
    return sc, label

def send(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("Missing TG_TOKEN/TG_CHAT_ID secrets"); return
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": TG_CHAT_ID, "text": text}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20)
        print("sent:", text.splitlines()[0])
    except Exception as ex:
        print("telegram error:", ex)

def fmt(n, d):
    return f"{n:,.{d}f}"

def main():
    state = {}
    if os.path.exists("state.json"):
        try:
            state = json.load(open("state.json"))
        except Exception:
            state = {}
    if TEST_MODE:
        send("✅ Signal Desk bot is online.\nWatching: BTC 4H, Gold 3H/2H/1H + Turtle 4H/3H/2H/1H, NAS100 1D.\nYou will get a message here when a fresh signal fires.")
    for s in STREAMS:
        key = f"{s['market']}-{s['strat']}-{s['tf']}"
        try:
            bars = get_bars(s["market"], s["tf"])
            sig = signal_breakout(bars, s["tf"]) if s["strat"] == "breakout" else signal_turtle(bars, s["tf"])
        except Exception as ex:
            print(key, "data error:", ex)
            continue
        if not sig or not sig["side"]:
            print(key, "no signal")
            continue
        sig_id = f"{sig['side']}-{sig['signal_time']}"
        if state.get(key) == sig_id:
            print(key, "already alerted", sig_id)
            continue
        state[key] = sig_id  # mark seen regardless, so stale signals never spam later
        sc, label = strength(sig, s["tf"])
        if sc == 0 and label == "STALE":
            print(key, "stale, skipped")
            continue
        risk_usd = CONFIG["balance_eur"] * CONFIG["risk_pct"] / 100 * CONFIG["fx"]
        qty = risk_usd / sig["risk"]
        d = s["dec"]
        lines = [
            f"{'🟢' if sig['side'] == 'long' else '🔴'} {s['label']} · {'Donchian' if s['strat'] == 'breakout' else 'Turtle S1'} · {s['tf']}",
            f"Signal: {sig['side'].upper()}" + ("  ⚠️ small sample" if s.get("small") else ""),
            f"Strength: {sc}/100 ({label})",
            f"Entry ref: {fmt(sig['entry'], d)}",
            f"Stop (SL): {fmt(sig['stop'], d)}",
        ]
        if sig["trail"] is not None:
            lines.append(f"TP ref (2R): {fmt(sig['target'], d)}")
            lines.append(f"Trail exit: {fmt(sig['trail'], d)} (opposite 10-bar)")
        else:
            lines.append(f"Target (TP): {fmt(sig['target'], d)}")
        lines += [
            f"Risk: {CONFIG['risk_pct']}% of {CONFIG['balance_eur']:.0f} EUR ≈ {risk_usd:.2f} USD",
            f"Size: {fmt(qty, 5)} {s['unit']}",
            "Signal time (UTC): " + time.strftime("%Y-%m-%d %H:%M", time.gmtime(sig["signal_time"] / 1000)),
            "Checklist before entry. Not financial advice.",
        ]
        send("\n".join(lines))
    json.dump(state, open("state.json", "w"), indent=1)

if __name__ == "__main__":
    main()
