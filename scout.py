"""
M15 Setup Scout - online version (signals only, never trades).

Runs on a schedule (GitHub Actions), downloads 15-minute candles from
Twelve Data, applies the same rule as the MT5 "M15 Setup Scout" and sends
ONE Telegram message per signal.

THE SETUP (long; a short is the mirror image)
  1. BIAS     price is above the day's open.
  2. TREND    the SMA 50 is rising and price closes above it.
  3. LOCATION price is at the SMA 50: a flat BASE on it, or a RETEST after an impulse.
  4. TRIGGER  a closed candle that crosses the MA 7 upwards, with the MA 7 ALREADY
              rising, a body larger than each of the previous N candles, closing above them.
  5. STOP     beyond the base / pullback extreme + 0.25 ATR(H1), floor 1.0, cap 1.5 ATR.
              TARGET 1.1R.
  6. SIZE     week's open agrees = FULL, otherwise HALF.

Settings are read from environment variables (set in the workflow file).
Secrets needed: TWELVEDATA_KEY, TG_BOT_TOKEN, TG_CHAT_ID.
"""
import csv, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def env(name, default):
    v = os.environ.get(name, "")
    return v if v != "" else default


# ---------------- settings (all adjustable) ----------------
SYMBOLS        = [s.strip() for s in env("SYMBOLS", "EUR/USD").split(",") if s.strip()]
CLUSTER        = [s.strip() for s in env("CLUSTER", "EUR/USD,GBP/USD,AUD/USD").split(",") if s.strip()]
BROKER_TZ      = ZoneInfo(env("BROKER_TZ", "Europe/Helsinki"))   # the clock your MT5 charts use
EXEC_MIN       = int(env("EXEC_MINUTES", "15"))                  # execution timeframe in minutes
DAY_SHIFT_H    = int(env("DAY_OPEN_SHIFT_HOURS", "0"))           # move the day's open by N hours
WEEK_SHIFT_H   = int(env("WEEK_OPEN_SHIFT_HOURS", "0"))          # move the week's open by N hours
USE_WEEK_SIZE  = env("USE_WEEK_FOR_SIZE", "1") == "1"
ATR_PERIOD     = int(env("ATR_PERIOD", "14"))                    # ATR on hourly bars
TREND_MA       = int(env("TREND_MA", "50"))
TREND_SLOPE    = int(env("TREND_SLOPE_BARS", "4"))
TRIG_MA        = int(env("TRIG_MA", "7"))
TRIG_LOOKBACK  = int(env("TRIG_LOOKBACK", "3"))
BODY_FACTOR    = float(env("BODY_FACTOR", "1.0"))
BEYOND_WICKS   = env("CLOSE_BEYOND_WICKS", "1") == "1"
SLOPE_ALREADY  = env("TRIG_SLOPE_ALREADY", "1") == "1"
BIAS_BUF_ATR   = float(env("BIAS_BUFFER_ATR", "0.10"))
MAX_DIST_ATR   = float(env("MAX_DIST_ATR", "1.00"))
TOUCH_ATR      = float(env("TOUCH_ATR", "0.25"))
TOUCH_LOOKBACK = int(env("TOUCH_LOOKBACK", "6"))
BASE_BARS      = int(env("BASE_BARS", "12"))
BASE_MAX_ATR   = float(env("BASE_MAX_ATR", "1.00"))
RETEST_LOOK    = int(env("RETEST_LOOKBACK", "96"))
IMPULSE_ATR    = float(env("IMPULSE_ATR", "1.50"))
REQUIRE_PAT    = env("REQUIRE_PATTERN", "1") == "1"
STOP_PAD_ATR   = float(env("STOP_PAD_ATR", "0.25"))
STOP_FLOOR_ATR = float(env("STOP_FLOOR_ATR", "1.00"))
STOP_CAP_ATR   = float(env("STOP_CAP_ATR", "1.50"))
SKIP_WIDE      = env("SKIP_WIDE_STOP", "1") == "1"
TARGET_R       = float(env("TARGET_R", "1.10"))
COOLDOWN_BARS  = int(env("COOLDOWN_BARS", "8"))
TRACK_BARS     = int(env("TRACK_BARS", "96"))
HISTORY_BARS   = int(env("HISTORY_BARS", "2000"))
FRESH_MINUTES  = int(env("FRESH_MINUTES", "40"))   # a signal older than this is never sent
STATE_FILE     = "state.json"
HISTORY_FILE   = "history.csv"

NEED = max(BASE_BARS, RETEST_LOOK, TOUCH_LOOKBACK, TRIG_LOOKBACK) + TREND_SLOPE + 4


# ---------------- data ----------------
def fetch(symbol, key):
    """15-minute candles, oldest first, CLOSED bars only. Times are UTC."""
    q = urllib.parse.urlencode({
        "symbol": symbol, "interval": f"{EXEC_MIN}min", "outputsize": HISTORY_BARS + NEED + 10,
        "timezone": "UTC", "order": "ASC", "apikey": key})
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=30) as r:
        data = json.loads(r.read().decode())
    if data.get("status") != "ok":
        raise RuntimeError(f"{symbol}: {data.get('message', data)}")
    bars = []
    for v in data["values"]:
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        bars.append({"t": t, "o": float(v["open"]), "h": float(v["high"]),
                     "l": float(v["low"]), "c": float(v["close"])})
    bars.sort(key=lambda b: b["t"])
    now = datetime.now(timezone.utc)
    step = timedelta(minutes=EXEC_MIN)
    return [b for b in bars if b["t"] + step <= now]      # drop the candle still forming


def sma(values, period):
    out, s = [None] * len(values), 0.0
    for i, v in enumerate(values):
        s += v
        if i >= period:
            s -= values[i - period]
        if i >= period - 1:
            out[i] = s / period
    return out


def hourly_atr(bars):
    """ATR(H1) known at each hour: value of the last fully closed hour BEFORE that hour."""
    hours = {}
    for b in bars:
        k = b["t"].replace(minute=0, second=0, microsecond=0)
        h = hours.setdefault(k, {"h": b["h"], "l": b["l"], "c": b["c"]})
        h["h"], h["l"], h["c"] = max(h["h"], b["h"]), min(h["l"], b["l"]), b["c"]
    keys = sorted(hours)
    trs, atr_before, last_atr = [], {}, None
    for i, k in enumerate(keys):
        atr_before[k] = last_atr
        h = hours[k]
        tr = h["h"] - h["l"] if i == 0 else max(h["h"] - h["l"], abs(h["h"] - hours[keys[i - 1]]["c"]),
                                                 abs(h["l"] - hours[keys[i - 1]]["c"]))
        trs.append(tr)
        if len(trs) >= ATR_PERIOD:
            last_atr = sum(trs[-ATR_PERIOD:]) / ATR_PERIOD
    return atr_before


def box_opens(bars):
    """Day open and week open for every bar, on the broker's clock (with optional shift)."""
    day_open, week_open, d_first, w_first = [], [], {}, {}
    for b in bars:
        loc = b["t"].astimezone(BROKER_TZ)
        d = (loc - timedelta(hours=DAY_SHIFT_H)).date()
        wl = loc - timedelta(hours=WEEK_SHIFT_H)
        wd = wl.date() + timedelta(days=1) if wl.weekday() == 6 else wl.date()   # Sunday belongs to the new week
        w = wd - timedelta(days=wd.weekday())
        d_first.setdefault(d, b["o"]); w_first.setdefault(w, b["o"])
        day_open.append(d_first[d]); week_open.append(w_first[w])
    return day_open, week_open


# ---------------- the rule ----------------
def evaluate(sym, bars, ma, tm, atr_before, day_open, week_open, i):
    """i = index of a closed candle. Returns (signal or None, explanation)."""
    if i < NEED or ma[i - NEED] is None:
        return None, "not enough bars"
    b = bars[i]
    o, c = b["o"], b["c"]
    d = 1 if c > o else (-1 if c < o else 0)
    if d == 0:
        return None, "candle has no body"
    atr = atr_before.get(b["t"].replace(minute=0, second=0, microsecond=0))
    if not atr:
        return None, "no ATR yet"
    why, ok = [], True

    def check(label, cond):
        nonlocal ok
        why.append(f"{label}: {'ok' if cond else 'NO'}")
        ok = ok and cond

    check("side of day open", d * (c - day_open[i]) >= BIAS_BUF_ATR * atr)
    check(f"MA{TREND_MA} slope", d * (ma[i] - ma[i - TREND_SLOPE]) > 0)
    check(f"close on trend side of MA{TREND_MA}", d * (c - ma[i]) > 0)
    check(f"crosses MA{TRIG_MA}", (o <= tm[i] < c) if d > 0 else (o >= tm[i] > c))
    slope = d * (tm[i] - tm[i - 1]) > 0
    if SLOPE_ALREADY:
        slope = slope and d * (tm[i - 1] - tm[i - 2]) > 0
    check(f"MA{TRIG_MA} slope already in line", slope)
    body = abs(c - o)
    bigger = beyond = True
    for k in range(1, TRIG_LOOKBACK + 1):
        p = bars[i - k]
        if body <= abs(p["c"] - p["o"]) * BODY_FACTOR:
            bigger = False
        if d > 0:
            lim = p["h"] if BEYOND_WICKS else max(p["o"], p["c"])
        else:
            lim = p["l"] if BEYOND_WICKS else min(p["o"], p["c"])
        if d * (c - lim) <= 0:
            beyond = False
    check(f"larger than previous {TRIG_LOOKBACK}", bigger)
    check("closes beyond them", beyond)

    tol = TOUCH_ATR * atr
    touch, pull_ext = False, (b["l"] if d > 0 else b["h"])
    for k in range(0, TOUCH_LOOKBACK + 1):
        p, m = bars[i - k], ma[i - k]
        if d > 0:
            touch = touch or p["l"] <= m + tol
            pull_ext = min(pull_ext, p["l"])
        else:
            touch = touch or p["h"] >= m - tol
            pull_ext = max(pull_ext, p["h"])
    check(f"within {MAX_DIST_ATR} ATR of MA{TREND_MA}", abs(c - ma[i]) <= MAX_DIST_ATR * atr)

    base = bars[i - BASE_BARS:i]
    b_hi, b_lo = max(x["h"] for x in base), min(x["l"] for x in base)
    is_base = (b_hi - b_lo) <= BASE_MAX_ATR * atr and b_lo - tol <= ma[i - 1] <= b_hi + tol
    imp = max(d * ((bars[i - k]["h"] if d > 0 else bars[i - k]["l"]) - ma[i - k]) for k in range(1, RETEST_LOOK + 1))
    is_retest = touch and imp >= IMPULSE_ATR * atr
    pat = "BASE" if is_base else ("RETEST" if is_retest else "-")
    why.append(f"pattern: {pat}")
    if REQUIRE_PAT and pat == "-":
        ok = False

    ext = (min(b_lo, b["l"]) if d > 0 else max(b_hi, b["h"])) if is_base else pull_ext
    dist = d * (c - (ext - d * STOP_PAD_ATR * atr))
    dist = max(dist, STOP_FLOOR_ATR * atr)
    if dist > STOP_CAP_ATR * atr:
        why.append(f"stop needs {dist / atr:.2f} ATR: {'NO' if SKIP_WIDE else 'capped'}")
        if SKIP_WIDE:
            ok = False
        else:
            dist = STOP_CAP_ATR * atr
    size = "HALF" if (USE_WEEK_SIZE and d * (c - week_open[i]) < 0) else "FULL"
    sig = {"sym": sym, "i": i, "t": b["t"] + timedelta(minutes=EXEC_MIN), "dir": d, "pat": pat,
           "entry": c, "sl": c - d * dist, "tp": c + d * TARGET_R * dist, "stop_atr": dist / atr,
           "score": d * (c - day_open[i]) / atr, "size": size, "muted": False, "note": ""}
    return (sig if ok else None), " | ".join(why)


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


def apply_rules(sigs):
    """One signal per symbol+side per cooldown, and one per cluster+side."""
    cd = timedelta(minutes=EXEC_MIN * COOLDOWN_BARS)
    last, cl = {}, {}
    for s in sorted(sigs, key=lambda x: (x["t"], -x["score"])):
        k = (s["sym"], s["dir"])
        if k in last and s["t"] - last[k] < cd:
            s["muted"], s["note"] = True, "repeat within cooldown"
            continue
        if s["sym"] in CLUSTER and s["dir"] in cl and s["t"] - cl[s["dir"]][0] < cd and cl[s["dir"]][1] != s["sym"]:
            s["muted"], s["note"] = True, f"cluster: {cl[s['dir']][1]} already signalled"
            continue
        last[k] = s["t"]
        if s["sym"] in CLUSTER:
            cl[s["dir"]] = (s["t"], s["sym"])


# ---------------- output ----------------
def decimals(sym):
    return 3 if "JPY" in sym.upper() else 5


def message(s):
    dg = decimals(s["sym"])
    pip = 0.01 if dg == 3 else 0.0001
    side = "BUY" if s["dir"] > 0 else "SELL"
    loc = s["t"].astimezone(BROKER_TZ)
    size = s["size"] + ((" (week agrees)" if s["size"] == "FULL" else " (week against)") if USE_WEEK_SIZE else "")
    return (f"M{EXEC_MIN} SETUP: {side} {s['sym']} ({s['pat']})\n"
            f"Candle closed {loc:%H:%M} broker, price {s['entry']:.{dg}f}\n"
            f"Stop {s['sl']:.{dg}f}  ({abs(s['entry'] - s['sl']) / pip:.1f} pips, {s['stop_atr']:.1f} ATR)\n"
            f"Target {s['tp']:.{dg}f}  ({TARGET_R:.1f}R)\n"
            f"Size: {size}\n"
            f"Day open {s['score']:+.1f} ATR behind price, MA{TREND_MA} {'rising' if s['dir'] > 0 else 'falling'}\n"
            f"(online data, not your broker's)")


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
        w.writerow(["time_broker", "symbol", "side", "pattern", "size", "entry", "stop", "target",
                    "stop_ATR", "result", "R", "best_R", "worst_R", "sent", "note"])
        for s in sorted(sigs, key=lambda x: x["t"]):
            dg = decimals(s["sym"])
            w.writerow([f"{s['t'].astimezone(BROKER_TZ):%Y-%m-%d %H:%M}", s["sym"], "BUY" if s["dir"] > 0 else "SELL",
                        s["pat"], s["size"], f"{s['entry']:.{dg}f}", f"{s['sl']:.{dg}f}", f"{s['tp']:.{dg}f}",
                        f"{s['stop_atr']:.2f}", s["res"], f"{s['r']:.2f}", f"{s['mfe']:.2f}", f"{-s['mae']:.2f}",
                        "no" if s["muted"] else "yes", s["note"]])


def scan(sym, bars):
    closes = [b["c"] for b in bars]
    ma, tm = sma(closes, TREND_MA), sma(closes, TRIG_MA)
    atr_before = hourly_atr(bars)
    day_open, week_open = box_opens(bars)
    out = []
    for i in range(NEED + TREND_MA, len(bars)):
        sig, _ = evaluate(sym, bars, ma, tm, atr_before, day_open, week_open, i)
        if sig:
            outcome(bars, sig)
            out.append(sig)
    return out


def main():
    if os.environ.get("TEST_MESSAGE", "") == "1":
        telegram("Setup Scout (online) is connected. You will only hear from it when the setup appears.")
        return
    key = os.environ.get("TWELVEDATA_KEY", "")
    if not key:
        sys.exit("TWELVEDATA_KEY secret is missing")
    sigs = []
    for n, sym in enumerate(SYMBOLS):
        if n:
            time.sleep(8)                     # free plan: a few requests per minute
        try:
            bars = fetch(sym, key)
        except Exception as e:                # one bad download must not stop the others
            print("download failed:", e)
            continue
        print(f"{sym}: {len(bars)} closed candles, last closed {bars[-1]['t'] + timedelta(minutes=EXEC_MIN):%Y-%m-%d %H:%M} UTC")
        sigs += scan(sym, bars)
    apply_rules(sigs)

    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {"sent": []}
    now = datetime.now(timezone.utc)
    new = False
    for s in sorted(sigs, key=lambda x: x["t"]):
        sid = f"{s['sym']}|{s['t']:%Y-%m-%d %H:%M}|{s['dir']}"
        if s["muted"] or sid in state["sent"] or now - s["t"] > timedelta(minutes=FRESH_MINUTES):
            continue
        print("SIGNAL\n" + message(s))
        telegram(message(s))
        state["sent"] = (state["sent"] + [sid])[-200:]
        new = True

    sent = [s for s in sigs if not s["muted"]]
    tp = sum(s["res"] == "TP" for s in sent); sl = sum(s["res"] == "SL" for s in sent)
    print(f"History: {len(sent)} signals | {tp} target, {sl} stop, {len(sent) - tp - sl} open/expired | "
          f"net {sum(s['r'] for s in sent):+.1f}R (spread not included)")
    if new or not os.path.exists(HISTORY_FILE):
        write_history(sigs)
        json.dump(state, open(STATE_FILE, "w"), indent=1)


if __name__ == "__main__":
    main()
