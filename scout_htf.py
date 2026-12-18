"""
Swing Scout - higher-timeframe watchlist (signals only, never trades).

Second, separate strategy next to the M15 Setup Scout. It watches a list of
symbols on the 4-hour and daily charts and sends ONE Telegram message per run,
listing every symbol whose candle just triggered.

THE RULE (long; a short is the mirror image) - only the two averages and the candle:
  1. TREND    the SMA 50 of that timeframe is rising and the candle closes above it.
  2. TRIGGER  the closed candle crosses the MA 7 upwards, with the MA 7 ALREADY rising,
              has a larger body than each of the previous N candles and closes above them.
  STOP   beyond the low of the trigger and the previous N candles + 0.25 ATR of that
         timeframe (floor 0.75 ATR, cap 2.5 ATR).   TARGET 1.1R.

One download per symbol per run: hourly candles from Twelve Data, which the script
itself groups into 4-hour and daily candles on the broker's clock, so the candles
line up with an MT5 chart.

Secrets needed: TWELVEDATA_KEY, TG_BOT_TOKEN, TG_CHAT_ID.
"""
import csv, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def env(name, default):
    v = os.environ.get(name, "")
    return v if v != "" else default


# ---------------- settings (all adjustable in the workflow file) ----------------
SYMBOLS = [s.strip() for s in env(
    "HTF_SYMBOLS",
    "USD/JPY,GBP/USD,EUR/USD,EUR/CAD,AUD/USD,CHF/JPY,XAU/USD,USD/CAD,EUR/AUD,AUD/CHF,CAD/JPY,BTC/USD"
).split(",") if s.strip()]
TIMEFRAMES     = [t.strip().upper() for t in env("HTF_TIMEFRAMES", "H4,D1").split(",") if t.strip()]  # H4 and/or D1
BROKER_TZ      = ZoneInfo(env("BROKER_TZ", "Europe/Helsinki"))   # the clock your MT5 charts use
TREND_MA       = int(env("HTF_TREND_MA", "50"))
TREND_SLOPE    = int(env("HTF_TREND_SLOPE_BARS", "3"))
TRIG_MA        = int(env("HTF_TRIG_MA", "7"))
TRIG_LOOKBACK  = int(env("HTF_TRIG_LOOKBACK", "3"))
BODY_FACTOR    = float(env("HTF_BODY_FACTOR", "1.0"))
BEYOND_WICKS   = env("HTF_CLOSE_BEYOND_WICKS", "1") == "1"
SLOPE_ALREADY  = env("HTF_TRIG_SLOPE_ALREADY", "1") == "1"
ATR_PERIOD     = int(env("HTF_ATR_PERIOD", "14"))
STOP_PAD_ATR   = float(env("HTF_STOP_PAD_ATR", "0.25"))
STOP_FLOOR_ATR = float(env("HTF_STOP_FLOOR_ATR", "0.75"))
STOP_CAP_ATR   = float(env("HTF_STOP_CAP_ATR", "2.50"))
SKIP_WIDE      = env("HTF_SKIP_WIDE_STOP", "1") == "1"
TARGET_R       = float(env("HTF_TARGET_R", "1.10"))
COOLDOWN_BARS  = int(env("HTF_COOLDOWN_BARS", "3"))
TRACK_BARS     = int(env("HTF_TRACK_BARS", "30"))
FRESH_HOURS    = float(env("HTF_FRESH_HOURS", "5"))      # a signal older than this is never sent
PAUSE_SECONDS  = float(env("HTF_PAUSE_SECONDS", "9"))    # free plan allows only a few downloads per minute
STATE_FILE     = "state_htf.json"
HISTORY_FILE   = "history_htf.csv"
TF_HOURS       = {"H4": 4, "D1": 24}
NEED           = TREND_MA + TREND_SLOPE + TRIG_LOOKBACK + 3


# ---------------- data ----------------
def fetch_hourly(symbol, key):
    q = urllib.parse.urlencode({"symbol": symbol, "interval": "1h", "outputsize": 5000,
                                "timezone": "UTC", "order": "ASC", "apikey": key})
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=40) as r:
        data = json.loads(r.read().decode())
    if data.get("status") != "ok":
        raise RuntimeError(str(data.get("message", data))[:160])
    bars = []
    for v in data["values"]:
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        bars.append({"t": t, "o": float(v["open"]), "h": float(v["high"]), "l": float(v["low"]), "c": float(v["close"])})
    bars.sort(key=lambda b: b["t"])
    return bars


def group(hourly, tf, now):
    """Build 4-hour or daily candles on the broker's clock. Returns CLOSED candles only."""
    hrs, out, cur, cur_key = TF_HOURS[tf], [], None, None
    for b in hourly:
        loc = b["t"].astimezone(BROKER_TZ)
        start = loc.replace(hour=(loc.hour // hrs) * hrs if hrs < 24 else 0, minute=0, second=0, microsecond=0)
        if start != cur_key:
            cur_key = start
            cur = {"t": start, "end": start + timedelta(hours=hrs), "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]}
            out.append(cur)
        else:
            cur["h"], cur["l"], cur["c"] = max(cur["h"], b["h"]), min(cur["l"], b["l"]), b["c"]
    return [x for x in out if x["end"] <= now]


def sma(values, period):
    out, s = [None] * len(values), 0.0
    for i, v in enumerate(values):
        s += v
        if i >= period:
            s -= values[i - period]
        if i >= period - 1:
            out[i] = s / period
    return out


def atr_series(bars):
    trs, out = [], [None] * len(bars)
    for i, b in enumerate(bars):
        tr = b["h"] - b["l"] if i == 0 else max(b["h"] - b["l"], abs(b["h"] - bars[i - 1]["c"]), abs(b["l"] - bars[i - 1]["c"]))
        trs.append(tr)
        if len(trs) >= ATR_PERIOD:
            out[i] = sum(trs[-ATR_PERIOD:]) / ATR_PERIOD
    return out


# ---------------- the rule ----------------
def evaluate(sym, tf, bars, ma, tm, atrs, i):
    if i < NEED or ma[i - TREND_SLOPE] is None or atrs[i - 1] is None:
        return None
    b = bars[i]
    o, c = b["o"], b["c"]
    d = 1 if c > o else (-1 if c < o else 0)
    if d == 0:
        return None
    atr = atrs[i - 1]
    if d * (ma[i] - ma[i - TREND_SLOPE]) <= 0:            # SMA 50 sloping the trade's way
        return None
    if d * (c - ma[i]) <= 0:                               # close on the trend side of it
        return None
    if not ((o <= tm[i] < c) if d > 0 else (o >= tm[i] > c)):   # candle crosses the MA 7
        return None
    if d * (tm[i] - tm[i - 1]) <= 0:                       # MA 7 in line...
        return None
    if SLOPE_ALREADY and d * (tm[i - 1] - tm[i - 2]) <= 0:  # ...and already so before this candle
        return None
    body = abs(c - o)
    ext = b["l"] if d > 0 else b["h"]
    for k in range(1, TRIG_LOOKBACK + 1):
        p = bars[i - k]
        if body <= abs(p["c"] - p["o"]) * BODY_FACTOR:     # larger than each previous candle
            return None
        if d > 0:
            lim = p["h"] if BEYOND_WICKS else max(p["o"], p["c"])
            ext = min(ext, p["l"])
        else:
            lim = p["l"] if BEYOND_WICKS else min(p["o"], p["c"])
            ext = max(ext, p["h"])
        if d * (c - lim) <= 0:                             # and closes beyond them
            return None
    dist = max(d * (c - (ext - d * STOP_PAD_ATR * atr)), STOP_FLOOR_ATR * atr)
    if dist > STOP_CAP_ATR * atr:
        if SKIP_WIDE:
            return None
        dist = STOP_CAP_ATR * atr
    return {"sym": sym, "tf": tf, "i": i, "t": b["end"], "dir": d, "entry": c, "sl": c - d * dist,
            "tp": c + d * TARGET_R * dist, "stop_atr": dist / atr, "score": abs(c - ma[i]) / atr,
            "muted": False, "note": ""}


def outcome(bars, sig):
    risk = abs(sig["entry"] - sig["sl"])
    res, r, mfe, mae = "OPEN", 0.0, 0.0, 0.0
    last = min(len(bars) - 1, sig["i"] + TRACK_BARS)
    for k in range(sig["i"] + 1, last + 1):
        p = bars[k]
        fav = (p["h"] - sig["entry"]) if sig["dir"] > 0 else (sig["entry"] - p["l"])
        adv = (sig["entry"] - p["l"]) if sig["dir"] > 0 else (p["h"] - sig["entry"])
        mae = max(mae, adv / risk)
        if adv >= risk:                      # stop checked first: the cautious reading
            res, r = "SL", -1.0
            break
        mfe = max(mfe, fav / risk)
        if fav >= TARGET_R * risk:
            res, r = "TP", TARGET_R
            break
    else:
        if last > sig["i"]:
            r = sig["dir"] * (bars[last]["c"] - sig["entry"]) / risk
            if last - sig["i"] >= TRACK_BARS:
                res = "EXPIRED"
    sig.update(res=res, r=r, mfe=mfe, mae=mae)


def scan(sym, tf, bars):
    closes = [b["c"] for b in bars]
    ma, tm, atrs = sma(closes, TREND_MA), sma(closes, TRIG_MA), atr_series(bars)
    out, last = [], {}
    for i in range(NEED, len(bars)):
        s = evaluate(sym, tf, bars, ma, tm, atrs, i)
        if not s:
            continue
        outcome(bars, s)
        if s["dir"] in last and i - last[s["dir"]] < COOLDOWN_BARS:
            s["muted"], s["note"] = True, "repeat within cooldown"
        else:
            last[s["dir"]] = i
        out.append(s)
    return out


# ---------------- output ----------------
def fmt(sym, price):
    s = sym.upper()
    if "/" not in s:
        return f"{price:.1f}"
    if s.startswith("XAU") or s.startswith("BTC"):
        return f"{price:.2f}"
    return f"{price:.3f}" if "JPY" in s else f"{price:.5f}"


def dist_text(sym, d):
    s = sym.upper()
    if "/" in s and not s.startswith("XAU") and not s.startswith("BTC"):
        return f"{d / (0.01 if 'JPY' in s else 0.0001):.0f} pips"
    return fmt(sym, d)


def line(s):
    side = "BUY" if s["dir"] > 0 else "SELL"
    return (f"{s['tf']} {side} {s['sym']}  at {fmt(s['sym'], s['entry'])}\n"
            f"   stop {fmt(s['sym'], s['sl'])} ({dist_text(s['sym'], abs(s['entry'] - s['sl']))}, {s['stop_atr']:.1f} ATR)"
            f"  target {fmt(s['sym'], s['tp'])} ({TARGET_R:.1f}R)")


def telegram(text):
    token, chat = os.environ.get("TG_BOT_TOKEN", ""), os.environ.get("TG_CHAT_ID", "")
    if not token or not chat:
        print("Telegram secrets missing - message not sent:\n" + text)
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20) as r:
        return r.status == 200


def write_history(sigs):
    with open(HISTORY_FILE, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["candle_close_broker", "timeframe", "symbol", "side", "entry", "stop", "target",
                    "stop_ATR", "result", "R", "best_R", "worst_R", "sent", "note"])
        for s in sorted(sigs, key=lambda x: x["t"]):
            w.writerow([f"{s['t']:%Y-%m-%d %H:%M}", s["tf"], s["sym"], "BUY" if s["dir"] > 0 else "SELL",
                        fmt(s["sym"], s["entry"]), fmt(s["sym"], s["sl"]), fmt(s["sym"], s["tp"]), f"{s['stop_atr']:.2f}",
                        s["res"], f"{s['r']:.2f}", f"{s['mfe']:.2f}", f"{-s['mae']:.2f}",
                        "no" if s["muted"] else "yes", s["note"]])


def main():
    test = os.environ.get("TEST_MESSAGE", "") == "1"
    now = datetime.now(timezone.utc)
    local = now.astimezone(BROKER_TZ)
    # The schedule wakes the script every hour; it only downloads just after a 4-hour candle has closed.
    if not test and local.hour % 4 > 1:
        print(f"Broker time {local:%H:%M}: no 4-hour candle has just closed. Nothing to do.")
        return
    key = os.environ.get("TWELVEDATA_KEY", "")
    if not key:
        sys.exit("TWELVEDATA_KEY secret is missing")

    sigs, good, bad = [], [], []
    for n, sym in enumerate(SYMBOLS):
        if n:
            time.sleep(PAUSE_SECONDS)
        try:
            hourly = fetch_hourly(sym, key)
        except Exception as e:               # one symbol failing must not stop the others
            print(f"{sym}: no data - {e}")
            bad.append(sym)
            continue
        good.append(sym)
        for tf in TIMEFRAMES:
            if tf not in TF_HOURS:
                continue
            bars = group(hourly, tf, now)
            found = scan(sym, tf, bars)
            sigs += found
            print(f"{sym} {tf}: {len(bars)} closed candles, {sum(not s['muted'] for s in found)} past signals")

    if test:
        telegram("Swing Scout is connected.\nData OK: " + (", ".join(good) or "none")
                 + ("\nNO DATA (not on the free plan, or wrong name): " + ", ".join(bad) if bad else ""))

    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {"sent": []}
    fresh = []
    for s in sorted(sigs, key=lambda x: (x["tf"], -x["score"])):
        sid = f"{s['sym']}|{s['tf']}|{s['t']:%Y-%m-%d %H:%M}|{s['dir']}"
        if s["muted"] or sid in state["sent"] or now - s["t"] > timedelta(hours=FRESH_HOURS):
            continue
        fresh.append(s)
        state["sent"] = (state["sent"] + [sid])[-400:]
    if fresh:
        text = f"SWING SETUPS, candle closed {fresh[0]['t']:%H:%M} broker\n\n" + "\n".join(line(s) for s in fresh)
        text += "\n\n(online data, not your broker's - check the levels on your chart)"
        print(text)
        telegram(text)

    sent = [s for s in sigs if not s["muted"]]
    for tf in TIMEFRAMES:
        x = [s for s in sent if s["tf"] == tf]
        tp = sum(s["res"] == "TP" for s in x); sl = sum(s["res"] == "SL" for s in x)
        print(f"History {tf}: {len(x)} signals | {tp} target, {sl} stop, {len(x) - tp - sl} open/expired | "
              f"net {sum(s['r'] for s in x):+.1f}R (spread not included)")
    if fresh or test or not os.path.exists(HISTORY_FILE):
        write_history(sigs)
        json.dump(state, open(STATE_FILE, "w"), indent=1)


if __name__ == "__main__":
    main()
