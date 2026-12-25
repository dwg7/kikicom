#!/usr/bin/env python3
"""Normal-day baseline index for Sapporo air traffic (design: documents/baseline-index.md).

For each JST day and time window it computes
  own_*     distinct airline flights in OUR OWN log (arrivals / departures / all)
  public_*  mean aircraft per 15-min snapshot from adsb.lol (coverage/*.tsv)
and compares each value with the same window on the preceding normal days.

Inputs (development machine):
  ~/kikicom-data/adsb-log/*.jsonl[.zst]   mirror of the RPi log (own reception)
  ~/kikicom-data/coverage/YYYY-MM-DD.tsv  coverage samples (adsb.lol, ODbL)
Outputs (outside the repo; contains adsb.lol-derived numbers -> internal use only):
  ~/kikicom-data/baseline/index.tsv       one row per day x window x metric
  ~/kikicom-data/baseline/cache/*.json    per-log-file aggregates
Only counts are written; no positions and no aircraft identities.

    python3 scripts/baseline-index.py                 # update, report last 7 days
    python3 scripts/baseline-index.py --report 2026-12-03
    python3 scripts/baseline-index.py --backtest      # every flag since the start
    python3 scripts/baseline-index.py --alert         # hourly job: macOS notification on news

The hourly LaunchAgent runs a COPY of this file (scripts/install-baseline-timer.sh);
re-run the installer after editing.
"""
import argparse, collections, csv, datetime, glob, json, math, os, re, statistics, subprocess, sys

HOME = os.path.expanduser("~")
LOG_DIR = os.path.join(HOME, "kikicom-data", "adsb-log")
COV_DIR = os.path.join(HOME, "kikicom-data", "coverage")
OUT_DIR = os.path.join(HOME, "kikicom-data", "baseline")
JST = datetime.timezone(datetime.timedelta(hours=9))

CTS = (42.7752, 141.6923)        # New Chitose airport reference point (public)
NEAR_KM = 100                    # "Sapporo area" movements: within this of CTS ...
NEAR_ALT_FT = 20000              # ... and below this (climbing out or descending)
CLIMB_FT = 1000                  # altitude change that decides departure / arrival
AIRLINE = re.compile(r"^[A-Z]{3}\d")   # airline callsigns only

# before ~07:30 there is usually no traffic at all, so windows start at 08
WINDOWS = {"08-10": (8, 10), "10-14": (10, 14), "14-17": (14, 17),
           "17-20": (17, 20), "20-23": (20, 23), "08-23": (8, 23)}
MAX_OWN_GAP = 12                 # longer run of empty 5-min bins = receiver outage (> 60 min) ...
OUTAGE_CHECK_UNTIL = 20          # ... judged only before this hour: later, 1-2 h without a
                                 # single airline flight happens on quiet nights (12/15, 12/16)
MIN_PUBLIC_COVERAGE = 0.8        # share of 15-min snapshots present

BASE_DAYS = {"own": 60, "public": 35}   # look back this far
MIN_BASE = {"own": 8, "public": 10}     # need at least this many normal days
# Runway direction, from low traffic just north of CTS in our own log:
# northbound there = departures off runway 01, southbound = arrivals to runway 19.
RWY_ALT_FT, RWY_KM, RWY_MIN_OBS = 8000, 45, 3
CACHE_VERSION = 3
# Days never used as "normal": the traffic itself was abnormal (all metrics) ...
EXCLUDE = {"2026-12-03": "first heavy snow"}
# ... or our receiver was (own_* metrics only; see documents/antenna-placements.tsv)
EXCLUDE_OWN = {
    "2026-10-28": "antenna taken indoors", "2026-10-29": "antenna fallen",
    "2026-11-06": "antenna experiment", "2026-11-07": "antenna/satellite experiment",
    "2026-11-08": "antenna/satellite experiment", "2026-11-09": "antenna/satellite experiment",
    "2026-11-10": "antenna/satellite experiment", "2026-11-11": "antenna change",
}
MIN_COUNT = 5                    # no flag on own_* when the normal value is below this
RX_ALARM = 0.10                  # share of public aircraft we hear; below this = receiver fault
# Own reception is only comparable within one antenna set-up (documents/antenna-placements.tsv)
OWN_REGIMES = [("2026-09-23", "2026-11-05"), ("2026-11-12", "2999-12-31")]
PUBLIC_FROM = "2026-09-23"
GRACE = datetime.timedelta(minutes=30)   # judge a window only after the log mirror caught up
# --alert: conditions checked on the latest data, not on whole windows
RX_HOURS, RX_MIN_PUBLIC = 2, 40  # receiver fault: share below RX_ALARM over this long
STALE_COVERAGE_H = 3             # no coverage sample for this long
STALE_LOG_H = 1.5                # no new log record for this long (10-22 JST only)


def km(lat, lon):
    return math.hypot((lat - CTS[0]) * 111.2, (lon - CTS[1]) * 111.2 * math.cos(math.radians(CTS[0])))


def log_lines(path):
    if path.endswith(".zst"):
        p = subprocess.Popen(["zstd", "-dcq", path], stdout=subprocess.PIPE, text=True, errors="replace")
        yield from p.stdout
        if p.wait() != 0:
            raise RuntimeError(f"zstd failed: {path}")
    else:
        with open(path, errors="replace") as f:
            yield from f


def aggregate_log(path):
    """One log file (UTC day) -> bins with data, and per (hex, callsign, JST day) the pass."""
    bins, passes, rwy, seen = set(), {}, set(), {}
    for line in log_lines(path):
        try:
            r = json.loads(line)
            now = r["now"]
        except (ValueError, KeyError, TypeError):
            continue
        bins.add(int(now // 300))
        alt, trk = r.get("alt_baro"), r.get("track")
        if ("lat" in r and isinstance(alt, (int, float)) and alt < RWY_ALT_FT and trk is not None
                and r["lat"] > CTS[0] + 0.05 and km(r["lat"], r["lon"]) < RWY_KM):
            way = "N" if trk >= 320 or trk <= 60 else "S" if 140 <= trk <= 240 else None
            if way:   # one observation per aircraft per 10 minutes
                rwy.add((int(now // 600), r.get("hex"), way))
        flight = (r.get("flight") or "").strip()
        if not AIRLINE.match(flight):
            continue
        day = datetime.datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")
        key = f"{day} {r.get('hex')} {flight}"
        # first time this flight was heard at all (any altitude, position or not)
        seen[key] = min(now, seen.get(key, now))
        if "lat" not in r or not isinstance(alt, (int, float)):
            continue
        if alt > NEAR_ALT_FT or km(r["lat"], r["lon"]) > NEAR_KM:
            continue
        p = passes.get(key)
        if p is None:
            passes[key] = [now, alt, now, alt]
        else:
            if now < p[0]:
                p[0], p[1] = now, alt
            if now > p[2]:
                p[2], p[3] = now, alt
    return {"bins": sorted(bins), "passes": passes, "rwy": sorted(rwy), "seen": seen}


def load_logs():
    cache_dir = os.path.join(OUT_DIR, "cache")
    os.makedirs(cache_dir, exist_ok=True)
    files = {}
    for f in sorted(glob.glob(os.path.join(LOG_DIR, "*.jsonl*"))):
        day = os.path.basename(f)[:10]
        if day not in files or f.endswith(".zst"):
            files[day] = f
    bins, passes, rwy, seen = set(), {}, set(), {}
    for day, f in files.items():
        st = os.stat(f)
        stamp = [CACHE_VERSION, os.path.basename(f), st.st_size, int(st.st_mtime)]
        c = os.path.join(cache_dir, day + ".json")
        tmp = f"{c}.{os.getpid()}.tmp"    # a manual run may overlap the hourly one
        data = None
        try:
            with open(c) as fh:
                data = json.load(fh)
            if data.get("stamp") != stamp:
                data = None
        except (OSError, ValueError):
            pass
        if data is None:
            data = aggregate_log(f)
            data["stamp"] = stamp
            with open(tmp, "w") as fh:
                json.dump(data, fh)
            os.replace(tmp, c)
        bins.update(data["bins"])
        rwy.update(tuple(x) for x in data["rwy"])
        for k, t in data["seen"].items():
            seen[k] = min(t, seen.get(k, t))
        for k, p in data["passes"].items():
            q = passes.get(k)
            if q is None:
                passes[k] = list(p)
            else:
                if p[0] < q[0]:
                    q[0], q[1] = p[0], p[1]
                if p[2] > q[2]:
                    q[2], q[3] = p[2], p[3]
    return bins, passes, rwy, seen


def own_metrics(bins, passes, rwy, seen):
    out = collections.defaultdict(dict)   # (day, window) -> metric -> value
    counts = collections.defaultdict(collections.Counter)
    for key, (t0, a0, t1, a1) in passes.items():
        day = key[:10]
        kind = "arr" if a1 < a0 - CLIMB_FT else "dep" if a1 > a0 + CLIMB_FT else "other"
        hour = datetime.datetime.fromtimestamp(t0, JST).hour
        for w, (h0, h1) in WINDOWS.items():
            if h0 <= hour < h1:
                counts[(day, w)]["all"] += 1
                counts[(day, w)][kind] += 1
    for key, t in seen.items():
        hour = datetime.datetime.fromtimestamp(t, JST).hour
        for w, (h0, h1) in WINDOWS.items():
            if h0 <= hour < h1:
                counts[(key[:10], w)]["any"] += 1
    if not bins:
        return out, {}
    heading = collections.defaultdict(collections.Counter)
    for b10, _, way in rwy:
        t = datetime.datetime.fromtimestamp(b10 * 600, JST)
        for w, (h0, h1) in WINDOWS.items():
            if h0 <= t.hour < h1:
                heading[(t.strftime("%Y-%m-%d"), w)][way] += 1
    runway = {}
    for k, c in heading.items():
        n = c["N"] + c["S"]
        if n >= RWY_MIN_OBS:
            share = c["N"] / n
            runway[k] = "01" if share >= 0.7 else "19" if share <= 0.3 else "mix"
    first = datetime.datetime.fromtimestamp(min(bins) * 300, JST).date()
    last = datetime.datetime.fromtimestamp(max(bins) * 300, JST).date()
    now = datetime.datetime.now(JST) - GRACE
    d = first
    while d <= last:
        day = d.isoformat()
        for w, (h0, h1) in WINDOWS.items():
            t0 = datetime.datetime(d.year, d.month, d.day, h0, tzinfo=JST)
            t1 = datetime.datetime(d.year, d.month, d.day, h1, tzinfo=JST)
            if t1 > now:
                continue
            b0, b1 = int(t0.timestamp() // 300), int(t1.timestamp() // 300)
            b1 = min(b1, int(t0.replace(hour=OUTAGE_CHECK_UNTIL).timestamp() // 300)) if h0 < OUTAGE_CHECK_UNTIL else b0
            gap = longest = 0
            for b in range(b0, b1):
                gap = 0 if b in bins else gap + 1
                longest = max(longest, gap)
            if longest > MAX_OWN_GAP:
                continue
            c = counts[(day, w)]
            out[(day, w)].update(own_any=c["any"], own_all=c["all"], own_arr=c["arr"], own_dep=c["dep"])
        d += datetime.timedelta(1)
    return out, runway


def public_metrics(out):
    now = datetime.datetime.now(JST) - GRACE
    for f in sorted(glob.glob(os.path.join(COV_DIR, "20??-??-??.tsv"))):
        day = os.path.basename(f)[:10]
        if day < PUBLIC_FROM:
            continue
        snaps = collections.defaultdict(lambda: [0, 0, 0, 0])
        with open(f) as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                s = snaps[r["time"]]
                s[0] += 1
                s[3] += r.get("seen") == "1"
                try:
                    alt = float(r["alt_ft"])
                    if alt >= NEAR_ALT_FT:
                        s[2] += 1
                    elif alt < 5000 and 110 <= float(r["brg"]) <= 185 and 15 <= float(r["dist_km"]) <= 75:
                        s[1] += 1
                except (ValueError, TypeError):
                    pass
        d = datetime.date.fromisoformat(day)
        for w, (h0, h1) in WINDOWS.items():
            if datetime.datetime(d.year, d.month, d.day, h1, tzinfo=JST) > now:
                continue
            sel = [v for t, v in snaps.items() if h0 <= int(t[11:13]) < h1]
            if len(sel) < MIN_PUBLIC_COVERAGE * (h1 - h0) * 4:
                continue
            total = sum(v[0] for v in sel)
            if total >= 20:
                out[(day, w)]["rx_rate"] = round(sum(v[3] for v in sel) / total, 3)
            out[(day, w)].update(public_all=round(statistics.mean(v[0] for v in sel), 2),
                                 public_low=round(statistics.mean(v[1] for v in sel), 2),
                                 public_high=round(statistics.mean(v[2] for v in sel), 2))


def comparable(metric, base_day, day):
    if not metric.startswith("own_"):
        return True
    return any(a <= base_day <= b and a <= day <= b for a, b in OWN_REGIMES)


def score(values, runway, day, window, metric):
    """(value, baseline median, z, flag) or None when there is no usable baseline."""
    v = values.get((day, window), {}).get(metric)
    if v is None or not comparable(metric, day, day):
        return None
    kind = "own" if metric.startswith("own_") else "public"
    way = runway.get((day, window))
    if kind == "own" and way is None:
        return None
    d = datetime.date.fromisoformat(day)
    base = []
    for i in range(1, BASE_DAYS[kind] + 1):
        b = (d - datetime.timedelta(i)).isoformat()
        x = values.get((b, window), {}).get(metric)
        if (x is not None and b not in EXCLUDE and not (kind == "own" and b in EXCLUDE_OWN)
                and comparable(metric, b, day)
                and (kind == "public" or runway.get((b, window)) == way)):
            base.append(x)
    if len(base) < MIN_BASE[kind]:
        return None
    med = statistics.median(base)
    mad = 1.4826 * statistics.median(abs(x - med) for x in base)
    # Poisson floor: a count cannot be steadier than counting noise.
    # public_* are means over n snapshots (4 per hour); the floor shrinks accordingly.
    n = 1 if kind == "own" else 4 * (WINDOWS[window][1] - WINDOWS[window][0])
    scale = max(mad, math.sqrt(max(med, 0.25) / n))
    z = (v - med) / scale
    flag = ""
    for level, names in ((3.0, ("LOW", "HIGH")), (2.5, ("low?", "high?"))):   # warning / watch
        if z <= -level and v <= 0.8 * med:
            flag = names[0]
        elif z >= level and v >= 1.3 * med:
            flag = names[1]
        if flag:
            break
    if kind == "own" and med < MIN_COUNT:   # too few to call anything a change
        flag = ""
    return v, med, z, flag


def live_conditions(bins, now):
    """Faults visible right now -> {key: message}."""
    out, samples = {}, []
    try:
        with open(os.path.join(COV_DIR, "summary.tsv")) as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                t = datetime.datetime.fromisoformat(r["time"]).replace(tzinfo=JST)
                if now - t <= datetime.timedelta(hours=RX_HOURS, minutes=5):
                    samples.append((t, r["public"], r["ours"]))
                last = t
    except (OSError, NameError):
        return {"stale": "受信率の観測の記録がありません"}
    if now - last > datetime.timedelta(hours=STALE_COVERAGE_H):
        out["stale"] = f"受信率の観測が {last:%m/%d %H:%M} から止まっています"
    recent = [s for s in samples if now - s[0] <= datetime.timedelta(minutes=65)]
    if len(recent) >= 3 and all(s[1] != "NA" and s[2] == "NA" for s in recent):  # public が NA = adsb.lol 側の失敗
        out["unreachable"] = "受信機(RPi)から 1 時間以上データを取れません"
    good = [(int(p), int(o)) for _, p, o in samples if p != "NA" and o != "NA"]
    public, ours = sum(p for p, _ in good), sum(o for _, o in good)
    if len(good) >= 3 * RX_HOURS and public >= RX_MIN_PUBLIC and ours / public < RX_ALARM:
        out["rx"] = f"受信の異常:直近 {RX_HOURS} 時間の受信率が {ours / public:.0%}(アンテナと受信機を確認)"
    if 10 <= now.hour < 22 and bins:
        newest = datetime.datetime.fromtimestamp((max(bins) + 1) * 300, JST)
        if now - newest > datetime.timedelta(hours=STALE_LOG_H):
            out["log"] = f"位置ログが {newest:%H:%M} から増えていません(logger か同期を確認)"
    return out


def notify(message):
    subprocess.run(["osascript", "-e", "on run argv",
                    "-e", 'display notification (item 1 of argv) with title "kikicom"',
                    "-e", "end run", message], check=False)


def alert(scored, bins):
    """Notify once per new window flag (public side only; own_* is too noisy) and per fault."""
    now = datetime.datetime.now(JST)
    state_path = os.path.join(OUT_DIR, "alerts-state.json")
    try:
        with open(state_path) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {"flags": [], "active": []}
    recent = {(now - datetime.timedelta(i)).date().isoformat() for i in (0, 1)}
    news, words = [], {"LOW": "警戒・減", "HIGH": "警戒・増", "low?": "注意・減", "high?": "注意・増"}
    for (day, w, m), (v, med, z, flag) in sorted(scored.items()):
        key = f"{day} {w} {m} {flag}"
        if flag and day in recent and m.startswith("public_") and key not in state["flags"]:
            state["flags"].append(key)
            news.append(f"{day[5:]} {w}時 {m} {words[flag]}: {v:g}機(平常 {med:g}、z{z:+.1f})")
    active = live_conditions(bins, now)
    news += [msg for k, msg in active.items() if k not in state["active"]]
    cleared = [k for k in state["active"] if k not in active]
    state = {"flags": state["flags"][-300:], "active": sorted(active)}

    with open(os.path.join(OUT_DIR, "alerts.log"), "a") as fh:
        for line in news + [f"回復: {k}" for k in cleared]:
            fh.write(f"{now:%Y-%m-%d %H:%M}\t{line}\n")
    if news:
        notify(news[0] if len(news) == 1 else f"{news[0]} ほか {len(news) - 1} 件(alerts.log)")
    with open(state_path, "w") as fh:
        json.dump(state, fh)
    print(f"{now:%Y-%m-%d %H:%M} 新しい旗・異常 {len(news)} 件、継続中の異常 {state['active']}")


METRICS = ("own_any", "own_all", "own_arr", "own_dep", "public_all", "public_low", "public_high")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", action="append", help="JST day to print (repeatable)")
    ap.add_argument("--backtest", action="store_true", help="print every flag since the start")
    ap.add_argument("--alert", action="store_true", help="notify about new flags and faults")
    a = ap.parse_args()

    logs = load_logs()
    values, runway = own_metrics(*logs)
    public_metrics(values)
    days = sorted({d for d, _ in values})

    scored = {}
    for day in days:
        for w in WINDOWS:
            for m in METRICS:
                s = score(values, runway, day, w, m)
                if s:
                    scored[(day, w, m)] = s
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "index.tsv"), "w") as fh:
        fh.write("day\twindow\trunway\tmetric\tvalue\tbaseline\tz\tflag\n")
        for day in days:
            for w in WINDOWS:
                for m in METRICS:
                    v = values.get((day, w), {}).get(m)
                    if v is None:
                        continue
                    s = scored.get((day, w, m))
                    tail = f"{s[1]}\t{s[2]:.2f}\t{s[3]}" if s else "\t\t"
                    fh.write(f"{day}\t{w}\t{runway.get((day, w), '')}\t{m}\t{v}\t{tail}\n")
                rx = values.get((day, w), {}).get("rx_rate")
                if rx is not None:
                    flag = "RX" if rx < RX_ALARM else ""
                    fh.write(f"{day}\t{w}\t\trx_rate\t{rx}\t\t\t{flag}\n")

    if a.alert:
        alert(scored, logs[0])
        return

    if a.backtest:
        judged = collections.Counter(m for (_, _, m) in scored)
        flags = [(k, s) for k, s in scored.items() if s[3]]
        print("判定した (日×時間帯) の数:", dict(judged))
        print("旗の数:", dict(collections.Counter(f"{k[2]} {s[3]}" for k, s in flags)))
        byday = collections.defaultdict(list)
        for (day, w, m), s in flags:
            byday[day].append(f"{w} {m} {s[3]} {s[0]}/{s[1]} (z{s[2]:+.1f})")
        faults = collections.defaultdict(list)
        for (day, w), v in values.items():
            if w != "08-23" and v.get("rx_rate", 1) < RX_ALARM:
                faults[day].append(w)
        print("受信の異常(受信率が", f"{RX_ALARM:.0%}", "未満):", {d: sorted(x) for d, x in sorted(faults.items())})
        for day in sorted(byday):
            why = EXCLUDE.get(day) or EXCLUDE_OWN.get(day)
            note = f"  [{why}]" if why else ""
            print(day, datetime.date.fromisoformat(day).strftime("%a") + note)
            for line in byday[day]:
                print("   ", line)
        return

    for day in a.report or days[-7:]:
        print(f"== {day} {datetime.date.fromisoformat(day).strftime('%a')}")
        print("window rwy " + "  ".join(f"{m:>16}" for m in METRICS))
        for w in WINDOWS:
            cells = []
            for m in METRICS:
                v = values.get((day, w), {}).get(m)
                s = scored.get((day, w, m))
                if v is None:
                    cells.append(f"{'-':>16}")
                elif s is None:
                    cells.append(f"{v:>16g}")
                else:
                    mark = {"LOW": "↓", "HIGH": "↑", "low?": "↓?", "high?": "↑?", "": " "}[s[3]]
                    cells.append(f"{v:>6g} z{s[2]:+5.1f} {mark:>2}")
            rx = values.get((day, w), {}).get("rx_rate")
            note = "" if rx is None else f"  rx {rx:.0%}" + ("  受信の異常?" if rx < RX_ALARM else "")
            print(f"{w:<6} {runway.get((day, w), '-'):<3} " + "  ".join(cells) + note)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        if "--alert" in sys.argv:   # otherwise a broken job would be silent
            notify("基準線の指標の計算に失敗しました(~/Library/Logs/kikicom/baseline-index.log)")
        raise
