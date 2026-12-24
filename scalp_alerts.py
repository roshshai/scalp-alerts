"""
Multi-timeframe trend-pullback scalping alerts -> Telegram (gold, silver, BTC).

Rules (as backtested, Dec 2026):
  4H bias   last completed 4H candle: close > EMA50 and EMA9 > EMA21 -> longs only; reverse -> shorts only; else no trade.
  1H zone   the 15m pullback extreme (6 candles) is within 0.5 x ATR(1H) of the 1H EMA21, intraday VWAP, or previous
            day high/low; price not extended (within 1.5 x ATR(1H) of the 1H EMA21).
  15m       RSI(14) reset into 40-55 (longs) / 45-60 (shorts) in the last 4 candles; the candle holds the pullback low/high.
  5m        engulfing, pin bar, or break of the last 3 candles in the trend direction -> enter on the candle close.
  Stop      beyond the 6-candle swing + 0.2 x ATR(5m).
  Exits     half at 1:1, rest at 1:1.5 or when a 5m candle closes back through EMA21; time stop 60 minutes.
  Sessions  (IST) gold/silver 12:30-16:30 and 18:00-22:30 Mon-Fri; BTC 18:30-21:30.
  Limits    per asset per day: max 3 trades, stop after 2 losses or -3R (= -1.5% at 0.5% risk).
Not automated: news filter (CPI/FOMC/NFP), spread check, BTC funding/liquidations. Check these yourself.

Educational tool only, not financial advice. Backtest: 150 trades in 60 days, 55% win, +0.04R per trade after
realistic spreads (+0.14R before costs; negative with higher costs). Paper-trade 50+ trades first.
"""
import csv
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import yfinance as yf

# ───────────────────────────── Shared helpers (data, Telegram, spot gap) ─────────────────────────────
ASSETS = {
    "XAUUSD": ("GC=F", "metal"),     # COMEX gold futures (trades a few dollars above spot)
    "XAGUSD": ("SI=F", "metal"),     # COMEX silver futures
    "BTCUSD": ("BTC-USD", "crypto"),
}


TIMEFRAMES = {
    #        Yahoo interval, history, bar seconds, mode, higher timeframe
    "5m":  ("5m", "60d", 300, "Active", "60"),
    "15m": ("15m", "60d", 900, "Intraday", "60"),
    "1h":  ("60m", "730d", 3600, "Standard", "D"),
}


IST = 19800          # IST offset in seconds


def fetch(interval, period, symbols):
    """Download OHLCV for several symbols in one request. Returns {symbol: DataFrame}."""
    for attempt in range(3):
        try:
            raw = yf.download(symbols, period=period, interval=interval, group_by="ticker",
                              auto_adjust=False, progress=False, threads=False)
            out = {}
            for s in symbols:
                try:
                    df = raw[s].dropna(subset=["Open", "High", "Low", "Close"])
                except KeyError:
                    continue
                if len(df):
                    out[s] = df
            if out:
                for s in [s for s in symbols if s not in out]:   # retry anything the batch left out
                    for retry in range(2):
                        time.sleep(3)
                        try:
                            df = yf.download(s, period=period, interval=interval, auto_adjust=False,
                                             progress=False, multi_level_index=False)
                            df = df.dropna(subset=["Open", "High", "Low", "Close"])
                            if len(df):
                                out[s] = df
                                break
                        except Exception as e:
                            print(f"retry {s} {interval} failed: {e}", file=sys.stderr)
                return out
        except Exception as e:  # network hiccup / rate limit
            print(f"download {interval} attempt {attempt + 1} failed: {e}", file=sys.stderr)
        time.sleep(5 * (attempt + 1))
    return {}


def to_arrays(df, bar_sec, now_ts):
    t = (df.index.tz_convert("UTC") if df.index.tz is not None else df.index.tz_localize("UTC"))
    t = np.array([int(x.timestamp()) for x in t])
    keep = t + bar_sec <= now_ts            # closed bars only
    vol = df["Volume"].fillna(0).to_numpy(float) if "Volume" in df else np.zeros(len(df))
    o = df["Open"].to_numpy(float)[keep]
    h = df["High"].to_numpy(float)[keep]
    l = df["Low"].to_numpy(float)[keep]
    c = df["Close"].to_numpy(float)[keep]
    # Bad-tick filter: cap wicks on candles whose range is > 8x the typical range of the last 50 candles
    rng = h - l
    typical = pd.Series(rng).rolling(50, min_periods=10).median().shift(1).bfill().to_numpy()
    bad = rng > 8 * np.maximum(typical, 1e-12)
    body_hi, body_lo = np.maximum(o, c), np.minimum(o, c)
    h = np.where(bad, np.minimum(h, body_hi + 2 * typical), h)
    l = np.where(bad, np.maximum(l, body_lo - 2 * typical), l)
    return {"t": t[keep], "o": o, "h": h, "l": l, "c": c, "v": vol[keep]}


def ema(x, n):
    return pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy()


def rma(x, n):
    return pd.Series(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy()


def in_session(kind, ts):
    m = ((ts + IST) % 86400) // 60
    wd = ((ts + IST) // 86400 + 4) % 7          # 0 = Sunday
    if kind == "metal":
        return 750 <= m < 1290 and 1 <= wd <= 5   # 12:30-21:30 IST, Mon-Fri
    if kind == "index":
        return 570 <= m < 900                     # 09:30-15:00 IST
    return True


def fmt(x):
    return f"{x:,.2f}"


def ist(ts):
    return datetime.fromtimestamp(ts + IST, tz=timezone.utc).strftime("%d %b %H:%M IST")


def send(text):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[dry run]\n" + text + "\n")
        return True
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
                return r.status == 200
        except Exception as e:
            detail = ""
            try:
                detail = " - " + e.read().decode()[:200]          # Telegram's own explanation
            except Exception:
                pass
            print(f"telegram attempt {attempt + 1} failed: {e}{detail}", file=sys.stderr)
            time.sleep(3)
    return False


SPOT_API = {"XAUUSD": ("GC=F", "XAU"), "XAGUSD": ("SI=F", "XAG")}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
      "Accept": "application/json"}


def _get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def spot_price(metal):
    """Spot price for XAU or XAG, trying three free sources in turn. Returns None if all fail."""
    sources = [
        # Swissquote public quote feed: list of platforms, each with bid/ask
        ("swissquote", f"https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/{metal}/USD",
         lambda d: (d[0]["spreadProfilePrices"][0]["bid"] + d[0]["spreadProfilePrices"][0]["ask"]) / 2),
        ("gold-api", f"https://api.gold-api.com/price/{metal}", lambda d: d["price"]),
        ("goldprice.org", "https://data-asg.goldprice.org/dbXRates/USD",
         lambda d: d["items"][0]["xauPrice" if metal == "XAU" else "xagPrice"]),
    ]
    for name, url, pick in sources:
        try:
            v = float(pick(_get_json(url)))
            if v > 0:
                return v
        except Exception as e:
            print(f"spot {metal} via {name} failed: {e}", file=sys.stderr)
    return None


def spot_gaps():
    """Current futures-minus-spot gap for gold and silver, e.g. {"XAUUSD": 23.4}. Missing on failure."""
    gaps = {}
    try:
        fut = yf.download([f for f, _ in SPOT_API.values()], period="1d", interval="1m",
                          group_by="ticker", auto_adjust=False, progress=False, threads=False)
    except Exception as e:
        print(f"futures quote failed: {e}", file=sys.stderr)
        return gaps
    for name, (fsym, metal) in SPOT_API.items():
        try:
            f_last = float(fut[fsym]["Close"].dropna().iloc[-1])
            spot = spot_price(metal)
            if spot is None:
                continue                          # keep using the saved gap readings
            gap = f_last - spot
            if abs(gap) < 0.03 * spot:            # sanity check: ignore obviously bad quotes
                gaps[name] = gap
        except Exception as e:
            print(f"spot gap {name} failed: {e}", file=sys.stderr)
    return gaps


def smooth_gaps(state, fresh):
    """Keep the last 12 readings per metal and use their median (fetch-timing noise cancels out)."""
    hist = state.setdefault("gap_hist", {})
    out = {}
    for name in SPOT_API:
        h = hist.get(name, [])
        if name in fresh:
            h = (h + [round(fresh[name], 3)])[-12:]
        hist[name] = h
        if h:
            out[name] = float(np.median(h))
    return out


def spot_block(name, levels, gaps):
    if name not in gaps or not levels:
        return ""
    g = gaps[name]
    lines = "\n".join(f"{k} {fmt(v - g)}" for k, v in levels.items())
    return (f"\n\nSpot {name} equivalent (futures {g:+.2f} vs spot):\n{lines}")


STATE_FILE = "ema_state.json"
LOG_FILE = "ema_signals_log.csv"
STOP_SWING = 5
STOP_ATR = 1.0
TARGET_R = 3.0
DEFAULT_TIMEFRAMES = "15m,1h"      # backtest: 1H +0.12R/trade, 15m about breakeven, 5m lost money
HEARTBEAT_HOUR_IST = 9             # daily "still running" message after 09:00 IST


# ───────────────────────────── Scalping strategy ─────────────────────────────
STATE_FILE = "scalp_state.json"
LOG_FILE = "scalp_signals_log.csv"
BAR = 300
TIME_STOP_BARS = 12             # 60 minutes
TARGET2_R = 1.5
REPLAY_DAYS = 2
HEARTBEAT_HOUR_IST = 9


def ind(o, h, l, c):
    prev = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(abs(h - prev), abs(l - prev)))
    ch = np.diff(c, prepend=c[0])
    ru, rd = rma(np.maximum(ch, 0), 14), rma(np.maximum(-ch, 0), 14)
    rsi = np.where(rd == 0, 100.0, 100 - 100 / (1 + ru / np.where(rd == 0, 1, rd)))
    return {"o": o, "h": h, "l": l, "c": c, "e9": ema(c, 9), "e21": ema(c, 21), "e50": ema(c, 50), "atr": rma(tr, 14), "rsi": rsi}


def aggregate(t, o, h, l, c, sec):
    k = t // sec
    df = pd.DataFrame({"k": k, "o": o, "h": h, "l": l, "c": c})
    g = df.groupby("k", sort=True).agg(o=("o", "first"), h=("h", "max"), l=("l", "min"), c=("c", "last"))
    keys = g.index.to_numpy()
    return keys, ind(g["o"].to_numpy(), g["h"].to_numpy(), g["l"].to_numpy(), g["c"].to_numpy())


def session_ok(name, t):
    m = ((t + IST) % 86400) // 60
    wd = ((t + IST) // 86400 + 4) % 7
    if name == "BTCUSD":
        return 1110 <= m < 1290
    if not 1 <= wd <= 5:
        return False
    return 750 <= m < 990 or 1080 <= m < 1350


def replay(name, d, start_ts):
    T, O, H, L, C, V = d["t"], d["o"], d["h"], d["l"], d["c"], d["v"]
    n = len(T)
    m5 = ind(O, H, L, C)
    tf = {}
    for label, sec in (("4h", 14400), ("1h", 3600), ("15m", 900)):
        keys, I = aggregate(T, O, H, L, C, sec)
        tf[label] = (keys, I, sec)

    def done(label, t):
        keys, _, sec = tf[label]
        j = int(np.searchsorted(keys, t // sec))
        if j >= len(keys) or keys[j] != t // sec:
            return -1
        return j if (t + BAR) // sec > t // sec else j - 1

    # intraday VWAP and previous day high/low (UTC days)
    vw, pdh, pdl = np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)
    day, cpv, cv, dh, dl, ph, pl = -1, 0.0, 0.0, -np.inf, np.inf, np.nan, np.nan
    for i in range(n):
        dd = int(T[i]) // 86400
        if dd != day:
            if day >= 0:
                ph, pl = dh, dl
            day, cpv, cv, dh, dl = dd, 0.0, 0.0, -np.inf, np.inf
        dh, dl = max(dh, H[i]), min(dl, L[i])
        cpv += (H[i] + L[i] + C[i]) / 3 * V[i]
        cv += V[i]
        vw[i] = cpv / cv if cv > 0 else np.nan
        pdh[i], pdl[i] = ph, pl

    ev, pos, bias_now = [], None, 0
    day_k, trades, losses, day_r = None, 0, 0, 0.0

    def add(i, kind, text, levels=None, key="", res=None):
        ts = int(T[i]) + BAR
        ev.append((ts, f"{name}|{kind}|{ts}|{key}", kind, text, levels or {}, res))

    first = max(300, int(np.searchsorted(T, start_ts)))
    for i in range(first, n):
        t = int(T[i])
        dk = (t + IST) // 86400
        if dk != day_k:
            day_k, trades, losses, day_r = dk, 0, 0, 0.0
        if pos:
            s, x, why = pos["d"], None, ""
            if (L[i] <= pos["sl"]) if s > 0 else (H[i] >= pos["sl"]):
                x, why = (min(O[i], pos["sl"]) if s > 0 else max(O[i], pos["sl"])), "stop loss"
            else:
                if not pos["p1"] and ((H[i] >= pos["t1"]) if s > 0 else (L[i] <= pos["t1"])):
                    pos["p1"], pos["real"] = True, 0.5
                    add(i, "PARTIAL", f"TP1 1:1 HIT {name} scalp at {fmt(pos['t1'])}\nClose half (+0.5R banked).\n"
                        f"Rest: target 1:1.5 {fmt(pos['t2'])} or exit on a 5m close back through EMA21. Stop stays {fmt(pos['sl'])}.",
                        {"TP1": pos["t1"]}, key=str(int(T[pos["i"]])))
                if (H[i] >= pos["t2"]) if s > 0 else (L[i] <= pos["t2"]):
                    x, why = pos["t2"], "1:1.5 target"
                elif pos["p1"] and ((C[i] < m5["e21"][i]) if s > 0 else (C[i] > m5["e21"][i])):
                    x, why = float(C[i]), "trail (5m close through EMA21)"
                elif i - pos["i"] >= TIME_STOP_BARS:
                    x, why = float(C[i]), "60-minute time stop"
            if x is not None:
                rem = 0.5 if pos["p1"] else 1.0
                r = pos["real"] + rem * s * (x - pos["e"]) / pos["R"]
                day_r += r
                losses += r < 0
                add(i, "EXIT", f"EXIT {name} scalp {'LONG' if s > 0 else 'SHORT'}\nClosed at {fmt(x)} by {why}.\nResult: {r:+.2f}R (before costs)",
                    {"Closed at": x}, key=str(int(T[pos["i"]])), res=r)
                pos = None
            continue
        j4, j1, j15 = done("4h", t), done("1h", t), done("15m", t)
        if j4 < 55 or j1 < 30 or j15 < 30:
            continue
        I4, I1, I15 = tf["4h"][1], tf["1h"][1], tf["15m"][1]
        bias = 1 if (I4["c"][j4] > I4["e50"][j4] and I4["e9"][j4] > I4["e21"][j4]) else \
            (-1 if (I4["c"][j4] < I4["e50"][j4] and I4["e9"][j4] < I4["e21"][j4]) else 0)
        bias_now = bias
        if not bias or not session_ok(name, t) or trades >= 3 or losses >= 2 or day_r <= -3:
            continue
        a1, e21h = I1["atr"][j1], I1["e21"][j1]
        if abs(C[i] - e21h) > 1.5 * a1:
            continue
        pl15, ph15 = I15["l"][j15 - 5:j15 + 1].min(), I15["h"][j15 - 5:j15 + 1].max()
        ext = pl15 if bias > 0 else ph15
        zone = None
        for zname, z in (("1H EMA21", e21h), ("VWAP", vw[i]), ("previous day high", pdh[i]), ("previous day low", pdl[i])):
            if not np.isnan(z) and abs(ext - z) <= 0.5 * a1:
                zone = zname
                break
        if not zone:
            continue
        r4 = I15["rsi"][j15 - 3:j15 + 1]
        if bias > 0:
            if not (40 <= r4.min() <= 55 and I15["l"][j15] >= pl15 and I15["l"][j15] >= I15["l"][j15 - 5:j15].min() and I15["c"][j15] > I15["e21"][j15]):
                continue
        else:
            if not (45 <= r4.max() <= 60 and I15["h"][j15] <= I15["h"][j15 - 5:j15].max()):
                continue
        body, rng = abs(C[i] - O[i]), H[i] - L[i]
        if bias > 0:
            engulf = C[i] > O[i] and C[i - 1] < O[i - 1] and C[i] >= O[i - 1] and O[i] <= C[i - 1]
            pin = rng > 0 and min(O[i], C[i]) - L[i] >= 2 * body and C[i] >= L[i] + 0.66 * rng
            brk = C[i] > max(H[i - 1], H[i - 2], H[i - 3])
        else:
            engulf = C[i] < O[i] and C[i - 1] > O[i - 1] and C[i] <= O[i - 1] and O[i] >= C[i - 1]
            pin = rng > 0 and H[i] - max(O[i], C[i]) >= 2 * body and C[i] <= L[i] + 0.34 * rng
            brk = C[i] < min(L[i - 1], L[i - 2], L[i - 3])
        if not (engulf or pin or brk):
            continue
        trig = "engulfing" if engulf else ("pin bar" if pin else "break of minor swing")
        a5, e = m5["atr"][i], float(C[i])
        sl = float(L[i - 5:i + 1].min() - 0.2 * a5) if bias > 0 else float(H[i - 5:i + 1].max() + 0.2 * a5)
        R = bias * (e - sl)
        if R <= 0:
            continue
        pos = {"d": bias, "e": e, "sl": sl, "R": R, "t1": e + bias * R, "t2": e + bias * TARGET2_R * R, "p1": False, "real": 0.0, "i": i}
        trades += 1
        add(i, "SIGNAL", f"{'BUY' if bias > 0 else 'SELL'} {name} (5m scalp)\nEntry {fmt(e)} (on this candle's close)\nSL {fmt(sl)}\n"
            f"TP1 1:1 {fmt(pos['t1'])} (close half)\nTP2 1:1.5 {fmt(pos['t2'])}, or trail the rest below the 5m EMA21\n"
            f"Time stop: {ist(int(T[i]) + BAR * (TIME_STOP_BARS + 1))}\n"
            f"Why: 4H {'bullish' if bias > 0 else 'bearish'}; 15m pullback held at {zone}; RSI reset {(r4.min() if bias > 0 else r4.max()):.0f}; 5m {trig}.\n"
            "Check: no CPI/FOMC/NFP within 15 min, normal spread. Risk 0.25-0.5%.",
            {"Entry": e, "SL": sl, "TP1": pos["t1"], "TP2": pos["t2"]}, key=str(int(T[i])))
    open_txt = None
    if pos:
        open_txt = f"{name}: {'LONG' if pos['d'] > 0 else 'SHORT'} from {fmt(pos['e'])}, SL {fmt(pos['sl'])}{', TP1 hit' if pos['p1'] else ''}"
    return ev, open_txt, bias_now


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sent": [], "gap_hist": {}}


def save_state(s):
    s["sent"] = s.get("sent", [])[-2000:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)


def log_row(ts, asset, kind, text):
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_ist", "asset", "event", "details"])
        w.writerow([ist(ts), asset, kind, text.replace("\n", " | ")])


def main():
    now = int(time.time())
    state = load_state()
    first = "started" not in state
    gaps = smooth_gaps(state, spot_gaps())
    sent = set(state.get("sent", []))
    data = fetch("5m", "60d", [s for s, _ in ASSETS.values()])
    outbox, errors, active, biases = [], [], [], []
    for name, (sym, kind) in ASSETS.items():
        if sym not in data:
            errors.append(name)
            continue
        try:
            events, open_txt, bias = replay(name, to_arrays(data[sym], BAR, now), now - REPLAY_DAYS * 86400)
        except Exception as e:
            print(f"{name} failed: {e}", file=sys.stderr)
            errors.append(name)
            continue
        biases.append(f"{name} {'long only' if bias > 0 else 'short only' if bias < 0 else 'no trade (choppy)'}")
        if open_txt:
            active.append(open_txt)
        for ts, eid, kind_ev, text, levels, res in events:
            if eid in sent:
                continue
            sent.add(eid)
            if first or now - ts > 3 * BAR + 1200:
                continue
            outbox.append((ts, name, kind_ev, text + spot_block(name, levels, gaps), res))
    rank = {"EXIT": 0, "PARTIAL": 1, "SIGNAL": 2}
    st = state.setdefault("stats", {"win": 0, "loss": 0, "R": 0.0})
    for ts, name, kind_ev, text, res in sorted(outbox, key=lambda e: (e[0], rank.get(e[2], 9))):
        if send(text):
            log_row(ts, name, kind_ev, text)
            state["since_hb"] = state.get("since_hb", 0) + 1
            if res is not None:
                st["win" if res > 0 else "loss"] += 1
                st["R"] = round(st["R"] + res, 2)
    state["sent"] = list(sent)
    if first:
        state["started"] = now
        send("Scalping alerts started (gold, silver, BTC; 5m entries with 4H/1H/15m filters).\n"
             "You'll get: BUY/SELL with entry, SL, TP1 1:1, TP2 1:1.5 and time stop -> TP1 hit -> exit.\n"
             "No news filter: skip trades 15 min around CPI/FOMC/NFP yourself. Risk 0.25-0.5% per trade.")
    today = datetime.fromtimestamp(now + IST, tz=timezone.utc)
    if not first and today.hour >= HEARTBEAT_HOUR_IST and state.get("last_hb") != today.strftime("%Y-%m-%d"):
        msg = (f"Scalping alerts running ({today.strftime('%d %b')}).\n4H bias: " + "; ".join(biases)
               + f"\nAlerts since last check-in: {state.get('since_hb', 0)}\n"
               + ("Open:\n" + "\n".join(active) if active else "No open trades.")
               + f"\nResults so far: {st['win']} profit / {st['loss']} loss, {st['R']:+.1f}R (before costs)"
               + (f"\nData problems: {', '.join(errors)}" if errors else ""))
        if send(msg):
            state["last_hb"], state["since_hb"] = today.strftime("%Y-%m-%d"), 0
    save_state(state)
    if errors:
        print("Data unavailable for: " + ", ".join(errors), file=sys.stderr)


if __name__ == "__main__":
    main()
