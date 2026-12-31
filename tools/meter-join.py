#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Line a USB-C power meter's watts up with charge-watch's view of the same charge, and say where they disagree.

  tools/meter-join.py RUN_DIR [--all] [--json] [--low-w 2] [--window 20]
  tools/meter-join.py --meter meter.csv --watch watch.jsonl [...]

RUN_DIR is what tools/meter-pair.sh writes: meter.csv (a header with at least `t` in Unix seconds on the recording
computer's clock and `watts`; `volts`, `amps` used when present) and watch.jsonl (one `charge-watch status --json`
per poll, with the recording computer's time around the call and the headset's own clock).

Each poll is placed on the recording computer's clock: the charge daemon's block time (or the sysfs read time),
moved by the headset's clock offset measured on that poll. The meter's samples within --window seconds centred
there are averaged. A poll is flagged when:
  says-charging-low-w   charge-watch, the gauge or the charger chip says charging, but the meter stays < --low-w
  warns-but-power-in    charge-watch warns stuck / no-input, but the meter stays >= --low-w
  unplugged-but-power   charge-watch says unplugged, but the meter stays >= 0.5 W
  no-meter              no meter samples near this poll (meter stopped, or the clocks are far apart)
"Stays" means every one-second mean in the window; a window that crosses --low-w is marked "mixed" (a change
under way) and not counted as either.
Polls that failed (headset asleep or out of reach) are counted, not joined.
"""
import argparse, bisect, csv, json, os, statistics, sys, time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import charge_watch as cw  # noqa: E402

UNPLUGGED_W = 0.5


def load_meter(path):
    """Per-second means: sorted list of (second, watts, volts, amps, n). Streams the CSV (100 rows/s is fine)."""
    acc = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            try:
                t, w = float(row["t"]), float(row["watts"])
            except (KeyError, TypeError, ValueError):
                continue
            v = _f(row.get("volts")); a = _f(row.get("amps"))
            b = acc.setdefault(int(t), [0.0, 0.0, 0.0, 0, 0])
            b[0] += w; b[3] += 1
            if v is not None and a is not None:
                b[1] += v; b[2] += a; b[4] += 1
    out = []
    for s in sorted(acc):
        w, v, a, n, nva = acc[s]
        out.append((s, w / n, v / nva if nva else None, a / nva if nva else None, n))
    return out


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_watch(path):
    polls = []
    with open(path) as f:
        for line in f:
            try:
                polls.append(json.loads(line))
            except ValueError:
                continue
    return polls


def meter_at(meter, keys, t, window):
    """Mean watts / volts / amps over [t - window/2, t + window/2], or None when no sample falls there."""
    lo, hi = bisect.bisect_left(keys, int(t - window / 2)), bisect.bisect_right(keys, int(t + window / 2))
    got = meter[lo:hi]
    if not got:
        return None
    n = sum(g[4] for g in got)
    va = [g for g in got if g[2] is not None]
    return {"watts": sum(g[1] * g[4] for g in got) / n,
            "volts": (sum(g[2] for g in va) / len(va)) if va else None,
            "amps": (sum(g[3] for g in va) / len(va)) if va else None,
            "min_w": min(g[1] for g in got), "max_w": max(g[1] for g in got), "seconds": len(got)}


def says_charging(s):
    """Which of charge-watch's sources claim charging: its own reading (gauge current), the battery status,
    the charger chip's status line."""
    who = []
    if cw.charging_now(s):
        who.append("charge-watch")
    if s.get("bat_status") in ("Charging", "Full"):
        who.append(f"battery status {s['bat_status']}")
    if s.get("chg_stat") in ("Charging", "Full"):
        who.append(f"charger chip {s['chg_stat']}")
    return who


def join(meter, polls, low_w=2.0, window=20.0):
    keys = [m[0] for m in meter]
    rows, failed = [], 0
    for p in polls:
        st = p.get("status")
        if not st or not isinstance(st.get("sample"), dict):
            failed += 1
            continue
        s = st["sample"]
        mid = (p["t0"] + p["t1"]) / 2
        offset = (mid - p["frame_now"]) if p.get("frame_now") else 0.0   # recording clock minus headset clock
        t = (s.get("t") or p["frame_now"] or mid) + offset
        m = meter_at(meter, keys, t, window)
        verdict = st.get("verdict") or []
        plugged = st.get("plugged")
        claims = says_charging(s) if plugged else []
        flags = []
        if m is None:
            flags.append("no-meter")
        else:
            # Flag only when every second of the window is on the same side of the line: a window that spans a
            # change (plug-in, a stall starting) is marked "mixed" and not counted either way.
            if m["min_w"] < low_w <= m["max_w"]:
                flags.append("mixed")
            elif claims and m["max_w"] < low_w:
                flags.append("says-charging-low-w")
            elif set(verdict) & {"stuck", "no-input"} and m["min_w"] >= low_w:
                flags.append("warns-but-power-in")
            if not plugged and m["min_w"] >= UNPLUGGED_W:
                flags.append("unplugged-but-power")
        rows.append({"t": round(t, 1), "age_s": round(mid - t, 1), "offset_s": round(offset, 2), "meter": m,
                     "plugged": plugged, "verdict": verdict, "soc": s.get("soc"),
                     "bat_cur": cw.battery_current(s), "bat_status": s.get("bat_status") or s.get("chg_stat"),
                     "usb_v": s.get("usb_v"), "usb_cur": s.get("usb_cur"), "usb_neg_v": s.get("usb_neg_v"),
                     "qph": s.get("qph"), "src": s.get("src"), "claims": claims, "flags": flags})
    return rows, failed


def summarize(meter, polls, rows, failed, low_w):
    s = {"polls": len(polls), "failed_polls": failed, "joined": len(rows),
         "flagged": {k: sum(1 for r in rows if k in r["flags"])
                     for k in ("says-charging-low-w", "warns-but-power-in", "unplugged-but-power", "no-meter", "mixed")},
         "low_w": low_w}
    if meter:
        s["meter"] = {"start": meter[0][0], "end": meter[-1][0], "seconds": len(meter),
                      "wh": round(sum(m[1] for m in meter) / 3600, 3),
                      "median_w": round(statistics.median(m[1] for m in meter), 2),
                      "max_w": round(max(m[1] for m in meter), 2)}
    socs = [r["soc"] for r in rows if r["soc"] is not None]
    if socs:
        s["soc"] = {"first": socs[0], "last": socs[-1], "min": min(socs), "max": max(socs)}
    offs = [r["offset_s"] for r in rows]
    if offs:
        s["clock_offset_s"] = {"median": round(statistics.median(offs), 2), "min": min(offs), "max": max(offs)}
    return s


def hhmmss(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def fmt_row(r):
    m = r["meter"]
    mt = (f"{m['watts']:6.2f} W" + (f" {m['volts']:5.2f} V {m['amps']:5.2f} A" if m.get("volts") is not None else "")) \
        if m else "   no meter"
    usb = f"usb {r['usb_v']:.1f} V {r['usb_cur'] or 0:.2f} A" if r.get("usb_v") is not None else \
        (f"offered {r['usb_neg_v']:.0f} V" if r.get("usb_neg_v") else "")
    cur = f"bat {r['bat_cur']:+.2f} A" if r.get("bat_cur") is not None else ""
    cwv = ("plugged" if r["plugged"] else "unplugged") + (" " + ",".join(r["verdict"]) if r["plugged"] else "")
    parts = [hhmmss(r["t"]), mt, "|", f"{r['soc'] if r['soc'] is not None else '?':>3} %", cwv,
             r.get("bat_status") or "", cur, usb, f"QPH{r['qph']}" if r.get("qph") else ""]
    line = "  ".join(p for p in parts if p != "")
    if r["flags"]:
        line += "   <-- " + ", ".join(r["flags"]) + (f" ({'; '.join(r['claims'])})" if "says-charging-low-w" in r["flags"] else "")
    return line


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n", 2)[2])
    p.add_argument("run_dir", nargs="?")
    p.add_argument("--meter"); p.add_argument("--watch")
    p.add_argument("--low-w", type=float, default=2.0, help="watts below which the meter says nothing is charging (default 2)")
    p.add_argument("--window", type=float, default=20.0, help="seconds of meter samples averaged per poll (default 20)")
    p.add_argument("--all", action="store_true", help="print every poll, not only the flagged ones")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    mpath = a.meter or (a.run_dir and os.path.join(a.run_dir, "meter.csv"))
    wpath = a.watch or (a.run_dir and os.path.join(a.run_dir, "watch.jsonl"))
    if not mpath and not wpath:
        p.error("give RUN_DIR, or --meter and/or --watch")
    meter = load_meter(mpath) if mpath and os.path.exists(mpath) else []
    polls = load_watch(wpath) if wpath and os.path.exists(wpath) else []
    rows, failed = join(meter, polls, a.low_w, a.window)
    s = summarize(meter, polls, rows, failed, a.low_w)
    if a.run_dir and os.path.exists(os.path.join(a.run_dir, "VOID")):
        s["void"] = open(os.path.join(a.run_dir, "VOID")).read().strip()
    if a.json:
        print(json.dumps({"summary": s, "rows": rows}))
        return 0
    if s.get("void"):
        print(f"VOID: {s['void']}")
    if "meter" in s:
        mm = s["meter"]
        print(f"meter: {hhmmss(mm['start'])}-{hhmmss(mm['end'])} ({mm['seconds']} s with samples), {mm['wh']} Wh, "
              f"median {mm['median_w']} W, max {mm['max_w']} W")
    else:
        print("meter: no samples")
    print(f"charge-watch: {s['polls']} polls, {s['joined']} joined, {s['failed_polls']} failed (headset asleep or unreachable)"
          + (f"; battery {s['soc']['first']} % -> {s['soc']['last']} %" if "soc" in s else "")
          + (f"; headset clock {s['clock_offset_s']['median']:+.2f} s off this one" if "clock_offset_s" in s else ""))
    if rows and meter:
        f = s["flagged"]
        print(f"disagreements (meter < {a.low_w:g} W counts as no charge): "
              + ", ".join(f"{k} {v}" for k, v in f.items()))
    shown = rows if a.all else [r for r in rows if set(r["flags"]) - {"mixed"} and (meter or "no-meter" not in r["flags"])]
    for r in shown:
        print("  " + fmt_row(r))
    if rows and meter and not a.all and not shown:
        print("  none: the meter and charge-watch agree on every joined poll")
    return 0


if __name__ == "__main__":
    sys.exit(main())
