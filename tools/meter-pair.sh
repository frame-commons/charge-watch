#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# meter-pair.sh: record a USB-C power meter on this computer and charge-watch's own view on the headset, side by
# side, stamped on this computer's clock, so the two can be compared afterwards (tools/meter-join.py).
#
#   tools/meter-pair.sh [--host frame] [--every 30] [--for 4h] [--label frame-charge] [--out DIR]
#                       [--meter-cmd CMD | --no-meter] [--remote-cmd CMD | --no-frame]
#                       [--stall 120] [--check-every 60] [--on-void CMD] [--no-join] [--window 20]
#
# Meter side: by default `usbmeter log --label LABEL --out DIR/meter.csv --quiet` (our own FNIRSI FNB58
# reader, not published; any meter works if --meter-cmd writes the same CSV to $METER_CSV: a header line with at
# least `t` (Unix seconds, this computer's clock) and `watts`, then one row per sample; `volts` and `amps` are
# used when present).
# Headset side: every --every seconds, over ssh, `date +%s.%N; ~/.local/bin/charge-watch status --json`, one JSON
# line per poll in DIR/watch.jsonl with this computer's time before and after the call, and the headset's own
# clock (the join uses it to correct the charge daemon's timestamps). --host local runs --remote-cmd here instead
# of over ssh (dry runs on fake sysfs).
#
# A watcher checks once a minute (--check-every): the meter CSV still growing, a good poll within --stall seconds,
# both recorders alive (--stall 0: polls that fail, a sleeping headset, are counted, never void the run; the meter
# checks still guard it). On the first sign of trouble it writes the reason to DIR/VOID, says so at once (stderr,
# and --on-void CMD with the reason in $VOID_REASON), and stops the run. Ctrl-C or --for ends it cleanly; then
# tools/meter-join.py DIR prints where the meter and charge-watch disagree (unless --no-join; --window is its
# averaging window in seconds).
#
# Nothing here changes the headset: it only reads `charge-watch status`. Files: DIR only. Nothing leaves this
# computer except the ssh connection to the headset you name.
set -u
here=$(cd "$(dirname "$0")" && pwd)

host=frame every=30 dur="" label=frame-charge out="" meter_cmd="" no_meter=0 no_frame=0
remote_cmd='~/.local/bin/charge-watch status --json' stall=120 check_every=60 on_void="" no_join=0 window=20
usage() { awk 'NR>2 && !/^#/{exit} NR>2{sub(/^# ?/,""); print}' "$0"; }
while [ $# -gt 0 ]; do
    case "$1" in
        --host) host=$2; shift ;;
        --every) every=$2; shift ;;
        --for) dur=$2; shift ;;
        --label) label=$2; shift ;;
        --out) out=$2; shift ;;
        --meter-cmd) meter_cmd=$2; shift ;;
        --no-meter) no_meter=1 ;;
        --remote-cmd) remote_cmd=$2; shift ;;
        --no-frame) no_frame=1 ;;
        --stall) stall=$2; shift ;;
        --check-every) check_every=$2; shift ;;
        --on-void) on_void=$2; shift ;;
        --no-join) no_join=1 ;;
        --window) window=$2; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "meter-pair: unknown option $1 (try --help)" >&2; exit 2 ;;
    esac
    shift
done
[ "$no_meter" = 1 ] && [ "$no_frame" = 1 ] && { echo "meter-pair: --no-meter and --no-frame leave nothing to record" >&2; exit 2; }

secs() {  # 90 / 90s / 5m / 2h -> seconds
    case "$1" in
        *h) echo $(( ${1%h} * 3600 )) ;; *m) echo $(( ${1%m} * 60 )) ;; *s) echo "${1%s}" ;; *) echo "$1" ;;
    esac
}
for v in "$every" "$stall" "$check_every"; do
    case "$(secs "$v")" in ''|*[!0-9]*) echo "meter-pair: not a duration: $v" >&2; exit 2 ;; esac
done
every=$(secs "$every"); stall=$(secs "$stall"); check_every=$(secs "$check_every")
end_at=""
if [ -n "$dur" ]; then
    d=$(secs "$dur"); case "$d" in ''|*[!0-9]*) echo "meter-pair: not a duration: $dur" >&2; exit 2 ;; esac
    end_at=$(( $(date +%s) + d ))
fi

slug=$(printf '%s' "$label" | tr -c 'A-Za-z0-9_-' '-' | cut -c1-60)
out=${out:-"$HOME/charge-watch-meter/$(date -u +%Y%m%dT%H%M%SZ)-$slug"}
mkdir -p "$out" || exit 1
export RUN_DIR=$out METER_CSV=$out/meter.csv
WATCH=$out/watch.jsonl
: > "$out/pair.log"
say() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$out/pair.log" >&2; }
{
    printf 'label=%s\nhost=%s\nevery=%s\nstart_utc=%s\nmeter=%s\nremote=%s\n' "$label" \
        "$([ "$no_frame" = 1 ] && echo none || echo "$host")" "$every" "$(date -u +%FT%TZ)" \
        "$([ "$no_meter" = 1 ] && echo none || echo "${meter_cmd:-usbmeter log}")" \
        "$([ "$no_frame" = 1 ] && echo none || echo "$remote_cmd")"
} > "$out/run.txt"

pids=()
meter_pid="" poll_pid="" watch_pid=""

# ---- meter side ----
if [ "$no_meter" = 0 ]; then
    if [ -z "$meter_cmd" ]; then
        command -v usbmeter >/dev/null || { echo "meter-pair: no usbmeter on PATH: give --meter-cmd or --no-meter" >&2; exit 2; }
        meter_cmd='usbmeter log --label "$LABEL" --out "$METER_CSV" --quiet'
    fi
    LABEL=$label bash -c "$meter_cmd" > "$out/meter.out" 2>&1 &
    meter_pid=$!; pids+=("$meter_pid")
    say "meter: recording to $METER_CSV (pid $meter_pid)"
fi

# ---- headset side ----
poll_once() {
    local t0 t1 txt rc
    t0=$(date +%s.%N)
    if [ "$host" = local ]; then
        txt=$(bash -c "date +%s.%N; $remote_cmd" 2>&1); rc=$?
    else
        txt=$(ssh -n -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 \
              "$host" "date +%s.%N; $remote_cmd" 2>&1); rc=$?
    fi
    t1=$(date +%s.%N)
    T0=$t0 T1=$t1 RC=$rc python3 -c '
import json, os, sys
txt = sys.stdin.read()
first, _, rest = txt.partition("\n")
try:
    frame_now = float(first)
except ValueError:
    frame_now, rest = None, txt
try:
    status = json.loads(rest.strip().splitlines()[-1]) if rest.strip() else None
except (ValueError, IndexError):
    status = None
if isinstance(status, dict):
    status.pop("settings", None)   # your home path, speech command, push services: not needed, not kept
line = {"t0": float(os.environ["T0"]), "t1": float(os.environ["T1"]), "rc": int(os.environ["RC"]),
        "frame_now": frame_now, "status": status}
if status is None:
    line["error"] = rest.strip()[-400:]
print(json.dumps(line))' <<<"$txt" >> "$WATCH"
}
if [ "$no_frame" = 0 ]; then
    : >> "$WATCH"
    (
        trap 'exit 0' TERM
        while :; do
            poll_once
            sleep "$every" & wait $!
        done
    ) &
    poll_pid=$!; pids+=("$poll_pid")
    say "headset: polling $host every ${every}s into $WATCH (pid $poll_pid)"
fi

# ---- watcher (a separate background job: the long-test rule) ----
(
    trap 'exit 0' TERM
    last_size=-1 first=1
    while :; do
        sleep "$check_every" & wait $!
        why=""
        if [ -n "$meter_pid" ]; then
            if ! kill -0 "$meter_pid" 2>/dev/null; then why="the meter recorder exited ($(tail -n 2 "$out/meter.out" | tr '\n' ' '))"
            else
                size=$(stat -c %s "$METER_CSV" 2>/dev/null || echo 0)
                if [ "$size" -le "$last_size" ]; then why="the meter CSV stopped growing at $size bytes"; fi
                last_size=$size
            fi
        fi
        if [ -z "$why" ] && [ -n "$poll_pid" ] && [ "$stall" -gt 0 ]; then
            if ! kill -0 "$poll_pid" 2>/dev/null; then why="the headset poller exited"
            else
                good=$(python3 -c '
import json, sys
t = 0
for l in open(sys.argv[1]):
    try:
        d = json.loads(l)
    except ValueError:
        continue
    if d.get("status") is not None:
        t = d["t1"]
print(int(t))' "$WATCH" 2>/dev/null || echo 0)
                now=$(date +%s)
                if [ "$good" = 0 ] && [ "$first" = 1 ] && [ -s "$WATCH" ]; then
                    why="the first poll of $host failed: $(tail -n 1 "$WATCH" | cut -c1-300)"
                elif [ "$good" != 0 ] && [ $(( now - good )) -gt "$stall" ]; then
                    why="no good poll of $host for $(( now - good ))s: $(tail -n 1 "$WATCH" | cut -c1-300)"
                fi
            fi
        fi
        first=0
        if [ -n "$why" ]; then
            printf '%s\n' "$why" > "$out/VOID"
            say "VOID: $why"
            [ -n "$on_void" ] && VOID_REASON=$why RUN_DIR=$out bash -c "$on_void" >> "$out/pair.log" 2>&1
            kill -TERM "$$" 2>/dev/null
            exit 0
        fi
        printf '%s ok\n' "$(date +%H:%M:%S)" >> "$out/watch-ticks.txt"
    done
) &
watch_pid=$!
say "watcher: checking every ${check_every}s (pid $watch_pid); $([ "$stall" -gt 0 ] && echo "void after ${stall}s without a good poll" || echo "failed polls never void the run (--stall 0)")"

stopping=0
finish() {
    [ "$stopping" = 1 ] && return; stopping=1
    kill -TERM "$watch_pid" 2>/dev/null
    for p in "${pids[@]}"; do kill -TERM "$p" 2>/dev/null; done
    for p in "${pids[@]}"; do wait "$p" 2>/dev/null; done
    wait "$watch_pid" 2>/dev/null
    printf 'end_utc=%s\n' "$(date -u +%FT%TZ)" >> "$out/run.txt"
    [ -s "$out/meter.out" ] && say "meter: $(tail -n 2 "$out/meter.out" | tr '\n' ' ')"
    if [ -e "$out/VOID" ]; then say "run VOID: $(cat "$out/VOID")"; fi
    say "files: $out"
    if [ "$no_join" = 0 ]; then
        python3 "$here/meter-join.py" "$out" --window "$window" | tee "$out/join.txt"
    fi
}
trap 'finish; [ -e "$out/VOID" ] && exit 3; exit 130' INT
trap 'finish; [ -e "$out/VOID" ] && exit 3; exit 143' TERM

while :; do
    [ -n "$end_at" ] && [ "$(date +%s)" -ge "$end_at" ] && break
    [ -n "$meter_pid" ] && ! kill -0 "$meter_pid" 2>/dev/null && { say "the meter recorder ended"; break; }
    sleep 1 & wait $!
done
finish
[ -e "$out/VOID" ] && exit 3
exit 0
