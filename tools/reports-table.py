#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The public table of charging reports: REPORTS.md, made from data/reports.json. No network, no model.

  tools/reports-table.py add REPORT.txt --issue N [--note TEXT]   add one report's summary line (maintainers)
  tools/reports-table.py render                                    rewrite REPORTS.md from data/reports.json
  tools/reports-table.py check                                     exit 1 if REPORTS.md is out of date (CI)

Each entry is the report's own `charge-watch-summary` line plus the issue number: pattern, SteamOS build,
charger (as the person wrote it), what it advertises, and the sleep result. Nothing else from the report.
"""
import argparse, json, os, sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import charge_watch as cw  # noqa: E402

DATA = os.path.join(HERE, "data", "reports.json")
OUT = os.path.join(HERE, "REPORTS.md")
REPO = "https://github.com/frame-commons/charge-watch"


# The recipe for a charge measured with a USB-C power meter alongside charge-watch (tools/meter-pair.sh).
METER = """## Measured with a meter

charge-watch only knows what the headset says about itself, and on #2879 the headset's charger chip can say
"Charging" while nothing comes in. A USB-C power meter between the charger and the headset settles it. If you
have one that logs to a computer, two tools in `tools/` record both sides on one clock and print where they
disagree. **Not yet run on a real meter or a headset:** the recipe has only been checked on a fake meter and
charge-watch's synthetic logs (`tests/test_meter_pair.py`). If you try it, please say how it went.

1. **Wire it:** charger → meter → cable → headset. The meter's logging port goes to the computer you record on,
   which reaches the headset over ssh (`ssh frame` or whatever name you use) with charge-watch installed.
2. **Keep the headset awake and off your head.** charge-watch can't see anything while it sleeps, and a full
   charge takes hours. A poll that can't reach the headset for 2 minutes ends the run, marked void. If it may
   sleep anyway, add `--stall 0`: the meter keeps recording, the polls it missed are counted, and the join shows
   what the meter saw while charge-watch couldn't look.
3. **Record:** `tools/meter-pair.sh --host frame --label "my charger + cable" --for 4h --meter-cmd CMD`. It starts the meter's
   logger, asks the headset for `charge-watch status --json` every 30 s (`--every`), and stamps both on this
   computer's clock. It reads, it never changes anything on the headset. `--meter-cmd` takes your meter's own
   logger: it must write CSV to `$METER_CSV` with a header, a `t` column (Unix seconds, this computer's clock)
   and a `watts` column. Without `--meter-cmd` it looks for a program called `usbmeter`, our own reader for the
   FNIRSI FNB58, which is not published.
4. **Watch for a void:** once a minute it checks the meter file is still growing and the headset still answers.
   On the first problem it writes why to `VOID` in the run's folder, says so, and stops (`--on-void CMD` runs a
   command of yours with the reason in `$VOID_REASON`, for a phone ping).
5. **Read it:** at the end, or any time, `tools/meter-join.py RUN_DIR` (`--all` for every poll). It averages the
   meter over 20 s around each charge-watch reading, and flags:
   - `says-charging-low-w`: the battery, the charger chip or charge-watch says charging, but the meter stays under
     2 W (`--low-w`). The #2879 case, seen from outside.
   - `warns-but-power-in`: charge-watch warns stuck or no input, but the meter stays at 2 W or more: a false alarm.
   - `unplugged-but-power`: charge-watch says unplugged while the meter shows power.
   - `mixed`: the 20 s spans a change (a plug-in, a stall starting). Not counted either way.
6. **Share it:** the run's folder holds `meter.csv`, `watch.jsonl` (charge-watch's readings: battery %, currents,
   charger state; for a failed poll, its error text) and `join.txt`. Your charge-watch settings are left out. Attach `join.txt` to a
   [charging report](https://github.com/frame-commons/charge-watch/issues/new?template=charging-report.yml) and
   name the meter, charger and cable.

On an FNB58 (firmware v1.17, one unit): start the logger only while the meter shows its main measurement screen,
and only once per power-up. A second start, or a start from its menu, froze it until it was unplugged.""".split("\n")


def load():
    with open(DATA) as f:
        return json.load(f)


def cell(s):
    return str(s if s not in (None, "") else "–").replace("|", "\\|").replace("\n", " ")


def render(entries):
    out = ["# Charging reports", "",
           "Made by `tools/reports-table.py` from `data/reports.json`; don't edit this file by hand. Each row is one "
           f"[charging report]({REPO}/issues?q=label%3Areport) someone chose to share. Make your own with "
           "`./charge_watch.py report` (see the README).", "",
           "## Patterns so far", "", "| Pattern | Reports | Builds | What it means |", "|---|---|---|---|"]
    for pid, (title, explain) in cw.FINDINGS.items():
        rows = [e for e in entries if e.get("pattern") == pid]
        if not rows and pid in ("unplugged",):
            continue
        builds = sorted({e.get("build") or "?" for e in rows})
        out.append(f"| **{cell(title)}** | {len(rows)} | {cell(', '.join(builds)) if rows else '–'} | {cell(explain)} |")
    out += ["", *METER, "", "## Every report", ""]
    if not entries:
        out.append("None yet.")
    else:
        out += ["| Issue | Pattern | SteamOS build | Charger and cable | Charger offers | Asleep on the charger | Note |",
                "|---|---|---|---|---|---|---|"]
        for e in sorted(entries, key=lambda e: e.get("issue") or 0):
            pdos = ", ".join(f"{v:g} V" for v, _ in e.get("pdos") or []) or None
            sl = e.get("sleep") or {}
            sleep = None
            if sl.get("minutes"):
                sleep = f"{sl.get('soc_delta', '?'):+} % in {sl['minutes']} min" if isinstance(sl.get("soc_delta"), int) \
                    else f"? in {sl['minutes']} min"
            title = cw.FINDINGS.get(e.get("pattern"), (e.get("pattern"),))[0]
            out.append(f"| [#{e['issue']}]({REPO}/issues/{e['issue']}) | {cell(title)} | {cell(e.get('build'))} | "
                       f"{cell(e.get('charger'))} | {cell(pdos)} | {cell(sleep)} | {cell(e.get('note'))} |")
    return "\n".join(out) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a_ = sub.add_parser("add"); a_.add_argument("report"); a_.add_argument("--issue", type=int, required=True)
    a_.add_argument("--note")
    sub.add_parser("render"); sub.add_parser("check")
    a = p.parse_args(argv)
    entries = load()
    if a.cmd == "add":
        e = cw.summary_line(a.report)
        e = {k: e.get(k) for k in ("pattern", "build", "version", "charger", "pdos", "sleep")}
        e["issue"] = a.issue
        if a.note:
            e["note"] = a.note
        entries = [x for x in entries if x.get("issue") != a.issue] + [e]
        with open(DATA, "w") as f:
            json.dump(entries, f, indent=1); f.write("\n")
    text = render(entries)
    if a.cmd == "check":
        try:
            with open(OUT) as f:
                same = f.read() == text
        except OSError:
            same = False
        if not same:
            print("REPORTS.md is out of date: run tools/reports-table.py render", file=sys.stderr)
        return 0 if same else 1
    with open(OUT, "w") as f:
        f.write(text)
    print(f"wrote {OUT} ({len(entries)} report(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
