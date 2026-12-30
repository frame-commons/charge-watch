#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""charge-watch: warn when a Steam Frame is plugged in but not actually charging.

  charge-watch run [--alert ...]        watch and warn out loud (the systemd user unit runs this)
  charge-watch status [--json]          one reading: what the charger and battery say, and the verdict
  charge-watch replay FILE [--json]     run the rules over a saved journal (journalctl -o json) and list alerts
  charge-watch test-alert [--push]      play the warning once (and send a test push), to check it reaches you
  charge-watch test-shutdown            play the low-battery shutdown warning; shows the power-off command, runs nothing
  charge-watch cancel                   cancel a shutdown countdown (also a button on the warning, where shown)
  charge-watch report [--sleep-test]    guided unplug/plug check (and sleep test) -> one text file to read and share
  charge-watch collect [--last]         the raw charge daemon + USB-C/PD logs, PD capabilities, sysfs -> one .tar.gz

Sources, best first (field names from SteamOS issue #2879):
  1. The charge daemon's status block, logged every ~20 s by deckard_charge_daemon. The lines come in any order;
     these values are made up:
       ---- Current State ----
       USB(1) - V: 15.0, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: C PD [PD_PPS]
       CHG(1) - V:  7.6, Flt:  8.8;  Cur:  1.10, Lim:  1.0;  Stat: Not charging
       FG INT - V: 7.600;            Cur: -1.20;             SOC:  42 %
       QPH(2) - Sel: 2; Load: 0xE
  2. sysfs: the battery fuel gauge (status, current_now, temp), the charger chip's status_detailed
     (Input OK / IMP Trigger / QPH2), whether a USB supply is online, and /run/deckardcharger/typec_contract.
     The fuel gauge is what counts: the charger chip's own status is not reliable while it is stuck.

Warnings. Each must last its whole hold time, and none fires at 95 % or above:
  stuck         charger in QPH2 with no input (Input OK 0 + IMP Trigger 1 or QPH2 1, or QPH(2) / "QPH2 Entered" /
                "Entering QPH2" / "Sel: 1->2" with < 0.10 A in): the #2879 bug. "Exiting QPH2" right after entry
                cancels the entry. Once input fell to ~0 A on entry, no input after "QPH2 Timeout, Exiting" (the
                AICL reruns that never finish) stays "stuck" until real current comes back or it is unplugged.
  no-input      plugged in, but under 0.05 A comes in, or Input OK 0 without QPH2 (the power-bank variant), or
                pm8550b-charger aicl_state 66560 with its online 0: one tester's 50 mA signature (#2879), named in a
                written "likely" note (status, notification, push), never spoken; skipped where the file is missing
  no-power      the USB-C port saw a charger on the CC line (tcpm reached SNK_DEBOUNCED, in typec-logger-wrapper.sh's
                lines) but VBUS never came, for the whole hold: no power at all, so every other reading says unplugged.
                Needs the journal (not with --sysfs-only); said with the no-input clip
  Low current alone counts for neither while the charger chip reads Input OK 1 and CV 1: a full or
  charge-limited battery topping off (a healthy unit on Valve's 45 W charger, #2879).
  cant-keep-up  the gauge shows the battery losing charge while real current comes in: charger too weak
  discharge     the gauge shows the battery losing charge while plugged in, cause unknown
  draining      backstop: the battery % fell by >= --drop points within --window while plugged in
  slow          5 V only (said once per plug-in; it may still charge, slowly)
  sourcing      not an alarm: the headset powers what is plugged in (said once per attach, calmly)
Once a reseat or charger swap has not helped and the input is still ~0 A, the warning gives the next step instead of
"reseat": a plain 5 V source, then unplug and power off. None of this fixes the bug; on our own unit nothing did.

Alerts are loud on purpose: an alarm played --beeps times, with the volume raised to at least --volume-floor (and
unmuted) for the alarm, then put back. Severe warnings repeat every --repeat s, every --repeat-low s at 15 % or
below. Optional phone push (ntfy, Pushover, Discord, any webhook) is set in ~/.config/charge-watch/config.json.

Optional auto-shutdown (--shutdown-at N, off by default): at N % or below and not charging, plugged in or not, it
warns, counts down --countdown s, and powers off, unless charging starts first. It is a last resort, not protection:
#2879 has units that drained while powered off on a stuck charger and never came back. After it shuts down, unplug
it and charge it on a charger that works. It cannot help while the headset is asleep. It never powers off in the first
--startup-grace s after boot (default 300, awake time). `charge-watch cancel`, or the Cancel button on the warning where
the desktop shows one, stops a countdown and holds off until the battery charges again, climbs back above N %, or the
headset sleeps.

Blind spots: it runs only while the headset is awake. Asleep (charging by firmware) and powered off it cannot
watch or warn, and #2879 has units that died in exactly those states.
Nothing leaves the device unless you set up push; then only the warning text and battery % go to the service you
name. Events go to ~/.local/state/charge-watch/events.jsonl.
"""
import argparse, getpass, glob, io, json, math, os, re, select, shlex, shutil, signal, socket, struct, subprocess, sys, \
    tarfile, tempfile, textwrap, threading, time, urllib.parse, urllib.request, wave

DAEMON = "deckard_charge_daemon"
TYPEC_LOGGER = "typec-logger-wrapper.sh"   # SteamOS logs the tcpm USB-C/PD state machine under this name
LOG_LINES = 400                            # typec lines come ~40 per plug-in, so more than the daemon alone
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "charge-watch")
CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "charge-watch", "config.json")

# ---------- parsing the daemon's status block ----------

NUM = r"(-?\d+(?:\.\d+)?)"
PATTERNS = {
    "qph": re.compile(r"QPH\((\d+)\)"),
    # Entry into QPH2, in the forms #2879 logs show: 'QPH2 Entered' (after its QPH(2) line), 'AICL ICL at max
    # (3000 mA) - Entering QPH2', and the switch itself 'QPH(1) - Sel: 1->2' (GallsVital's 100 W bank, 2026-11-24).
    "entered": re.compile(r"\bQPH2 Entered\b|\bEntering QPH2\b|QPH\(\d+\) - Sel:\s*\d+\s*->\s*2\b"),
    # Leaving it: 'Exiting QPH2 - Low Current and No Load' (a healthy, full unit on Valve's 45 W charger, right after
    # entry) and 'QPH2 Timeout, Exiting' (the 100 W bank, 20 s after entry).
    "exited": re.compile(r"\bExiting QPH2\b|\bQPH2 Timeout, Exiting\b"),
    "usb": re.compile(r"USB\((\d+)\) - V:\s*" + NUM + r",\s*Neg:\s*" + NUM + r";\s*Cur:\s*" + NUM + r",\s*Neg:\s*" + NUM),
    "fg": re.compile(r"FG INT - V:\s*" + NUM + r";\s*Cur:\s*" + NUM + r";\s*SOC:\s*(\d+)\s*%"),
    "chg": re.compile(r"CHG\((\d+)\) - V:\s*" + NUM + r".*?Cur:\s*" + NUM + r".*?Stat:\s*([A-Za-z][A-Za-z ]*?)\s*$"),
    # Temperature lines, new in the SteamOS beta of 2026-11-23 (#2879): 'BAT TEMP - PMIC:  38.0 C;  FG:  36.0 C'
    # and 'CHG TEMP - 0x0101 OK: 1/1, ... Cold: 0/0, Hot: 0/0, WarmCool: 0'. Matched loosely: the strings are new.
    "temp": re.compile(r"\bTEMP\b.*?\bPMIC:?\s*" + NUM + r"(?:\s*C\b)?(?:.*?\bFG:?\s*" + NUM + r")?", re.I),
    "chg_temp": re.compile(r"\bTEMP\b.*?\bHot:\s*(\d+)(?:\s*/\s*(\d+))?", re.I),
}
# One-off lines, kept by the block they fall in (or alone, as a partial block); none of them is a reading, so a
# second one does not start a new block.
EVENTS = {
    # The daemon saying heat limits charging: 'Too warm for full charging managed with the fuel gauge prescription'
    # (a tester's five boots on the 2026-11-23 beta, #2879: at every daemon start). Loose: the beta's strings are new.
    "heat": re.compile(r"\btoo (?:warm|hot)\b|\bover[- ]?temp|\bJEITA\b|\b(?:thermal|temperature)\b.*?\b(?:limit|stop|paus|"
                       r"suspend|throttl|reduc)|\b(?:warm|hot)\b.*?\bcharg", re.I),
    # Early signs of the input collapsing (one #2879 log, minutes before its input fell to 0 A): a failed write of
    # the charge current, then 'QPH2 dropout #1: USB 3.7 V 0.0 A (contract 15.0 V 3.00 A) ...' and
    # 'Exiting QPH2 - USB Voltage Drop'.
    "early": re.compile(r"\bWrite\b.*?\bto\s+/sys/\S*power_supply\S*\s+failed|\bdropout\b|\bvoltage drop\b", re.I),
}
STATUS_LINE = re.compile(r"\bPMIC:|\bHot:\s*\d|---- Current State|^\s*(?:USB|CHG|QPH)\(\d+\)|^\s*FG INT")
HEADER = "---- Current State ----"
BLOCK_GAP = 3.0   # s: lines of one block are logged together; a longer gap starts a new block


def message_text(msg):
    """journald's MESSAGE is a string, or a byte array for non-UTF-8 text."""
    if isinstance(msg, list):
        return bytes(msg).decode(errors="replace")
    return msg or ""


class BlockParser:
    """Groups daemon lines into status blocks, whatever order the lines come in. A block ends at the next header,
    when one of its fields repeats, or after BLOCK_GAP s of quiet (`stale`). feed() returns a finished block or
    None; each block is a dict with only the fields it carried."""

    def __init__(self):
        self.cur, self.seen, self.last_t = None, set(), None

    def _start(self, t):
        self.cur, self.seen = {"t": t, "src": "daemon"}, set()

    def feed(self, t, line):
        out = None
        if self.cur is not None and self.last_t is not None and t - self.last_t > BLOCK_GAP:
            out = self.flush()
        self.last_t = t
        if HEADER in line:
            done = self.flush()
            self._start(t)
            return done or out
        got = {}
        for key, pat in PATTERNS.items():
            m = pat.search(line)
            if m:
                got[key] = m
        if not STATUS_LINE.search(line):      # a status reading is never a heat or early-sign line
            for key, pat in EVENTS.items():
                if pat.search(line):
                    got[key] = line.strip()
        if not got:
            return out
        # A repeated reading starts a new block; a second entry/exit or event line does not ('AICL ICL at max -
        # Entering QPH2' then 'QPH2 Entered' is one entry, #2879).
        if self.cur is not None and (set(got) & self.seen) - {"entered", "exited"} - set(EVENTS):
            out = self.flush() or out
        if self.cur is None:
            self._start(t)
        self.seen |= set(got)
        c = self.cur
        if "qph" in got:
            c["qph"] = int(got["qph"].group(1))
        if "entered" in got:
            c["qph"] = 2
        if "exited" in got and c.get("qph") == 2:
            del c["qph"]           # it left QPH2 again: this block no longer says it is in it
        if "usb" in got:
            m = got["usb"]
            c.update(usb_online=int(m.group(1)), usb_v=float(m.group(2)), usb_neg_v=float(m.group(3)),
                     usb_cur=float(m.group(4)), usb_neg_a=float(m.group(5)))
        if "fg" in got:
            c["fg_cur"], c["soc"] = float(got["fg"].group(2)), int(got["fg"].group(3))
        if "chg" in got:
            c["chg_cur"], c["chg_stat"] = float(got["chg"].group(3)), got["chg"].group(4)
        if "temp" in got:
            m = got["temp"]
            c["pmic_temp"] = float(m.group(1))
            if m.group(2) is not None:
                c["fg_temp"] = float(m.group(2))
        if "chg_temp" in got:
            m = got["chg_temp"]
            c["chg_hot"] = int(m.group(1) != "0" or (m.group(2) or "0") != "0")
        for key in EVENTS:
            if key in got:
                c.setdefault(key, []).append(got[key])
        return out

    def flush(self):
        """End the current block and return it (None if it carried nothing)."""
        c = self.cur
        self.cur, self.seen = None, set()
        return c if c and len(c) > 2 else None

    def stale(self, now):
        """For live use: end a block that has been quiet for BLOCK_GAP s."""
        if self.cur is not None and self.last_t is not None and now - self.last_t > BLOCK_GAP:
            return self.flush()
        return None


# The USB-C port's own log (tcpm, as SteamOS's typec-logger-wrapper.sh writes it). A charger's pull-up on the CC
# line is seen first; the port then waits in SNK_DEBOUNCED for VBUS, and goes on to SNK_ATTACHED the moment VBUS
# is there (in our own 41 plug-ins, within a millisecond). Since Linux's tcpm stopped resetting the port there, a
# charger whose VBUS never arrives leaves it waiting in SNK_DEBOUNCED with nothing more logged: the cable is seen,
# no power is, and the power supply stays offline, so every other rule reads the headset as unplugged.
TCPM_LINE = re.compile(r"(?<!pending )state change \w+ -> \w+|\bVBUS (?:on|off)\b|\[state \w+, polarity|"
                       r"\bAlternate mode \d+: SVID")
TCPM_STATE = re.compile(r"(?<!pending )state change \w+ -> (\w+)")


class PortWatch:
    """Reads the tcpm lines; waiting(t) is how long a charger has been seen on the CC line with no VBUS, or None.
    src_since: the headset itself powers what is plugged in (SRC_ATTACHED), the wrong way round for a power bank."""

    def __init__(self):
        self.since = None
        self.src_since = None # since when the port has been a power source, for whatever is plugged in
        self.src_mode = False # that something named an alternate mode (a display adapter): an accessory, for sure
        self.seen = False     # any state line at all: without one, sysfs has to say who powers whom
        self.plugins = 0      # how many times something with a charger's CC pull-up was plugged in

    def feed(self, t, line):
        m = TCPM_STATE.search(line)
        if m:
            st, self.seen = m.group(1), True
            if st in ("SRC_ATTACHED", "SRC_READY"):
                if self.src_since is None:
                    self.src_since, self.src_mode = t, False
            elif st.startswith("SNK_") or "UNATTACHED" in st or st in ("TOGGLING", "PORT_RESET", "INVALID_STATE"):
                self.src_since = None
            if st == "SNK_DEBOUNCED":
                if self.since is None:
                    self.since = t
                    self.plugins += 1
            else:                         # attached (VBUS came), unattached, reset, a role swap: not waiting
                self.since = None
        elif re.search(r"\bVBUS on\b", line) or (re.search(r"\[state \w+, polarity", line) and "disconnected]" in line):
            self.since = None
        elif "Alternate mode" in line:
            self.src_mode = True

    def waiting(self, t):
        return None if self.since is None else max(0.0, t - self.since)


def samples_from_lines(pairs, port=None):
    """Status blocks from the daemon's lines. tcpm lines among them go to `port` (a PortWatch) and nowhere else."""
    bp = BlockParser()
    for t, line in pairs:
        if TCPM_LINE.search(line):
            if port is not None:
                port.feed(t, line)
            continue
        s = bp.feed(t, line)
        if s:
            yield s
    s = bp.flush()
    if s:
        yield s


# ---------- sysfs ----------

def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _num(v, scale=1.0):
    try:
        return int(v) / scale
    except (TypeError, ValueError):
        return None


DETAIL = re.compile(r"([A-Z][A-Za-z0-9 _]*?):\s*(-?\d+)")


def parse_detail(text):
    """The charger chip's `status_detailed`: 'Name: value' pairs, one or several per line -> {name: int}."""
    return {k.strip(): int(v) for k, v in DETAIL.findall(text or "")}


def qph2_stuck(detail):
    """The #2879 bug in the charger chip's status_detailed: no input accepted (Input OK 0) together with the
    impedance trigger QPH2 entry sets (IMP Trigger 1), or a QPH2 field of 1 where the driver shows one. Input OK 0
    with both at 0 is the separate power-bank case (no-input)."""
    return bool(detail) and detail.get("Input OK") == 0 and (detail.get("IMP Trigger") == 1 or detail.get("QPH2") == 1)


def topping_off(detail):
    """The charger chip accepts input (Input OK 1) and holds the battery at its target voltage (CV 1): a full or
    charge-limited battery takes almost no current, which is not a fault. A healthy replacement unit on Valve's 45 W
    charger shows exactly this at full, with QPH2 lines in its log (#2879, KangaBearSkippy, 2026-11-18)."""
    return bool(detail) and detail.get("Input OK") == 1 and detail.get("CV") == 1


# One tester's signature on #2879 (CameronGBell, an INIU B64 bank, 2026-11-27): after the switch to 15 V the
# PM8550B charger's input stays at its 50 mA minimum, and pm8550b-charger/aicl_state reads 66560 while its online
# reads 0. Not confirmed on other units, and aicl_state may not exist on every kernel: read only if it is there.
CHARGER = "pm8550b-charger"
AICL_FLOOR = 66560
LIKELY = {
    "aicl-50ma": "Likely match, from one tester's report only: the charger's input looks stuck at its 50 mA "
                 "minimum after the switch to 15 V (pm8550b-charger aicl_state 66560, online 0). That tester, on "
                 "a power bank, posted a possible workaround on SteamOS #2879: "
                 "https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7223902695 . It needs "
                 "Developer Mode, sudo and an unsigned kernel module; charge-watch does not run or include it. "
                 "Read the thread before trying it.",
}


def aicl_floor(s):
    """The one-tester 50 mA signature: aicl_state 66560 while the charger chip is offline. Whether a cable or bank
    is attached is the caller's check (plugged() / seen())."""
    return s.get("aicl_state") == AICL_FLOOR and s.get("chg_online") == 0


def likely(s):
    """The id of a named likely cause for this sample (a key of LIKELY), or None."""
    return "aicl-50ma" if aicl_floor(s) else None


def read_sysfs(root="/sys/class/power_supply", run_dir="/run/deckardcharger", typec=None):
    """The battery's fuel gauge (preferred over the charger chip), whether a USB supply is online, the offered
    voltage, and the charger chip's status_detailed if present.
    Plugged in also counts when a USB-C partner is attached and a power contract of 4.5 V or more stands, even with
    every supply offline: the power-bank case in #2879 (15 V agreed, Input OK 0, the charger chip offline)."""
    s = {"t": time.time(), "src": "sysfs"}
    online, bats = False, []
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        name, typ = os.path.basename(d), _read(os.path.join(d, "type"))
        if os.path.exists(os.path.join(d, "status_detailed")):
            s["detail"] = parse_detail(_read(os.path.join(d, "status_detailed")))
        if typ == "Battery" and "charger" not in name:
            bats.append(d)
        elif (typ in ("USB", "USB_C", "USB_PD", "Mains") or name.startswith("tcpm-source")) \
                and _read(os.path.join(d, "online")) == "1":
            online = True
            v = _num(_read(os.path.join(d, "voltage_now")) or _read(os.path.join(d, "voltage_max")), 1e6)
            if v:
                s["usb_neg_v"] = max(s.get("usb_neg_v", 0), v)
    bats.sort(key=lambda d: (not os.path.basename(d).startswith("max1720x"), d))  # the Frame's fuel gauge first
    if bats:
        d = bats[0]
        cap = _num(_read(os.path.join(d, "capacity")))
        s["soc"] = int(cap) if cap is not None else None
        s["bat_status"] = _read(os.path.join(d, "status"))
        s["bat_cur"] = _num(_read(os.path.join(d, "current_now")), 1e6)
        s["bat_temp"] = _num(_read(os.path.join(d, "temp")), 10)
        s["bat_avg"] = _num(_read(os.path.join(d, "current_avg")), 1e6)       # the gauge's own running average
        s["charge_mah"] = _num(_read(os.path.join(d, "charge_now")), 1e3)
    aicl = _num(_read(os.path.join(root, CHARGER, "aicl_state")))   # None when missing or unreadable
    if aicl is not None:
        s["aicl_state"] = int(aicl)
        on = _num(_read(os.path.join(root, CHARGER, "online")))
        if on is not None:
            s["chg_online"] = int(on)
    if _read(os.path.join(run_dir, "ac_status")) == "Connected":
        online = True
    typec = typec or os.path.join(os.path.dirname(os.path.abspath(root)), "typec")
    if typec_sourcing(typec):
        s["sourcing"] = 1
    m = re.search(r"Voltage=(\d+)mV", _read(os.path.join(run_dir, "typec_contract")) or "")
    if m and not s.get("sourcing"):
        s["usb_neg_v"] = int(m.group(1)) / 1000
        if s["usb_neg_v"] >= 4.5 and glob.glob(os.path.join(typec, "port*-partner")):
            online = True     # the partner exists only while something is attached, so a stale contract can't count
    s["usb_online"] = 1 if online else 0
    return s


def typec_sourcing(typec):
    """sysfs: something is attached, the port's power role is source, and it is no alternate-mode accessory."""
    for partner in glob.glob(os.path.join(typec, "port*-partner")):
        port = partner[:-len("-partner")]
        if "[source]" in (_read(os.path.join(port, "power_role")) or "") and \
                not glob.glob(os.path.join(partner, os.path.basename(partner) + ".*")):
            return True
    return False


def merge_sysfs(s, sysfs):
    """Add the fuel gauge, temperature and charger-chip detail to a daemon block."""
    for k in ("bat_status", "bat_cur", "bat_avg", "charge_mah", "bat_temp", "detail", "aicl_state", "chg_online", "sourcing"):
        if sysfs.get(k) is not None:
            s.setdefault(k, sysfs[k])
    if "usb_online" not in s and "usb_online" in sysfs:
        s["usb_online_sysfs"] = sysfs["usb_online"]
    return s


# ---------- rules ----------

DEFAULTS = {"drop": 2, "window": 600, "hold": 60, "weak_hold": 19, "drain_hold": 90, "slow_hold": 120, "repeat": 60,
            "repeat_low": 30, "low": 15, "episode": 1800, "real_input": 30, "load_window": 180, "source_hold": 10, "hot": 42.0, "full": 95, "replug": 45, "heat_window": 600,
            "volume_floor": 0.8, "beeps": 3, "push_repeat": 600,
            "shutdown_at": None, "shutdown_hold": 60, "countdown": 60, "startup_grace": 300, "voice": "auto"}

MESSAGES = {
    "stuck": "Power warning. Plugged in, but the charger is stuck and taking no power. "
             "Reseat the cable, or try another charger or cable.",
    "no-input": "Power warning. Plugged in, but no power is coming in. Reseat the cable, or try another charger or cable.",
    "no-power": "Power warning. A charger is connected, but no power reaches the headset. Reseat the cable, or try "
                "another charger or cable. If none of them works, contact Steam Support.",
    "cant-keep-up": "Power warning. The charger can't keep up and the battery is going down. "
                    "Use a stronger charger or a better cable.",
    "discharge": "Power warning. Plugged in, but the battery is discharging. Reseat the cable, or try another charger or cable.",
    "draining": "Power warning. The headset is plugged in but the battery is going down. "
                "Reseat the cable, or try another charger or cable.",
    "hot": "Charging paused: the battery is too hot. Let the headset cool. Take it off your face, and out of the sun. "
           "This is heat, not the charger bug.",
    "slow": "Slow charger. Only five volts. The headset may not keep up while in use.",
    # Said in place of the warnings above once reconnecting has been tried and the input still reads ~0 A.
    "next-5v": "Power warning. The charger was reconnected and still no power is coming in. Next, try a plain five "
               "volt source: a computer's USB-A port, or a basic charger. If nothing works, unplug the headset and "
               "power it off.",
    "next-off": "Power warning. Still no power coming in, and a five volt source did not help either. Unplug the headset "
                "and power it off to save the battery. Then contact Steam Support.",
    "sourcing": "The headset is giving power to whatever is plugged into it. For an accessory that is normal. A charger or "
                "power bank is not charging it: unplug that, and plug it in again.",
    "ok": "Charging again.",
    "shutdown-warn": "Battery low and not charging. Shutting down in {countdown} seconds. "
                     "Plug into a charger that works to cancel.",
    "shutdown-cancel": "Charging. Shutdown cancelled.",
    "shutdown-held": "Shutdown cancelled. It won't shut down again until the battery has charged. "
                     "Plug into a charger that works.",
    "poweroff-failed": "Could not shut down by itself. The battery is nearly empty: shut the headset down now, "
                       "or plug it into a charger that works.",
    "poweroff": "Shutting down now. Unplug this charger: the battery can still drain while off. "
                "Charge it on a different charger, and check the battery goes up.",
}
TITLES = {"stuck": "charger stuck, not charging", "no-input": "plugged in, no power coming in",
          "no-power": "charger connected, no power at all",
          "cant-keep-up": "charger can't keep up", "hot": "charging limited by battery temperature", "discharge": "discharging while plugged in",
          "draining": "battery dropping while plugged in", "slow": "slow 5 V charger", "ok": "charging again",
          "sourcing": "powering what is plugged in, not charging", "next-5v": "still no power after reconnecting", "next-off": "still no power: unplug it and power it off",
          "shutdown-warn": "low battery, shutting down soon", "shutdown-cancel": "shutdown cancelled",
          "shutdown-held": "shutdown cancelled by you",
          "poweroff": "shut down, battery low: unplug it", "poweroff-failed": "could not shut down, do it by hand",
          "test": "test alert"}
SEVERE = ("stuck", "no-input", "no-power", "hot", "cant-keep-up", "discharge", "draining")  # most specific first
# The warnings that can mean "no power comes in"; for the last two only while the input reads ~0 A.
NO_INPUT_KINDS = ("stuck", "no-input", "no-power", "discharge", "draining")
URGENT = SEVERE + ("shutdown-warn", "poweroff", "poweroff-failed")


def plugged(s):
    """True / False, or None when this sample does not say (a partial block)."""
    if "usb_online" in s:
        if s.get("src") == "daemon":
            # Real current coming in is a charger, however low its voltage: a weak 5 V one sags to about
            # 4.3 V under load, and counting that as unplugged kept every warning quiet while the battery ran down.
            return s["usb_online"] == 1 and ((s.get("usb_v") or 0) >= 4.5 or (s.get("usb_cur") or 0) >= 0.10)
        return s["usb_online"] == 1
    if "usb_online_sysfs" in s:
        return s["usb_online_sysfs"] == 1
    return None


def battery_current(s):
    return s.get("bat_cur") if s.get("bat_cur") is not None else s.get("fg_cur")


def not_charging_for_sure(s):
    """For powering off, every source must agree it is not charging: no current into the battery by the daemon's
    gauge line or by sysfs (whose sign is not confirmed on every driver), and no Charging/Full status."""
    for cur in (s.get("fg_cur"), s.get("bat_cur")):
        if cur is not None and cur > 0.05:
            return False
    if s.get("bat_status") in ("Charging", "Full"):
        return False
    return s.get("fg_cur") is not None or s.get("bat_cur") is not None or s.get("bat_status") is not None


# Two sensors claim the battery's temperature. FG (and sysfs `temp`) is the fuel gauge's own. PMIC is the charger
# chip's reading of its battery thermistor input (the ADC channel `battery_temp`; board and chip temperatures are other
# channels). The two agree within a degree or so at rest, but the PMIC one jumps with the load: at 2 A and more out of
# the battery it read 5 °C higher on average and up to 10, and fell back when the load did. Where each sits is not
# documented, so which is nearer the cells is not known. At PMIC readings up to 48 °C (gauge 38) the chip's own
# `Hot` flag stayed 0, so a high PMIC reading alone is no sign that charging is limited. Hence: the gauge decides, the
# PMIC reading counts only where there is no gauge reading, and where they are apart both are named.
APART = 3.0     # °C


def battery_temp(s):
    """The battery temperature the rules use: the fuel gauge's (sysfs, else the daemon's FG reading), else the charger
    chip's (PMIC). None when the sample carries none."""
    return next((s[k] for k in ("bat_temp", "fg_temp", "pmic_temp") if s.get(k) is not None), None)


def temp_text(s):
    """'35 °C', or '35 °C by the fuel gauge, 43 °C by the charger chip' when the two sensors are apart; '' for none."""
    t, pmic = battery_temp(s), s.get("pmic_temp")
    if t is None:
        return ""
    if pmic is not None and abs(pmic - t) >= APART:
        return f"{t:.0f} °C by the fuel gauge, {pmic:.0f} °C by the charger chip"
    return f"{t:.0f} °C"


HOT_NOTE = ("The battery is hot too{temp}. Heat can pause charging, but it does not cut the power "
            "coming in, so heat alone does not explain this. Let it cool anyway: off your face, out of the sun.")
# Written, never spoken: what is left to try when nothing comes in. Not a promise: on our own unit (2026-12-29) a
# 5 V source did not help either.
LADDER = ("If that does not help, try a plain 5 V source: a computer's USB-A port, or a basic charger. Some owners report "
          "that it helps; it is not a cure. If nothing works, unplug the headset and power it off to save the battery.")
NEXT_NOTE = "What charge-watch sees: {what}. The five volt tip comes from other owners; it is not a cure."
HOT_DETAIL = ("Power is still coming in, but the battery's temperature limit is holding charging back. It is not the "
              "QPH2 bug of SteamOS #2879 and not a fault: charging resumes once the battery cools.")


def charging_now(s):
    cur = battery_current(s)
    if cur is not None:
        return cur > 0.05
    return (s.get("bat_status") or s.get("chg_stat")) in ("Charging", "Full")


def minutes_to_empty(charge_mah, readings, gauge_avg=None):
    """Minutes until the battery is empty at its present draw, or None when that would be a guess. readings: recent
    [(t, amps)], negative = discharging. It needs three over 40 s or more, most of them near their median; with
    fewer, the gauge's own average if it agrees with the last reading."""
    if not charge_mah or charge_mah <= 0 or not readings:
        return None
    amps = sorted(a for _, a in readings)
    med, avg = amps[len(amps) // 2], None
    near = [a for a in amps if abs(a - med) <= 0.4 * abs(med)]
    if len(amps) >= 3 and readings[-1][0] - readings[0][0] >= 40:
        if len(near) >= 0.75 * len(amps):
            avg = sum(near) / len(near)
    elif gauge_avg is not None and abs(gauge_avg - readings[-1][1]) <= 0.4 * abs(gauge_avg):
        avg = gauge_avg
    if avg is None or avg > -0.2:             # charging, or so little that the time says nothing
        return None
    m = charge_mah / 1000 / -avg * 60
    return m if m <= 360 else None


def time_left_text(m):
    """Rounded down: 'about 35 minutes to empty at this rate.'; '' for None."""
    if m is None:
        return ""
    if m < 5:
        return "Less than 5 minutes to empty at this rate."
    m = int(m // 5 * 5) if m < 120 else int(m // 30 * 30)
    return f"About {m} minutes to empty at this rate." if m < 120 else f"About {m / 60:g} hours to empty at this rate."


class Rules:
    """Feed samples in time order; `step` returns the warnings that are active (held long enough) now."""

    def __init__(self, **kw):
        self.o = {**DEFAULTS, **{k: v for k, v in kw.items() if v is not None}}
        self.hist, self.since, self.active = [], {}, []
        self.qph2_dropped = False   # this plug-in, input fell to ~0 A on entering QPH2 and has not come back
        self.chg_t = None           # when the current stretch of charging readings began
        self.unplug_t = None        # when the current unplugged stretch began
        self.heat_t = None          # the last time the daemon said heat limits charging
        self.early = []             # this plug-in's early signs of the input collapsing: [(t, line)]
        self.heat = False           # this sample counts as hot: a reading at `hot` or over, the Hot flag, a heat line
        self.temp = ""              # this sample's battery temperature in words (temp_text)
        self.src_t = None           # since when the headset has been powering what is plugged in (also names the attach)
        self.load = []              # recent battery currents, plugged in or not: [(t, amps)]
        self.no_input = False       # this sample: plugged in, and no input current (or none at all: no-power)
        self._events = []           # early-sign and heat lines not yet taken by take_events()
        # One stretch of no input across replugs: when it was last seen, the port's plug-in count at its start, whether it
        # was reconnected since, whether a 5 V source was among the tries, and since when real input has come back.
        self.ep_t = self.ep_plugins = self.ep_5v_t = self.ep_real_t = None
        self.ep_replug = self.ep_off = self.ep_5v = False
        self.port = PortWatch()     # the USB-C port's own log: a charger seen on the CC line, no VBUS

    def _reset(self):
        self.hist, self.since, self.active = [], {}, []
        self.qph2_dropped, self.early, self.chg_t = False, [], None

    def _episode(self, s, connected):
        """Remember across replugs that no input came, until real input has lasted `real_input` s or nothing has
        been plugged in for `episode` s. A drop of the cable is a reconnect only once something is back in."""
        t = s["t"]
        if self.ep_t is not None and t - self.ep_t > self.o["episode"]:
            self.ep_t = None
        if not connected:
            self.ep_off, self.ep_5v_t = True, None
            return
        cur = s.get("usb_cur")
        if (cur is not None and cur >= 0.10) or (cur is None and not self.no_input and charging_now(s)):
            if self.ep_real_t is None:       # a second or two of current on plugging in is not a recovery
                self.ep_real_t = t
            if t - self.ep_real_t >= self.o["real_input"]:
                self.ep_t = None
            return
        self.ep_real_t = None
        if not self.no_input:
            return
        if self.ep_t is None:
            self.ep_plugins, self.ep_5v_t = self.port.plugins, None
            self.ep_replug = self.ep_off = self.ep_5v = False
        self.ep_t = t
        if self.ep_off or self.port.plugins != self.ep_plugins:
            self.ep_replug = True
        v = s.get("usb_neg_v")
        if v is None or not 4.0 <= v <= 5.5:
            self.ep_5v_t = None
        elif self.ep_5v_t is None:
            self.ep_5v_t = t
        elif t - self.ep_5v_t >= self.o["weak_hold"]:
            self.ep_5v = True

    def _sourcing(self, s):
        """The headset has been powering what is plugged in for `source_hold` s, and that is not a known accessory."""
        t, port = s["t"], self.port
        if port.seen:
            self.src_t = None if port.src_mode else port.src_since
        elif not s.get("sourcing"):
            self.src_t = None
        elif self.src_t is None:
            self.src_t = t
        return self.src_t is not None and t - self.src_t >= self.o["source_hold"]

    def say(self, kind):
        """The message for a warning (a key of MESSAGES): the warning's own, or, once reconnecting has been tried and
        still nothing comes in, the next step."""
        if kind in NO_INPUT_KINDS and self.no_input and self.ep_t is not None and self.ep_replug:
            return "next-off" if self.ep_5v else "next-5v"
        return kind

    def take_events(self):
        """Early-sign and heat lines seen since the last call, as event dicts for events.jsonl."""
        out, self._events = self._events, []
        return out

    def _note_events(self, s):
        t = s["t"]
        for line in s.get("heat") or []:
            self.heat_t = t
            self._events.append({"t": t, "event": "heat-line", "line": line})
        for line in s.get("early") or []:
            self.early.append((t, line))
            self._events.append({"t": t, "event": "early-sign", "line": line})

    def time_left(self, s):
        """'About N minutes to empty at this rate.', or '' when it cannot be told."""
        if (s.get("fg_cur") or 0) > 0.05 or (s.get("bat_cur") or 0) > 0.05:     # the two do not agree it is draining
            return ""
        return time_left_text(minutes_to_empty(s.get("charge_mah"), self.load, s.get("bat_avg")))

    def notes(self, kind, s=None):
        """Written notes (never spoken) for a severe warning: what else to try when no power comes in, that the
        battery is hot too, and the early signs. First the time left, where it can be told."""
        out = []
        left = self.time_left(s) if s and kind in SEVERE and kind != "hot" else ""
        if left:
            out.append(left)
        if kind in NO_INPUT_KINDS and self.no_input:
            said = self.say(kind)
            out.append(LADDER if said == kind else NEXT_NOTE.format(what=TITLES[kind]))
        if kind in SEVERE and kind != "hot" and self.heat:
            out.append(HOT_NOTE.format(temp=f" ({self.temp})" if self.temp else ""))
        if kind == "hot":
            out.append(HOT_DETAIL)
        if kind in ("stuck", "no-input") and self.early:
            t0 = self.early[0][0]
            seen = "; ".join(dict.fromkeys(l for _, l in self.early[:3]))
            out.append(f"Early sign at {time.strftime('%H:%M:%S', time.localtime(t0))}, before charging stopped: "
                       f"the charge daemon logged \"{seen}\": the charger's input collapsing, as in SteamOS #2879.")
        return out

    def _held(self, name, cond, t, hold):
        if not cond:
            self.since.pop(name, None)
            return False
        self.since.setdefault(name, t)
        return t - self.since[name] >= hold

    def step(self, s):
        self._note_events(s)
        cur = battery_current(s)
        if cur is not None:
            self.load = [x for x in self.load if x[0] >= s["t"] - self.o["load_window"]] + [(s["t"], cur)]
        p = plugged(s)
        if p is None:           # a partial block says nothing about the charger: keep the state as it is
            return self.active
        t, soc = s["t"], s.get("soc")
        if self.unplug_t is not None and t - self.unplug_t > self.o["replug"]:
            self._reset()       # unplugged longer than a replug: restart everything
        self.no_input = False
        if not p:
            # The port sees a charger on the CC line but VBUS never came: unplugged to every other reading.
            w = self.port.waiting(t)
            if w is not None and w >= self.o["hold"] and (soc is None or soc < self.o["full"]):
                self.active, self.no_input = ["no-power"], True
                self._episode(s, True)
                return self.active
            # A short drop (a reseat, a charger swap, the ~30 s USB blackout after a QPH2 dropout) keeps the timers:
            # a replug into another charger that does not charge either should not wait its whole hold again
            # (one boot in a #2879 log: three replugs in 90 s, never 60 s in one piece).
            if self.unplug_t is None:
                self.unplug_t = t
            self._episode(s, w is not None)
            self.active, self.chg_t = ["sourcing"] if self._sourcing(s) else [], None
            return self.active
        self.unplug_t = None
        if soc is not None:
            self.hist.append((t, soc))
        self.hist = [h for h in self.hist if h[0] >= t - self.o["window"]]
        # No temperature guard: a hot battery used to silence every warning, so a real input failure on a warm
        # headset (four boots in one #2879 log ran at 41-53 °C) went unsaid. Heat is now a cause of its own ('hot').
        guard = soc is None or soc < self.o["full"]
        temp = battery_temp(s)
        # The daemon's heat line counts only where no temperature is read: the beta that logs it logs the readings
        # too, and it says it at every daemon start, at 34-42 °C in one #2879 log.
        heat = (temp is not None and temp >= self.o["hot"]) or bool(s.get("chg_hot")) or \
            (temp is None and self.heat_t is not None and t - self.heat_t <= self.o["heat_window"])
        self.heat, self.temp = heat, temp_text(s)
        detail, usb_cur, active = s.get("detail") or {}, s.get("usb_cur"), []
        low_in_ok = topping_off(detail)     # low input current is expected then; the gauge rules below still count
        in_qph2_at_0 = not low_in_ok and s.get("qph") == 2 and usb_cur is not None and usb_cur < 0.10
        if in_qph2_at_0:
            self.qph2_dropped = True
        elif usb_cur is not None and usb_cur >= 0.10:
            self.qph2_dropped = False
        # After the drop the daemon leaves QPH2 again ('QPH2 Timeout, Exiting') but its AICL reruns never finish and
        # no input comes back (GallsVital's 100 W bank, #2879): still the QPH2 failure, so it stays 'stuck'.
        after_drop = self.qph2_dropped and not low_in_ok and (detail.get("Input OK") == 0 or
                                                               (usb_cur is not None and usb_cur < 0.05))
        stuck = qph2_stuck(detail) or in_qph2_at_0 or after_drop
        if self._held("stuck", guard and stuck, t, self.o["hold"]):
            active.append("stuck")
        noin = not stuck and (detail.get("Input OK") == 0 or
                              (not low_in_ok and (aicl_floor(s) or usb_cur is not None and usb_cur < 0.05)))
        self.no_input = guard and (stuck or noin)
        self._episode(s, True)
        if self._held("no-input", guard and noin, t, self.o["hold"]):
            active.append("no-input")
        # Heat: the charger chip has paused charging (it does not say Charging, and no current goes into the battery)
        # while power still comes in. A hot battery with the input at 0 A is the input failing, not heat: in
        # one #2879 log the input fell to 0 A at about 37 °C and the heat came after.
        cur = battery_current(s)
        losing = cur <= -0.10 if cur is not None else s.get("bat_status") == "Discharging"
        # A battery going down is not a pause either: a paused charger still runs the headset from the input.
        paused = not charging_now(s) and not losing and \
            (s.get("chg_stat") or s.get("bat_status")) not in ("Charging", "Full")
        if self._held("hot", guard and heat and paused and not stuck and not noin and not low_in_ok, t, self.o["hold"]):
            active.append("hot")
        # Real current comes in and the battery still goes down: the charger is too weak, and there is no mode switch to
        # wait out, so say it at the second reading in a row (the daemon logs one every 20 s; 19 allows for jitter).
        # With little or no input the longer hold stays, so 'stuck' and 'no-input' speak first.
        weak = losing and not stuck and not noin and usb_cur is not None and usb_cur >= 0.30
        if self._held("weak", guard and weak, t, self.o["weak_hold"]) and not active:
            active.append("cant-keep-up")
        if self._held("losing", guard and losing, t, self.o["drain_hold"]) and not active:
            active.append("cant-keep-up" if usb_cur is not None and usb_cur >= 0.30 else "discharge")
        dropped = bool(self.hist) and soc is not None and max(h[1] for h in self.hist) - soc >= self.o["drop"]
        # Once the battery charges (a better charger, a game closed) what it lost before is history: only a drop since
        # then counts, for a gauge that says charging while the % falls. One such reading does not end a warning.
        if not charging_now(s):
            self.chg_t = None
        elif self.chg_t is None:
            self.chg_t = t
        since = [h[1] for h in self.hist if self.chg_t is not None and h[0] >= self.chg_t]
        over = dropped and bool(since) and max(since) - soc < self.o["drop"]
        if over and "draining" in self.active and t - self.chg_t < self.o["weak_hold"]:
            over = False
        if self._held("draining", guard and dropped, t, self.o["drain_hold"]) and not over and not active:
            active.append("draining")
        v = s.get("usb_neg_v")
        if self._held("slow", guard and v is not None and v <= 5.5, t, self.o["slow_hold"]):
            active.append("slow")
        self.active = active
        return active


class Announcer:
    """Turns active warnings into alerts: severe ones repeat every `repeat` s, `slow` is said once per plug-in,
    and 'Charging again' is said only when a severe warning clears AND the battery is actually charging."""

    def __init__(self, repeat=DEFAULTS["repeat"], repeat_low=DEFAULTS["repeat_low"], low=DEFAULTS["low"]):
        self.repeat, self.repeat_low, self.low = repeat, repeat_low, low
        self.last, self.said_slow, self.severe_on, self.said_src = {}, False, False, None

    def step(self, t, active, plugged_now, charging=False, soc=None, attach=None):
        """attach: when the headset began powering what is plugged in (Rules.src_t): 'sourcing' is said once for each."""
        out = []
        if "sourcing" in active and self.said_src != attach:
            out.append("sourcing"); self.said_src = attach
        if plugged_now is False and "no-power" not in active:
            self.said_slow, self.severe_on = False, False
            return out
        severe = [a for a in SEVERE if a in active]
        every = self.repeat_low if soc is not None and soc <= self.low else self.repeat
        for a in severe[:1]:  # one message at a time, the most specific
            if t - self.last.get(a, -1e18) >= every:
                out.append(a); self.last[a] = t
        if "slow" in active and not severe and not self.said_slow:
            out.append("slow"); self.said_slow = True
        if self.severe_on and not severe:
            if charging:
                out.append("ok")
            self.last.clear()
        self.severe_on = bool(severe)
        return out


class ShutdownGuard:
    """Off unless `at` is set. When the battery is at or below `at` % and not charging (plugged in or not) for
    `hold` s, step() returns 'shutdown-warn'; `countdown` s later 'poweroff', unless charging lasts `ok_hold` s
    or the battery climbs above `at` first ('shutdown-cancel').

    Startup grace: nothing is armed before `booted_at + grace` (booted_at defaults to the first sample's `now`; the
    service passes 0, CLOCK_MONOTONIC's origin, so the grace counts awake seconds since boot). hold_off() is the
    person's cancel: it stops a countdown or a hold under way ('shutdown-held') and keeps the guard quiet until
    charging lasts `ok_hold` s, the battery climbs above `at`, or a gap (sleep) starts it all over.

    Every time here is `now`, the moment a sample is *processed* (time.monotonic() when live), never the sample's
    own timestamp: journal replays, sleep and clock steps must not shorten the hold or the countdown. A gap of more
    than `gap` s between samples (the headset slept, or the daemon went quiet) starts it all over."""

    def __init__(self, at=None, hold=DEFAULTS["shutdown_hold"], countdown=DEFAULTS["countdown"], ok_hold=30, gap=90,
                 grace=0, booted_at=None):
        self.at, self.hold, self.countdown, self.ok_hold, self.gap = at, hold, countdown, ok_hold, gap
        self.grace, self.booted_at = grace or 0, booted_at
        self.since = self.deadline = self.ok_since = self.last = None
        self.done = self.held = False

    def in_grace(self, now):
        return self.booted_at is not None and now < self.booted_at + self.grace

    def hold_off(self, now=None):
        """The person said cancel. Returns ['shutdown-held'] if a hold or countdown was under way, else []."""
        if not self.at or self.done or (self.since is None and self.deadline is None):
            return []
        self.since = self.deadline = None
        self.held = True
        return ["shutdown-held"]

    def _reset(self):
        out = ["shutdown-cancel"] if self.deadline is not None else []
        self.since = self.deadline = self.ok_since = None
        return out

    def step(self, s, now=None):
        if not self.at or self.done:
            return []
        now = s["t"] if now is None else now
        soc = s.get("soc")
        if soc is None:          # a partial block says nothing about the battery
            return []
        if self.booted_at is None:
            self.booted_at = now
        if self.last is not None and now - self.last > self.gap:
            self.since = self.deadline = self.ok_since = None     # stale: start over, silently
            self.held = False                                     # a cancel lasts until the headset sleeps
        self.last = now
        if soc > self.at:
            self.held = False
            return self._reset()
        if not_charging_for_sure(s):
            self.ok_since = None
        else:                    # any sign of charging: wait until it has lasted ok_hold s before standing down
            if self.ok_since is None:
                self.ok_since = now
            if now - self.ok_since >= self.ok_hold:
                self.held = False
                return self._reset()
            return []
        if self.held or self.in_grace(now):
            return []
        if self.deadline is not None:
            if now >= self.deadline:
                self.done = True
                return ["poweroff"]
            return []
        if self.since is None:
            self.since = now
        if now - self.since >= self.hold:
            self.deadline = now + self.countdown
            return ["shutdown-warn"]
        return []

    def failed(self, now):
        """The power-off did not happen: warn again and retry after another countdown."""
        self.done, self.deadline = False, now + self.countdown


class PushGate:
    """Phone pushes are rarer than sounds: an urgent kind is pushed when it starts and then at most every
    `every` s while it lasts; everything else (slow, ok, shutdown-cancel) once each time it is said."""

    def __init__(self, every=DEFAULTS["push_repeat"]):
        self.every, self.last = every, {}

    def allow(self, t, kind, said=None):
        """said: the message it comes with (Rules.say); a new next step is news, whichever warning carries it."""
        if kind in SEVERE:
            key = said or kind
            if t - self.last.get(key, -1e18) < self.every:
                return False
            self.last[key] = t
        elif kind == "ok":
            self.last.clear()
        return True


# ---------- alerts ----------

def chime_wav(path, kind="warn", beeps=3, rate=22050):
    """Written with the stdlib. 'warn': a loud high-low alarm, `beeps` times over; 'ok': a short rising chime."""
    if kind == "ok":
        notes, amp = [(660, 0.15, 0), (880, 0.22, 0)], 0.5
    else:
        notes, amp = [(1046, 0.16, 0.04), (784, 0.16, 0.04), (1046, 0.16, 0.04), (784, 0.30, 0.35)] * max(1, beeps), 0.9
    frames = bytearray()
    for f, d, gap in notes:
        n = int(rate * d)
        for i in range(n):
            env = min(1.0, i / (0.005 * rate), (n - i) / (0.02 * rate))
            frames += struct.pack("<h", int(amp * 32767 * env * math.sin(2 * math.pi * f * i / rate)))
        frames += b"\0\0" * int(rate * gap)
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(frames))


SINK = "@DEFAULT_AUDIO_SINK@"


def sink_volume():
    """(volume, muted) of the default output from `wpctl get-volume`, or None."""
    if not shutil.which("wpctl"):
        return None
    try:
        out = subprocess.run(["wpctl", "get-volume", SINK], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Volume:\s*([\d.]+)", out)
    return (float(m.group(1)), "MUTED" in out) if m else None


class Loud:
    """For the length of an alarm: unmute and raise the default output to at least `floor` (0..1), then put
    the volume and mute back as they were. floor 0 = leave the volume alone."""

    def __init__(self, floor):
        self.floor, self.prev = floor or 0, None

    def __enter__(self):
        self.prev = sink_volume() if self.floor > 0 else None
        if self.prev:
            vol, muted = self.prev
            if muted:
                _run_quiet(["wpctl", "set-mute", SINK, "0"], 5)
            if vol < self.floor:
                _run_quiet(["wpctl", "set-volume", SINK, f"{self.floor:.2f}"], 5)
        return self

    def __exit__(self, *exc):
        if self.prev:
            vol, muted = self.prev
            if vol < self.floor:
                _run_quiet(["wpctl", "set-volume", SINK, f"{vol:.2f}"], 5)
            if muted:
                _run_quiet(["wpctl", "set-mute", SINK, "1"], 5)
        return False


def find_player():
    for p in ("pw-play", "paplay", "aplay"):
        if shutil.which(p):
            return p
    return None


# ---------- speech ----------
# Spoken lines, one per alert kind. The bundled clips in voice/ are these lines, made by tools/make-voice.py with
# Kokoro-82M on a PC (synthetic speech, no recording of anyone). Drop your own <kind>.wav in
# ~/.config/charge-watch/voice/ to replace any of them, your own voice for example.
SPOKEN = {
    "stuck": MESSAGES["stuck"], "no-input": MESSAGES["no-input"], "cant-keep-up": MESSAGES["cant-keep-up"],
    "discharge": MESSAGES["discharge"], "draining": MESSAGES["draining"], "slow": MESSAGES["slow"], "ok": MESSAGES["ok"],
    "hot": MESSAGES["hot"],
    "shutdown-warn": "Battery low and not charging. Shutting down soon. "
                     "Plug into a charger that works to cancel.",
    "shutdown-cancel": MESSAGES["shutdown-cancel"], "poweroff": MESSAGES["poweroff"],
    "poweroff-failed": MESSAGES["poweroff-failed"], "test": "This is a charge-watch test.",
}
# Lines with no bundled clip yet (no Kokoro run since they were added): the chime, the notification and, where one
# works, a text-to-speech engine carry them. 'shutdown-held' answers a cancel the person just gave, so they are there.
# The next-step lines have none either, and no clip stands in for them: every charger clip says "reseat the cable".
UNVOICED = ("shutdown-held", "no-power", "next-5v", "next-off", "sourcing")
CLIP_FOR = {"no-power": "no-input"}    # said with the clip of a line that is true of it too
VOICE_MODES = ("auto", "tts", "off")


def voice_dirs():
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return [os.path.join(cfg, "charge-watch", "voice"),            # your own recordings win
            os.path.join(data, "charge-watch", "voice"),           # what install.sh copied
            os.path.join(os.path.dirname(os.path.realpath(__file__)), "voice")]   # running from the checkout


def clip_for(kind):
    for d in voice_dirs():
        p = os.path.join(d, kind + ".wav")
        if os.path.isfile(p):
            return p
    return None


_TTS = {}


def working_tts():
    """A text-to-speech engine that really speaks, or None. Being installed is not enough: SteamOS on the Frame
    ships spd-say, but its only working module is 'dummy', which plays a recording saying speech isn't set up
    (issue #1). So espeak-ng counts only if it writes real audio, and spd-say only with a module besides dummy.
    Returns ("file", exe) to synthesize a WAV and play it ourselves, or ("spd-say",)."""
    if "v" in _TTS:
        return _TTS["v"]
    v = None
    for exe in ("espeak-ng", "espeak"):
        if shutil.which(exe):
            try:
                r = subprocess.run([exe, "--stdout", "test"], capture_output=True, timeout=10)
                if r.returncode == 0 and r.stdout[:4] == b"RIFF" and len(r.stdout) > 2000:
                    v = ("file", exe); break
            except (OSError, subprocess.SubprocessError):
                pass
    if v is None and shutil.which("spd-say"):
        try:
            out = subprocess.run(["spd-say", "-O"], capture_output=True, text=True, timeout=10).stdout
            mods = [l.strip() for l in out.splitlines() if l.strip() and l.strip() != "OUTPUT MODULES"]
            if any(m != "dummy" for m in mods):
                v = ("spd-say",)
        except (OSError, subprocess.SubprocessError):
            pass
    _TTS["v"] = v
    return v


def speech_path(voice="auto", say_cmd=None):
    """What `speak` would use, for status: 'your --say-cmd', 'bundled clips', 'espeak-ng', 'spd-say' or 'none'."""
    if voice == "off":
        return "off"
    if say_cmd:
        return "your say_cmd"
    if voice == "auto" and clip_for("stuck") and find_player():
        return "voice clips (" + os.path.dirname(clip_for("stuck")) + ")"
    t = working_tts()
    return (t[1] if t[0] == "file" else "spd-say") if t else "none (no clips found, no working text-to-speech)"


def speak(kinds, text, say_cmd=None, voice="auto"):
    """Say it: your say_cmd, else the clips for `kinds` (voice auto), else a text-to-speech engine that works.
    Returns what it used, or None."""
    if voice == "off":
        return None
    if say_cmd:
        _run_quiet(say_cmd + [text], 30)
        return "say_cmd"
    player = find_player()
    clips = [clip_for(k) for k in kinds]
    if voice == "auto" and player and clips and all(clips):
        for c in clips:
            _run_quiet([player, c], 30)
        return "clips"
    t = working_tts()
    if t and t[0] == "file" and player:
        fd, wav = tempfile.mkstemp(suffix=".wav"); os.close(fd)
        try:
            _run_quiet([t[1], "-w", wav, text], 30)
            _run_quiet([player, wav], 30)
        finally:
            os.unlink(wav)
        return t[1]
    if t and t[0] == "spd-say":
        _run_quiet(["spd-say", "-w", text], 30)
        return "spd-say"
    return None


def _run_quiet(cmd, timeout):
    try:
        subprocess.run(cmd, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def message(kind, opts=None):
    return MESSAGES[kind].format(countdown=(opts or {}).get("countdown", DEFAULTS["countdown"]))


def alert(kind, mode="auto", say_cmd=None, volume_floor=DEFAULTS["volume_floor"], beeps=DEFAULTS["beeps"], text=None,
          voice="auto", spoken=None, note=None, notify=True):
    """The alarm (loud: see Loud), a desktop notification where one is shown, and speech if a speech command
    exists. mode: auto | chime | speech | print. `note` is written (printed, in the notification), never spoken.
    Never raises."""
    msg = text or message(kind)
    print(f"{time.strftime('%H:%M:%S')} {kind}: {msg}" + (f"\n  {note}" if note else ""), flush=True)
    if mode == "print":
        return
    calm = kind in ("ok", "slow", "sourcing", "shutdown-cancel", "shutdown-held")
    try:
        with Loud(0 if calm else volume_floor):
            if mode in ("auto", "chime"):
                player = find_player()
                if player:
                    fd, wav = tempfile.mkstemp(suffix=".wav"); os.close(fd)
                    try:
                        chime_wav(wav, "ok" if kind in ("ok", "sourcing", "shutdown-cancel", "shutdown-held") else "warn", beeps=1 if calm else beeps)
                        _run_quiet([player, wav], 20)
                    finally:
                        os.unlink(wav)
                if notify and shutil.which("notify-send"):
                    _run_quiet(["notify-send", "-a", "charge-watch", "-u", "normal" if calm else "critical",
                                "Steam Frame: " + TITLES.get(kind, kind), msg + (f"\n{note}" if note else "")], 10)
            if mode in ("auto", "speech"):
                speak(spoken or [CLIP_FOR.get(kind, kind)], msg, say_cmd, voice)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"charge-watch: alert failed: {e}", file=sys.stderr)


# ---------- push to a phone (opt-in: nothing is sent unless config.json names a service) ----------

def _post(url, data, headers, timeout=10):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "charge-watch", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def push(kind, text, cfg, soc=None):
    """Send one push to every service configured in cfg['push']. Returns {service: 'ok' | error}. Never raises.
      "ntfy": "https://ntfy.sh/<your-topic>"         (free, no account; pick a long random topic)
      "pushover_user": "...", "pushover_token": "..."
      "discord": "<webhook url>"
      "webhook": "<url>"                             (JSON POST: title, message, kind, soc, t)"""
    p, res = (cfg or {}).get("push") or {}, {}
    urgent = kind in URGENT
    title = "Steam Frame: " + TITLES.get(kind, kind)
    body = text + (f" (battery {soc} %)" if soc is not None else "")
    jobs = []
    if p.get("ntfy"):
        jobs.append(("ntfy", lambda: _post(p["ntfy"], body.encode(), {
            "Title": title, "Priority": "urgent" if urgent else "default",
            "Tags": "rotating_light,battery" if urgent else "battery"})))
    if p.get("pushover_user") and p.get("pushover_token"):
        jobs.append(("pushover", lambda: _post("https://api.pushover.net/1/messages.json", urllib.parse.urlencode({
            "token": p["pushover_token"], "user": p["pushover_user"], "title": title, "message": body,
            "priority": 1 if urgent else 0}).encode(), {"Content-Type": "application/x-www-form-urlencoded"})))
    if p.get("discord"):
        jobs.append(("discord", lambda: _post(p["discord"], json.dumps({"content": f"**{title}**\n{body}"}).encode(),
                                              {"Content-Type": "application/json"})))
    if p.get("webhook"):
        jobs.append(("webhook", lambda: _post(p["webhook"], json.dumps({
            "title": title, "message": body, "kind": kind, "soc": soc, "t": time.time()}).encode(),
            {"Content-Type": "application/json"})))
    for name, job in jobs:
        try:
            st = job()
            res[name] = "ok" if 200 <= st < 300 else f"HTTP {st}"
        except Exception as e:  # noqa: BLE001 -- a push must never stop the watcher
            res[name] = f"{type(e).__name__}: {e}"
        if res[name] != "ok":
            print(f"charge-watch: push to {name} failed: {res[name]}", file=sys.stderr, flush=True)
    return res


def push_services(cfg):
    p = (cfg or {}).get("push") or {}
    return [n for n, ok in (("ntfy", p.get("ntfy")), ("pushover", p.get("pushover_user") and p.get("pushover_token")),
                            ("discord", p.get("discord")), ("webhook", p.get("webhook"))) if ok]


# ---------- powering off ----------

POWEROFF = (["pkexec", "/usr/bin/steamos-polkit-helpers/steamos-poweroff-now"],  # SteamOS: allowed for the user
            ["systemctl", "poweroff"])                                            # elsewhere: the active session


def _poweroff_candidates():
    own = os.environ.get("CHARGE_WATCH_POWEROFF")          # your own command, e.g. for a non-SteamOS device
    if own:
        return [shlex.split(own)]
    return [c for c in POWEROFF if shutil.which(c[0]) and (c[0] != "pkexec" or os.path.exists(c[1]))]


def poweroff_command():
    c = _poweroff_candidates()
    return c[0] if c else None


def power_off():
    """Try each power-off command; returns the one that worked, or None."""
    for c in _poweroff_candidates():
        try:
            if subprocess.run(c, timeout=60, capture_output=True).returncode == 0:
                return c
        except (OSError, subprocess.SubprocessError):
            pass
    return None


# ---------- cancelling a shutdown ----------
# `charge-watch cancel` and the notification's Cancel button both leave this file; the service takes it within a few
# seconds. A request older than CANCEL_FRESH s is dropped, so a stale one can never hold off a later shutdown.

CANCEL_FRESH = 120


def cancel_path(state_dir=None):
    return os.path.join(state_dir or STATE_DIR, "cancel-request")


def request_cancel(state_dir=None):
    os.makedirs(state_dir or STATE_DIR, exist_ok=True)
    with open(cancel_path(state_dir), "w") as f:
        f.write(f"{time.time()}\n")


def take_cancel(state_dir=None, now=None):
    """True if a fresh cancel request was waiting; the request is used up either way."""
    p = cancel_path(state_dir)
    try:
        age = (time.time() if now is None else now) - os.path.getmtime(p)
        os.unlink(p)
    except OSError:
        return False
    return age <= CANCEL_FRESH


_ACTIONS = {}


def notify_has_actions():
    """notify-send of libnotify 0.7.10 or later takes --action and --wait (it prints the key of the button pressed)."""
    if "v" not in _ACTIONS:
        ok = False
        if shutil.which("notify-send"):
            try:
                r = subprocess.run(["notify-send", "--help"], capture_output=True, text=True, timeout=5)
                ok = "--action" in r.stdout and "--wait" in r.stdout
            except (OSError, subprocess.SubprocessError):
                pass
        _ACTIONS["v"] = ok
    return _ACTIONS["v"]


def offer_cancel(text, seconds, state_dir=None):
    """The shutdown warning as a notification with a Cancel button, in a thread; a press leaves a cancel request.
    Returns the thread, or None where notify-send has no buttons (the plain notification is then sent as before).
    Whether a notification shows inside VR at all is untested."""
    if not notify_has_actions():
        return None

    def go():
        try:
            r = subprocess.run(["notify-send", "-a", "charge-watch", "-u", "critical", "-t", str(int(seconds * 1000)),
                                "--wait", "--action=cancel=Cancel shutdown",
                                "Steam Frame: " + TITLES["shutdown-warn"], text],
                               capture_output=True, text=True, timeout=seconds + 30)
            if r.stdout.strip().splitlines()[-1:] == ["cancel"]:
                request_cancel(state_dir)
        except (OSError, subprocess.SubprocessError):
            pass
    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def load_config(path=None):
    path = path or CONFIG
    try:
        with open(path) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"charge-watch: ignoring {path}: {e}", file=sys.stderr)
        return {}


def log_event(ev):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "events.jsonl"), "a") as f:
            f.write(json.dumps(ev) + "\n")
    except OSError:
        pass


# ---------- journal ----------

def _journal_entry(raw):
    try:
        e = json.loads(raw)
    except ValueError:
        return None
    return int(e.get("__REALTIME_TIMESTAMP", "0")) / 1e6, message_text(e.get("MESSAGE"))


def journal_readable():
    try:
        r = subprocess.run(["journalctl", "-t", DAEMON, "-n", "20", "--no-pager", "-q"],
                           capture_output=True, text=True, timeout=10)
        return any(k in r.stdout for k in ("Current State", "QPH(", "USB(", "FG INT"))
    except (OSError, subprocess.SubprocessError):
        return False


def load_saved(path):
    """(t, line) pairs from a saved journal: `journalctl -o json` lines, {"t":…,"line":…} lines, or plain text."""
    out = []
    with open(path, errors="replace") as f:
        for i, raw in enumerate(f):
            raw = raw.rstrip("\n")
            try:
                e = json.loads(raw)
            except ValueError:
                out.append((i * 0.1, raw)); continue   # plain text: no times, so no gap splitting
            if "MESSAGE" in e:
                out.append((int(e.get("__REALTIME_TIMESTAMP", "0")) / 1e6, message_text(e["MESSAGE"])))
            elif "line" in e:
                out.append((float(e.get("t", i)), e["line"]))
    keys = (HEADER, "QPH", "USB(", "FG INT", "CHG(", "TEMP")   # "QPH" keeps the QPH2 entry and exit lines too
    return [x for x in out if any(k in x[1] for k in keys) or any(p.search(x[1]) for p in EVENTS.values())
            or TCPM_LINE.search(x[1])]


class JournalFollower:
    """`journalctl -f` for the daemon and the USB-C port's logger, this boot only (a line left from an earlier boot
    must not count), read without blocking: lines() returns what arrived within `timeout` s."""

    def __init__(self):
        self.p = subprocess.Popen(["journalctl", "-o", "json", "-b", "-t", DAEMON, "-t", TYPEC_LOGGER, "--no-pager",
                                   "-f", "-n", "40"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.buf = b""

    def lines(self, timeout):
        out = []
        r, _, _ = select.select([self.p.stdout], [], [], timeout)
        if r:
            chunk = os.read(self.p.stdout.fileno(), 65536)
            if not chunk:
                raise EOFError("journalctl ended")
            self.buf += chunk
            *done, self.buf = self.buf.split(b"\n")
            for raw in done:
                e = _journal_entry(raw.decode(errors="replace"))
                if e:
                    out.append(e)
        return out

    def close(self):
        try:
            self.p.kill()
        except OSError:
            pass


# ---------- report: a file to read, then hand to a helper or to Valve support (charge-watch report) ----------
# Deterministic: no network, no model. It reads charging-related files and log lines, scrubs anything that
# could identify the person or their network, asks a few questions, and writes one plain-text file.

REPORT_CLASSES = ("sys/class/power_supply", "sys/class/typec", "sys/class/usb_power_delivery")
REPORT_RUN = "run/deckardcharger"
REPORT_IIO = "sys/bus/iio/devices"
IIO_NAMES = re.compile(r"pm8550|charg|smb|usb|vbus|adc|bat|fg|max1720", re.I)
SKIP_NAME = re.compile(r"uevent|^modalias$|^(power|subsystem|device|driver|of_node|firmware_node|hwmon\d*|wakeup\d+)$", re.I)
# A file whose name says it holds an identifier is never read: the report shows the name with REMOVED as its value.
ID_NAME = re.compile(r"serial|uuid|guid|unique|barcode|imei|(?:^|[_-])(?:sn|uid|mac|addr|address|bd_?addr)(?:$|[_-])", re.I)
REMOVED = "<removed: an identifier, not read>"
KERNEL_LINES = re.compile(r"tcpm|typec|ucsi|pdphy|usb.?pd|\bpd\b|vbus|charger|pm8550|pmic|battery|power.?supply|qph", re.I)
# Not the headset's charging: another device (a controller, keyboard, mouse) or a radio. Such a device's battery is
# named after its serial number or Bluetooth address, and its kernel lines can carry its name or a network's.
# A kernel line or a power supply that matches is left out, and the report says how many were.
OTHER_DEVICE = re.compile(r"\bhid\b|\bhid[-_]|hidpp|hidraw|\binput:|bluetooth|\bhci\d|wlan|wi-?fi|ssid|80211|"
                          r"steam-controller|controller\S*batt|batt\S*controller|dualsense|dualshock|joycon|wiimote|"
                          r"wacom|xpad|keyboard|mouse|gamepad", re.I)
OTHERS_KEY = "sys/class/power_supply/(other devices)"
MARKERS = "<mac> <ip> <serial> <host> <user> <name> <uuid> <id> <email> <ssid> <volume>"


def _read_capped(path, cap=4096):
    try:
        with open(path, errors="replace") as f:
            return f.read(cap).strip()
    except OSError:
        return None


_HEX = r"[0-9a-f]"
_SCRUB = [
    # (pattern, replacement), in this order. Each leaves a marker, so a reader sees that something was there.
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}(?![\w-])"), "<email>"),
    (re.compile(r"\b(b?ssid\s*[:=]?\s*)(\"[^\"]*\"|'[^']*'|\S+)", re.I), r"\1<ssid>"),
    (re.compile(r"/run/media/[^/\s]+(?:/[^/\s]+)?"), "/run/media/<user>/<volume>"),
    (re.compile(r"/((?:var/)?home|Users)/[^/\s\"']+"), r"/\1/<user>"),
    (re.compile(rf"(?<!{_HEX}){_HEX}{{8}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{12}}(?!{_HEX})", re.I), "<uuid>"),
    (re.compile(rf"(?<![0-9a-f:]){_HEX}{{2}}([:_-])(?:{_HEX}{{2}}\1){{4}}{_HEX}{{2}}(?![0-9a-f:])", re.I), "<mac>"),
    (re.compile(rf"(?<![0-9a-z.]){_HEX}{{4}}\.{_HEX}{{4}}\.{_HEX}{{4}}(?![0-9a-z.])", re.I), "<mac>"),
    (re.compile(rf"(?<![\w:])(?:{_HEX}{{1,4}}:){{7}}{_HEX}{{1,4}}(?![\w:])", re.I), "<ip>"),            # IPv6, whole
    (re.compile(rf"(?<![\w:])(?:{_HEX}{{1,4}}:){{1,7}}(?::{_HEX}{{1,4}}){{1,7}}(?![\w:])", re.I), "<ip>"),  # a::b
    (re.compile(rf"(?<![\w:])(?:{_HEX}{{1,4}}:){{1,7}}:(?![\w:])|(?<![\w:])::(?:{_HEX}{{1,4}}:){{0,6}}{_HEX}{{1,4}}(?![\w:])",
                re.I), "<ip>"),                                                                            # a:: and ::b
    (re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), "<ip>"),
    # "serial: X", "SerialNumber=X", "serial no X", "S/N: X", "sn=X"; and "serial X" when X has a digit in it
    (re.compile(r"((?:\bs/?n|serial(?:[ _-]?(?:number|num|no\.?|#))?)[\"']?\s*[:=#]\s*[\"']?)[^\s,;\"']+", re.I),
     r"\1<serial>"),
    (re.compile(r"(serial[ _-]?(?:number|num|no\.?|#)\s+)(?=\S*\d)[^\s,;\"']{4,}", re.I), r"\1<serial>"),
    (re.compile(r"(\bserial\s+)(?=\S*\d)(?=\S*[A-Za-z])[^\s,;\"']{6,}", re.I), r"\1<serial>"),
    # 12 or more hex digits with a letter among them: a machine id, an address written without colons, a key
    (re.compile(rf"(?<![0-9a-z])(?=\d*[a-f]){_HEX}{{12,}}(?![0-9a-z])", re.I), "<id>"),
]


def _local_names(root="/"):
    """[(text, marker)] for what names this headset and its user: the hostname in each form the system keeps it
    (kernel, /etc/hostname, the "pretty" name), the user name, and the user's full name."""
    host, user, full = set(), "", ""
    try:
        host.add(socket.gethostname())
    except OSError:
        pass
    host.add(_read_capped(os.path.join(root, "etc/hostname")) or "")
    for line in (_read_capped(os.path.join(root, "etc/machine-info")) or "").splitlines():
        if line.startswith("PRETTY_HOSTNAME="):
            host.add(line.split("=", 1)[1].strip().strip("\"'"))
    host |= {h.split(".")[0] for h in host}
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        pass
    try:
        import pwd
        full = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].strip()
    except Exception:  # noqa: BLE001 - no pwd module, or no entry
        pass
    out = [(h, "<host>") for h in host] + [(full, "<name>"), (user, "<user>")]
    return sorted(((w, tag) for w, tag in out if w and len(w) > 2), key=lambda x: -len(x[0]))


def scrubber(root="/"):
    """A function that removes what could identify the person, the headset or their network from a line of text,
    leaving a marker (MARKERS) where each thing was. docs/report-privacy.md lists every rule."""
    home = os.path.expanduser("~")
    names = [(re.compile(r"(?<!\w)%s(?!\w)" % re.escape(w), re.I if tag == "<host>" else 0), tag)
             for w, tag in _local_names(root)]
    rules = _SCRUB[:1] + names + _SCRUB[1:]      # e-mail first: an address can hold the user's name

    def scrub(s):
        s = s or ""
        if home and home != "/":
            s = s.replace(home, "~")
        for p, r in rules:
            s = p.sub(r, s)
        return s
    return scrub


def collect(root="/", scrub=None):
    """Every readable charging-related value: {relative path: text}. Files named as identifiers (serial numbers
    and the like) are not read and show as REMOVED; uevent files and the usual sysfs back-links are skipped; other
    devices' batteries are left out and counted; values go through `scrub`."""
    scrub = scrub or scrubber(root)
    out = {}
    others = 0

    def walk(top, label, depth):
        nonlocal others
        try:
            names = sorted(os.listdir(top))
        except OSError:
            return
        for n in names:
            if SKIP_NAME.search(n):
                continue
            p = os.path.join(top, n)
            if os.path.islink(p) and depth > 0:
                continue                      # sysfs back-links (device, subsystem …) loop
            if os.path.isdir(p):
                if depth == 0 and label.endswith("power_supply") and (OTHER_DEVICE.search(n) or
                        (_read_capped(os.path.join(p, "scope")) or "").lower() == "device"):
                    others += 1               # a controller's or a Bluetooth device's battery: not the headset's
                    continue
                if ID_NAME.search(n):
                    continue
                if depth < 3:
                    walk(os.path.realpath(p) if depth == 0 else p, f"{label}/{n}", depth + 1)
            elif ID_NAME.search(n):
                out[scrub(f"{label}/{n}")] = REMOVED
            elif os.path.isfile(p) and os.access(p, os.R_OK):
                v = _read_capped(p)
                if v is not None:
                    out[scrub(f"{label}/{n}")] = scrub(v)

    for c in REPORT_CLASSES:
        walk(os.path.join(root, c), c, 0)
    walk(os.path.join(root, REPORT_RUN), REPORT_RUN, 1)
    iio = os.path.join(root, REPORT_IIO)
    for dev in sorted(os.listdir(iio)) if os.path.isdir(iio) else []:
        d = os.path.join(iio, dev)
        name = _read_capped(os.path.join(d, "name")) or ""
        if not IIO_NAMES.search(name):
            continue
        for f in sorted(os.listdir(d)):
            if f.startswith("in_") and f.endswith(("_input", "_raw", "_scale")) or f == "name":
                v = _read_capped(os.path.join(d, f))
                if v is not None:
                    out[scrub(f"{REPORT_IIO}/{dev}/{f}")] = scrub(v)
    if others:
        out[OTHERS_KEY] = f"<{others} left out: another device's battery, not the headset's>"
    return out


def facts(snap):
    """What a snapshot says, in the few terms the diagnosis needs."""
    f = {"soc": None, "bat_status": None, "bat_cur": None, "charge_mah": None, "usb_online": False,
         "partner": False, "contract_v": None, "sourcing": False, "pdos": [], "detail": {}, "vbus_v": None,
         "aicl_state": None, "chg_online": None, "bat_temp": None}
    ch = f"sys/class/power_supply/{CHARGER}/"
    f["aicl_state"] = (lambda n: int(n) if n is not None else None)(_num(snap.get(ch + "aicl_state")))
    if f["aicl_state"] is not None:
        f["chg_online"] = (lambda n: int(n) if n is not None else None)(_num(snap.get(ch + "online")))
    gauges = sorted(k.rsplit("/", 1)[0] for k in snap if k.startswith("sys/class/power_supply/") and
                    k.endswith("/type") and snap[k] == "Battery" and "charger" not in k)
    gauges.sort(key=lambda g: ("max1720x" not in g, g))
    if gauges:
        g = gauges[0]
        f["soc"] = _num(snap.get(g + "/capacity"))
        f["soc"] = int(f["soc"]) if f["soc"] is not None else None
        f["bat_status"] = snap.get(g + "/status")
        f["bat_cur"] = _num(snap.get(g + "/current_now"), 1e6)
        f["charge_mah"] = _num(snap.get(g + "/charge_now"), 1e3)
        f["bat_temp"] = _num(snap.get(g + "/temp"), 10)
    for k, v in snap.items():
        if not k.startswith("sys/class/power_supply/"):
            continue
        sup = k.rsplit("/", 1)[0]
        typ = snap.get(sup + "/type")
        if k.endswith("/online") and v == "1" and (typ in ("USB", "USB_C", "USB_PD", "Mains") or "tcpm-source" in sup):
            f["usb_online"] = True
        if k.endswith("/status_detailed"):
            f["detail"] = parse_detail(v)
    f["partner"] = any(re.match(r"sys/class/typec/port\d+-partner/", k) for k in snap) or \
        any(re.match(r"sys/class/typec/port\d+/port\d+-partner/", k) for k in snap)
    f["sourcing"] = f["partner"] and any("[source]" in v for k, v in snap.items()
                                         if re.match(r"sys/class/typec/port\d+/power_role$", k))
    m = re.search(r"Voltage=(\d+)mV", snap.get(REPORT_RUN + "/typec_contract", ""))
    if m and not f["sourcing"]:
        f["contract_v"] = int(m.group(1)) / 1000
    if snap.get(REPORT_RUN + "/ac_status") == "Connected":
        f["usb_online"] = True
    caps = {}
    for k, v in snap.items():
        m = re.match(r"sys/class/usb_power_delivery/(pd\d+)/source-capabilities/([^/]+)/(voltage|maximum_voltage|"
                     r"maximum_current)$", k)
        if m:
            caps.setdefault((m.group(1), m.group(2)), {})[m.group(3)] = _num(re.sub(r"[^\d]", "", v))
    for (_, pdo), c in sorted(caps.items(), key=lambda x: x[0][1]):
        volt = c.get("voltage") or c.get("maximum_voltage")
        if volt:
            f["pdos"].append((round(volt / 1000, 1), round((c.get("maximum_current") or 0) / 1000, 2)))
    f["pdos"] = sorted(set(f["pdos"]))
    for k, v in snap.items():
        if k.startswith(REPORT_IIO) and re.search(r"(usb.?in|vbus).*(volt|_v)|in_voltage.*(usb|vbus)", k, re.I) \
                and k.endswith("_input"):
            n = _num(v)
            if n is not None:
                f["vbus_v"] = round(n / 1e6 if n > 1e5 else n / 1e3 if n > 100 else n, 2)
    return f


def seen(f):
    """Does the headset see a power source at all?"""
    return bool(f["usb_online"] or f["partner"] or f["contract_v"] or (f["vbus_v"] or 0) > 4.0)


def short(f):
    pd = (f"{f['contract_v']:.0f} V agreed" if f["contract_v"] else "no PD contract")
    cur = f"{f['bat_cur']:+.2f} A" if f["bat_cur"] is not None else "? A"
    if f.get("sourcing"):
        return f"gives power to what is plugged in (USB-C power role: source), battery {cur}" + \
            (f", {f['soc']} %" if f["soc"] is not None else "")
    return (f"{'sees power' if seen(f) else 'sees NO power'} (USB online {'yes' if f['usb_online'] else 'no'}, "
            f"USB-C partner {'yes' if f['partner'] else 'no'}, {pd}"
            + (f", VBUS {f['vbus_v']} V" if f["vbus_v"] is not None else "") + f"), battery {cur}"
            + (f", {f['soc']} %" if f["soc"] is not None else ""))


def boot_sleep_total():
    """Seconds this boot has spent suspended (CLOCK_BOOTTIME keeps counting in suspend, MONOTONIC stops)."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
    except (AttributeError, OSError):
        return 0.0


FINDINGS = {
    "not-detected-but-charges-asleep": (
        "The headset doesn't see the charger while it's on, but it charges while asleep",
        "While the headset is awake, nothing on its USB-C side reacts to the charger: no USB power, no USB-C "
        "partner, no power agreement. Asleep, the battery went up. So the charger and cable work, and the "
        "headset's USB-C power detection fails only while the system runs. Charge it asleep or off for now. "
        "charge-watch's auto-shutdown (\"shutdown_at\" in its settings) turns it off before it runs flat. "
        "Check the battery % goes up after: #2879 has units that drained while powered off on a charger."),
    "not-detected": (
        "The headset doesn't see the charger at all",
        "With the charger plugged in, nothing on the headset's USB-C side reacts: no USB power, no USB-C "
        "partner, no power agreement. Try another cable and another charger. If none is ever seen, "
        "it's the headset, not the charger. Run the sleep test too: some units charge only while asleep."),
    "sourcing": (
        "The headset powers what is plugged in, instead of charging from it",
        "The USB-C port agreed to be the power source, so the headset's battery feeds the other device. That is normal "
        "for an accessory. With a power bank or a charger it is the wrong way round: unplug it and plug it in again, "
        "and try another cable or another of its ports."),
    "qph2-stuck": (
        "The charger chip is stuck (the QPH2 bug, SteamOS issue #2879)",
        "The headset agreed power with the charger, but its charger chip went into its QPH2 mode and stopped "
        "taking input. Reseat the cable or switch chargers. If that does not help, try a plain 5 V source (a "
        "computer's USB-A port, or a basic charger): some owners report that it helps; it is not a cure. #2879 has a workaround (a root change: read the "
        "thread first). Don't let it reach 0 %, and don't leave it powered off on that charger: units in "
        "#2879 drained that way and never came back. Unplug it."),
    "aicl-50ma": (
        "Likely: the charger input is stuck at its 50 mA minimum (one tester's signature, #2879)",
        "The headset sees the charger, but its charger chip reads aicl_state 66560 while offline (online 0). "
        "One tester on SteamOS #2879 reported exactly this on a power bank: after the switch to 15 V the input "
        "stays at its 50 mA minimum. It is not confirmed on other units, so take it as a likely match. That "
        "tester posted a possible workaround, which needs Developer Mode, sudo and an unsigned kernel module "
        "(charge-watch does not run or include it): "
        "https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7223902695 . Meanwhile try a wall "
        "charger and another cable."),
    "battery-hot": (
        "Charging is limited by battery temperature",
        "Power is coming in, but the battery is hot and the charger has paused charging. That is the battery "
        "protecting itself, not a fault and not the QPH2 bug of SteamOS #2879. Let the headset cool: take it off "
        "your face, out of the sun, and give it a break from heavy games. Then run the report again."),
    "input-refused": (
        "The headset sees the charger but refuses its power",
        "The charger chip reports no usable input, without the QPH2 state. #2879 reports this with some power "
        "banks. Try a wall charger and another cable."),
    "pd-not-negotiated": (
        "The charger offers more than 5 V, but the headset stays at 5 V",
        "The charger advertises higher voltages, but the headset never agreed to one. It charges slowly at "
        "best, and drains while in use. Try another cable: a cable without USB-C PD support causes exactly "
        "this."),
    "5v-only": (
        "Only 5 V: a slow charger or cable",
        "The headset gets 5 V and no USB-C power agreement. That charges slowly when idle and can't keep up in "
        "use. Use a USB-C PD charger (9 V or more) and a PD cable."),
    "cant-keep-up": (
        "Power comes in, but the battery still drains",
        "Current is flowing in, but the battery gauge shows the battery losing charge. The charger is too weak "
        "for the load. Use a stronger PD charger."),
    "charging": (
        "Charging normally",
        "With this charger and cable, the battery is charging. If it fails at other times, run the report again "
        "then, while it's happening."),
    "unplugged": (
        "No charger plugged in",
        "Run `charge-watch report` with the charger you want to test plugged in, and follow the steps."),
    "unclear": (
        "No known pattern matched",
        "Nothing here matches a pattern charge-watch knows. Please share the report: it's exactly what's "
        "needed to learn a new one."),
}


def diagnose(steps, user_plugged=None, sleep=None):
    """steps: [(label, facts)], the last one being 'now, plugged in' for a guided run. Returns a pattern id."""
    allf = [f for _, f in steps]
    last = allf[-1]
    plugged_now = user_plugged if user_plugged is not None else seen(last)
    if not plugged_now:
        return "unplugged"
    if last.get("sourcing"):
        return "sourcing"
    if any(qph2_stuck(f["detail"]) for f in allf):
        return "qph2-stuck"
    if any(aicl_floor(f) and seen(f) for f in allf):
        return "aicl-50ma"
    replug = [f for label, f in steps if label.startswith("plugged")] or [last]
    if user_plugged and not any(seen(f) for f in replug):
        if sleep and sleep.get("charged"):
            return "not-detected-but-charges-asleep"
        return "not-detected"
    if any(f["detail"].get("Input OK") == 0 for f in replug):
        return "input-refused"
    if (last.get("bat_temp") or 0) >= DEFAULTS["hot"] and last["bat_status"] in ("Not charging", "Discharging") \
            and -0.10 < (last["bat_cur"] or 0) <= 0.05:
        return "battery-hot"
    full = last["bat_status"] == "Full" or (last["soc"] or 0) >= 95 and last["bat_status"] == "Not charging"
    if (last["bat_cur"] or 0) > 0.05 or last["bat_status"] == "Charging" or full:
        if (last["contract_v"] or 0) <= 5.5 and any(v > 5.5 for v, _ in last["pdos"]):
            return "pd-not-negotiated"
        return "charging"
    if last["contract_v"] is not None and last["contract_v"] <= 5.5:
        return "pd-not-negotiated" if any(v > 5.5 for v, _ in last["pdos"]) else "5v-only"
    if (last["bat_cur"] or 0) < -0.1 and seen(last):
        return "cant-keep-up"
    return "unclear"


def os_info(root="/"):
    rel = {}
    for line in (_read_capped(os.path.join(root, "etc/os-release"), 8192) or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            rel[k] = v.strip().strip('"')
    return {"name": rel.get("PRETTY_NAME") or rel.get("NAME"), "version": rel.get("VERSION_ID"),
            "build": rel.get("BUILD_ID"), "kernel": os.uname().release if hasattr(os, "uname") else None}


def _left_out(n):
    return f"({n} line{'s' if n != 1 else ''} left out: about another device or a wireless network, not the headset's charging)"


def journal_lines(args, pattern=None, n=150, scrub=None, tag=False, deny=None):
    """`journalctl -o json` lines as 'HH:MM:SS message' (no hostname field), filtered, scrubbed, last n.
    tag: put the sender (SYSLOG_IDENTIFIER) before each message, for a log that interleaves several.
    deny: lines matching it are left out even when `pattern` matches, and one closing line says how many."""
    scrub = scrub or scrubber()
    dropped = 0
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-q", "-o", "json"] + args, capture_output=True, text=True,
                           timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ["(journal not readable)"]
    out = []
    for raw in r.stdout.splitlines():
        e = _journal_entry(raw)
        if not e:
            continue
        t, msg = e
        if pattern and not pattern.search(msg):
            continue
        if deny and deny.search(msg):
            dropped += 1
            continue
        if tag:
            try:
                ident = json.loads(raw).get("SYSLOG_IDENTIFIER") or "?"
            except (ValueError, AttributeError):
                ident = "?"
            msg = f"{ident}: {msg}"
        out.append(time.strftime("%m-%d %H:%M:%S", time.gmtime(t)) + "Z " + scrub(msg))
    return (out[-n:] or ["(nothing)"]) + ([_left_out(dropped)] if dropped else [])


def valve_text(pattern, info, f0, steps, sleep, charger):
    pd = ", ".join(f"{v:g} V {a:g} A" for v, a in f0["pdos"]) if f0["pdos"] else None
    lines = [f"Steam Frame, {info.get('name') or 'SteamOS'} build {info.get('build') or '?'}."]
    lines.append(f"Charger and cable: {charger or '<fill in: charger model and wattage, cable>'}"
                 + (f" (the charger advertises {pd})." if pd else "."))
    obs = {
        "not-detected-but-charges-asleep": "While the headset is on, it does not detect the charger at all: no "
                                           "USB power, no USB-C partner, no PD contract. It does charge while "
                                           "asleep or off.",
        "not-detected": "With the charger plugged in, the headset does not detect it at all: no USB power, no "
                        "USB-C partner, no PD contract.",
        "qph2-stuck": "The charger chip enters QPH2 and stops taking input (status_detailed: Input OK 0 with IMP Trigger 1), "
                      "so the battery drains while plugged in. This matches SteamOS issue #2879.",
        "aicl-50ma": "The headset sees the charger, but pm8550b-charger/aicl_state reads 66560 while its online "
                     "reads 0: the input appears stuck at the 50 mA minimum after the switch to 15 V, as one tester "
                     "reported on SteamOS issue #2879 (comment 7223902695).",
        "sourcing": "With the charger or power bank plugged in, the headset's USB-C port takes the power source role "
                    "(typec power_role: source) and its battery drains into the other device.",
        "input-refused": "The headset sees the charger, but the charger chip reports no usable input "
                         "(status_detailed: Input OK 0).",
        "pd-not-negotiated": "The charger offers more than 5 V, but the headset never negotiates above 5 V.",
        "5v-only": "The headset only ever gets 5 V and no PD contract.",
        "cant-keep-up": "Current flows in, but the battery still discharges while plugged in.",
    }.get(pattern)
    if obs:
        lines.append(obs)
    if sleep and sleep.get("minutes"):
        lines.append(f"Sleep test: {sleep['summary']}.")
    lines.append("Recorded with charge-watch's guided test (github.com/frame-commons/charge-watch); the full report "
                 "is attached.")
    return " ".join(lines)


def _wait_enter(ask, prompt):
    try:
        ask(prompt)
        return True
    except EOFError:
        return False


def run_report(root="/", ask=input, say=print, guided=True, sleep_test=None, charger=None, out_dir=None,
               watch_s=30, sleep_wait_s=3600, awake_s=300, poll=2.0, clock=time.monotonic, slept=boot_sleep_total):
    """The guided report. `ask`/`say` are the console (tests pass their own). Returns the report's path."""
    scrub = scrubber(root)
    say("charge-watch report: " + ("a few questions, then " if guided else "") +
        "one text file you can read before you share it.")
    say("It reads charging-related files and log lines on this headset. It sends nothing anywhere.\n")
    t_start = time.time()
    steps, timeline, user_plugged, sleep = [], [], None, None
    snap0 = collect(root, scrub)
    steps.append(("as found", facts(snap0)))
    snaps = {"as found": snap0}
    if guided:
        a = ""
        try:
            a = ask("Is a charger plugged into the headset right now? [y/n] ").strip().lower()
        except EOFError:
            guided = False
        if guided:
            if not charger:
                try:
                    charger = ask("Which charger and cable? (e.g. 'Valve 45 W, its own cable'; Enter to skip) ").strip() or None
                except EOFError:
                    pass
            had = not a.startswith("n")
            if had:
                ok = _wait_enter(ask, "Unplug the charger from the headset now, then press Enter. ")
                if ok:
                    time.sleep(min(5, poll * 2))
                    s = collect(root, scrub); snaps["unplugged"] = s; steps.append(("unplugged", facts(s)))
                    say("  unplugged: " + short(steps[-1][1]))
            else:
                ok = True
            if ok:
                if _wait_enter(ask, ("Plug it back in now" if had else "Plug the charger into the headset now") +
                               ", then press Enter. "):
                    user_plugged = True
                    say(f"  watching for {watch_s} s …")
                    t0 = clock()
                    while True:
                        s = collect(root, scrub); f = facts(s)
                        timeline.append((round(clock() - t0), f))
                        if clock() - t0 >= watch_s:
                            break
                        time.sleep(poll)
                    snaps["plugged in"] = s; steps.append(("plugged in", f))
                    say("  plugged in: " + short(f))
            elif a.startswith("y"):
                user_plugged = True
            if sleep_test is None:
                try:
                    sleep_test = ask("Optional sleep test, 20 minutes or more: does it charge while asleep? "
                                     "[y/N] ").strip().lower().startswith("y")
                except EOFError:
                    sleep_test = False
            if sleep_test:
                sleep = run_sleep_test(root, ask, say, scrub, sleep_wait_s, awake_s, poll, slept)
    charger = scrub(charger).strip() or None if charger else None   # typed by the person: scrubbed like the rest
    pattern = diagnose(steps, user_plugged, sleep)
    title, explain = FINDINGS[pattern]
    info = os_info(root)
    f0 = steps[-1][1]
    text = [f"charge-watch report, {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t_start))} UTC",
            "",
            "READ THIS BEFORE YOU SHARE IT. It holds charging values from this headset's system files, the charge",
            "daemon's, the USB-C negotiation logger's and the kernel's USB-C/charger log lines from this boot, and",
            "your answers. Removed: serial numbers, the hostname, your user name and full name, home folders, MAC and",
            "IP addresses, e-mail addresses, Wi-Fi names, UUIDs and long hex ids. Each shows as a marker:",
            MARKERS + ".",
            "Other devices' batteries (controllers, keyboards) and kernel lines about them or about Wi-Fi and",
            "Bluetooth are left out, with a count. It cannot know every private word: a name you typed, or one a",
            "charger or program wrote into a log, stays. Nothing was sent anywhere.",
            "", "== Result ==", title, "", textwrap.fill(explain, 110), "",
            "== For Valve support (copy and paste; one line on purpose) ==",
            valve_text(pattern, info, f0, steps, sleep, charger), "",
            "== What it saw =="]
    text += [f"{label}: {short(f)}" for label, f in steps]
    text += [x for x in [boot_flags_text(boot_flags())] if x]
    if timeline:
        text += ["", "After plugging back in (seconds: what it saw):"]
        text += [f"  +{t:>3} s  {short(f)}" for t, f in timeline]
    if sleep:
        text += ["", "== Sleep test ==", sleep["summary"]]
    text += ["", "== System ==", f"{info.get('name')}, version {info.get('version')}, build {info.get('build')}, "
                                  f"kernel {info.get('kernel')}", f"user answer, charger plugged in: "
                                                                 f"{'yes' if user_plugged else 'no/unknown'}",
             f"charger and cable (user): {charger or '-'}", ""]
    # The daemon's lines interleaved with typec-logger-wrapper.sh's, which log the USB-C/PD negotiation (CC states,
    # VBUS, the PDOs offered and the one requested) around each QPH2 entry (brandond, SteamOS #2879). Shown only: no
    # rule reads them until there is real-headset data on what they look like when charging fails.
    text += [f"== Charge daemon and USB-C negotiation ({TYPEC_LOGGER}) log, this boot, in order "
             f"(last {LOG_LINES} lines) =="]
    text += journal_lines(["-b", "-t", DAEMON, "-t", TYPEC_LOGGER], n=LOG_LINES, scrub=scrub, tag=True)
    text += ["", "== Kernel log, USB-C and charger lines, this boot (last 150) =="]
    text += journal_lines(["-k", "-b"], KERNEL_LINES, n=150, scrub=scrub, deny=OTHER_DEVICE)
    # Apart from the 150 lines above: these come at the very start of a boot, the first to fall off the end.
    text += ["", "== Charger faults latched at start-up (kernel log, last 20 boots that have them) =="]
    text += boot_latches(scrub)
    ev = []
    try:
        with open(os.path.join(STATE_DIR, "events.jsonl")) as fh:
            ev = fh.read().splitlines()[-50:]
    except OSError:
        pass
    text += ["", "== charge-watch's own events (last 50) =="] + ([scrub(e) for e in ev] or ["(none)"])
    text += ["", "== Values: as found =="] + [f"{k} = {v}" for k, v in sorted(snap0.items())]
    prev = snap0
    for label in ("unplugged", "plugged in"):
        if label in snaps:
            diff = {k: v for k, v in snaps[label].items() if prev.get(k) != v}
            gone = [k for k in prev if k not in snaps[label]]
            text += ["", f"== Values: changed when {label} =="] + [f"{k} = {v}" for k, v in sorted(diff.items())] \
                + [f"{k} (gone)" for k in sorted(gone)] + ([] if diff or gone else ["(nothing changed)"])
            prev = snaps[label]
    summary = {"v": 1, "pattern": pattern, "build": info.get("build"), "version": info.get("version"),
               "charger": charger, "pdos": f0["pdos"], "guided": bool(guided and user_plugged is not None),
               "sleep": {k: sleep[k] for k in ("minutes", "soc_delta", "mah_delta", "charged") if k in sleep}
               if sleep else None}
    text += ["", "== Summary (one line, for the reports table) ==", "charge-watch-summary " + json.dumps(summary)]
    out_dir = out_dir or os.path.expanduser("~")
    path = os.path.join(out_dir, time.strftime("charge-watch-report-%Y%m%dT%H%MZ.txt", time.gmtime(t_start)))
    with open(path, "w") as fh:
        fh.write("\n".join(text) + "\n")
    say(f"\nResult: {title}")
    say(f"\nWrote {path}")
    say("Read it first. To share it: open https://github.com/frame-commons/charge-watch/issues/new?template="
        "charging-report.yml and drag the file in, or attach it to your Valve support ticket.")
    return path


def run_sleep_test(root, ask, say, scrub, wait_s, awake_s, poll, slept):
    """Charge gained across one suspend, then over `awake_s` awake, both on the charger."""
    a = facts(collect(root, scrub)); s0 = slept()
    if not _wait_enter(ask, "Keep the charger plugged in. Press Enter, then put the headset to sleep (power button). "
                            "Wake it after 20 minutes or more; the test carries on by itself. "):
        return None
    t0 = time.monotonic()
    while slept() - s0 < 60 and time.monotonic() - t0 < wait_s:
        time.sleep(poll)
    asleep = slept() - s0
    if asleep < 60:
        return {"summary": "No sleep was detected, so there is no sleep result."}
    time.sleep(min(10, poll * 5))
    b = facts(collect(root, scrub))
    say(f"  awake again after {asleep / 60:.0f} min asleep; now {awake_s // 60} min awake on the charger …")
    time.sleep(awake_s)
    c = facts(collect(root, scrub))
    res = {"minutes": round(asleep / 60), "soc_delta": None, "mah_delta": None}
    if a["soc"] is not None and b["soc"] is not None:
        res["soc_delta"] = b["soc"] - a["soc"]
    if a["charge_mah"] is not None and b["charge_mah"] is not None:
        res["mah_delta"] = round(b["charge_mah"] - a["charge_mah"])
    res["charged"] = (res["mah_delta"] or 0) > 20 or (res["soc_delta"] or 0) >= 1
    awake = ""
    if b["soc"] is not None and c["soc"] is not None:
        awake = f"; then {c['soc'] - b['soc']:+d} % in {awake_s // 60} min awake"
    if b["charge_mah"] is not None and c["charge_mah"] is not None:
        awake += f" ({c['charge_mah'] - b['charge_mah']:+.0f} mAh)"
    gain = f"{res['soc_delta']:+d} %" if res["soc_delta"] is not None else "?"
    if res["mah_delta"] is not None:
        gain += f" ({res['mah_delta']:+d} mAh)"
    res["summary"] = f"{gain} in {res['minutes']} min asleep on the charger{awake}"
    return res


def summary_line(path):
    """The reports-table entry for a report file (for maintainers: data/reports.json)."""
    with open(path, errors="replace") as fh:
        for line in fh:
            if line.startswith("charge-watch-summary "):
                return json.loads(line.split(" ", 1)[1])
    raise ValueError("no charge-watch-summary line in " + path)


class SleepNote:
    """While `run` watches: notices that the headset was asleep, and what the battery did meanwhile."""
    def __init__(self, slept=boot_sleep_total):
        self.slept, self.last, self.prev = slept, slept(), None

    def step(self, s):
        now, ev = self.slept(), None
        if now - self.last >= 60 and self.prev is not None:
            ev = {"t": time.time(), "event": "slept", "minutes": round((now - self.last) / 60),
                  "soc_before": self.prev.get("soc"), "soc_after": s.get("soc"),
                  "plugged_before": bool(plugged(self.prev)), "plugged_after": bool(plugged(s))}
        self.last, self.prev = now, s
        return ev


# ---------- collect: the raw logs a SteamOS developer asks for, in one archive (charge-watch collect) ----------
# On #2879 a commenter (not from Valve) asked for the `typec-logger-wrapper.sh` and `deckard_charge_daemon` logs "for a couple minutes
# around when you connect" the charger, and whether the source offers PPS and at what voltages. `collect` saves
# exactly that for a time window, plus the sysfs state and the PD source capabilities, scrubbed like a report.
# No questions, no network, no model. Not yet run on a real headset (see the README).

COLLECT_TAGS = (DAEMON, TYPEC_LOGGER)   # both are journal SYSLOG_IDENTIFIERs on SteamOS (#2879)
NOT_CHARGING = ("stuck", "no-input", "cant-keep-up", "discharge", "draining")
COLLECT_EVERY = 3600   # s: the automatic snapshot (collect_on_alert) runs at most this often


def journal_window(idents, t0, t1, scrub, kernel=False, pattern=None, deny=None):
    """Journal lines from t0 to t1 (epoch s) as 'MM-DD HH:MM:SSZ tag: message', any boot, scrubbed. No hostname.
    deny: as in journal_lines."""
    args = ["journalctl", "--no-pager", "-q", "-o", "json", "--since", "@%d" % int(t0), "--until", "@%d" % math.ceil(t1)]
    args += ["_TRANSPORT=kernel"] if kernel else [x for i in idents for x in ("-t", i)]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return [f"(journal not readable: {e})"]
    out, dropped = [], 0
    for raw in r.stdout.splitlines():
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        msg = message_text(e.get("MESSAGE"))
        if pattern and not pattern.search(msg):
            continue
        if deny and deny.search(msg):
            dropped += 1
            continue
        t = int(e.get("__REALTIME_TIMESTAMP", "0")) / 1e6
        tag = "kernel" if kernel else (e.get("SYSLOG_IDENTIFIER") or "?")
        out.append(time.strftime("%m-%d %H:%M:%S", time.gmtime(t)) + "Z " + scrub(f"{tag}: {msg}"))
    if not out and r.returncode != 0:
        return [f"(journalctl failed: {scrub(r.stderr.strip())[:300]})"]
    return (out or ["(nothing in this window)"]) + ([_left_out(dropped)] if dropped else [])


# The charger faults the PM8550B driver finds latched at start-up, which kernels since late October 2026 log once per
# boot ('PON  BUCK LT 0x03 (RT 0x01): soft start not done, CFLY hard fault'; HunterWare, SteamOS #2879). LT = latched
# since the last reset, RT = right now.
BOOT_LATCH = re.compile(r"\bPON\s+([A-Z]+)\s+LT\s+0x[0-9a-f]+\s+\(RT\s+0x[0-9a-f]+\):\s*(.*)", re.I)
BOOT_LATCH_NOTE = ("Shown only, never a verdict: a headset that charges normally logs 'input missing poller' and "
                   "'CFLY hard fault' too.")


BOOT_FLAGS = ("CFLY hard fault", "soft start not done")     # the two worth naming outside that section


def boot_flags():
    """Which of BOOT_FLAGS the charger had latched when this boot started."""
    if not shutil.which("journalctl"):
        return []
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-q", "-o", "json", "-b", "_TRANSPORT=kernel", "-g",
                            "PON +[A-Z]+ +LT"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    got = [m.group(2).lower() for m in (BOOT_LATCH.search(e[1]) for e in
                                        (_journal_entry(x) for x in r.stdout.splitlines()) if e) if m]
    return [k for k in BOOT_FLAGS if any(k.lower() in g for g in got)]


def boot_flags_text(flags):
    return ("Charger chip at this start-up: " + ", ".join(flags) + ". A detail for a bug report, not a verdict: our own "
            "unit latched these at earlier start-ups too and still charged.") if flags else ""


def boot_latches(scrub, boots=20):
    """What the charger had latched at each start-up the journal still holds, oldest first, then how many boots showed
    each flag. Boots are numbered, not dated: when someone uses their headset is nobody's business."""
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-q", "-o", "json", "_TRANSPORT=kernel", "-g", "PON +[A-Z]+ +LT"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ["(journal not readable)"]
    seen = {}
    for raw in r.stdout.splitlines():
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        m = BOOT_LATCH.search(message_text(e.get("MESSAGE")) or "")
        if m:
            seen.setdefault(e.get("_BOOT_ID"), []).append((scrub(m.group(0).strip()), m.group(2)))
    if not seen:
        if r.returncode != 0 and r.stderr.strip():
            return [f"(journalctl failed: {scrub(r.stderr.strip())[:300]})"]
        return ["(none found: this kernel does not log them, or the journal no longer holds the start of a boot)"]
    kept = list(seen.values())[-boots:]
    out, count = [], {}
    for i, rows in enumerate(kept, 1):
        out += [f"boot {i} of {len(kept)}:"] + [f"  {text}" for text, _ in rows]
        for flag in {x.strip() for _, flags in rows for x in flags.split(",")} - {"", "none"}:
            count[flag] = count.get(flag, 0) + 1
    out += ["", f"Latched, in how many of these {len(kept)} boots:"]
    out += [f"  {scrub(k)}: {n}" for k, n in sorted(count.items(), key=lambda x: (-x[1], x[0]))] or ["  (nothing)"]
    return out + [BOOT_LATCH_NOTE]


def pd_caps(snap):
    """Every PD capability object in a snapshot, labelled: [(pd, side, name, kind, text)]. PPS = programmable_supply."""
    objs = {}
    for k, v in snap.items():
        m = re.match(r"sys/class/usb_power_delivery/(pd\d+)/(source|sink)-capabilities/([^/]+)/([^/]+)$", k)
        if m:
            objs.setdefault(m.group(1, 2, 3), {})[m.group(4)] = v

    def n(s):
        x = _num(re.sub(r"[^\d.]", "", s or ""))
        return x / 1000 if x is not None else None
    out = []
    for (pd, side, name), a in sorted(objs.items(), key=lambda x: (x[0][0], x[0][1], int(re.match(r"\d*", x[0][2]).group() or 0))):
        kind = name.split(":", 1)[-1]
        if "voltage" in a:
            text = f"{n(a['voltage']):g} V"
        elif "minimum_voltage" in a or "maximum_voltage" in a:
            text = f"{n(a.get('minimum_voltage')) or 0:g}-{n(a.get('maximum_voltage')) or 0:g} V"
        else:
            text = "?"
        if a.get("maximum_current"):
            text += f", up to {n(a['maximum_current']):g} A"
        if a.get("maximum_power"):
            text += f", up to {n(a['maximum_power']):g} W"
        if kind == "programmable_supply":
            text += " (PPS)" + (", power limited" if a.get("pps_power_limited") == "1" else "")
        out.append((pd, side, name, kind, text))
    return out


def last_not_charging(state_dir=None):
    """Time of the last not-charging warning in charge-watch's own events, or None."""
    try:
        with open(os.path.join(state_dir or STATE_DIR, "events.jsonl")) as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    for raw in reversed(lines):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if e.get("event") == "alert" and e.get("alert") in NOT_CHARGING:
            return float(e.get("t") or 0) or None
    return None


COLLECT_MIN = 5        # minutes collected by default
COLLECT_REACH = 60     # minutes: how far back the default window goes to find the plug-in
RESEAT_GAP = 600       # s: plug-ins closer than this after an unplug belong to one attempt


def first_plug_in(end, reach=COLLECT_REACH):
    """When the present attempt at charging began, or None: the last plug-in in the `reach` minutes before `end`, and
    back from it through reseats and charger swaps to the first of them, the one that went wrong."""
    t0 = end - reach * 60
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-q", "-o", "json", "-t", TYPEC_LOGGER, "-t", DAEMON, "--since",
                            "@%d" % int(t0), "--until", "@%d" % math.ceil(end)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = sorted((e for e in (_journal_entry(x) for x in r.stdout.splitlines()) if e and t0 <= e[0] <= end + 1),
                   key=lambda e: e[0])
    ports = [(t, m.group(1)) for t, m in ((t, TCPM_STATE.search(line)) for t, line in lines) if m]
    edges = [(t, st == "SNK_ATTACHED") for t, st in ports if st in ("SNK_ATTACHED", "SNK_UNATTACHED")]
    if not any(on for _, on in edges):      # no USB-C log: the daemon's own online flag
        usb = [(t, m.group(1) == "1") for t, m in ((t, PATTERNS["usb"].search(line)) for t, line in lines) if m]
        edges = [b for a, b in zip(usb, usb[1:]) if a[1] != b[1]]
    first = None
    for t, on in reversed(edges):
        if on:
            first = t
        elif first is not None and first - t > RESEAT_GAP:
            break
    return first


def collect_bundle(root="/", minutes=None, around=None, out_dir=None, now=None, state_dir=None, why="on request"):
    """Writes ~/charge-watch-logs-<UTC time>.tar.gz and returns its path. Window: the last `minutes` before now, or
    `minutes` either side of `around` (epoch s; never past now). Without `minutes`: COLLECT_MIN, and back to a minute
    before the plug-in (first_plug_in) where that is earlier."""
    scrub = scrubber(root)
    now, reach = now or time.time(), minutes is None
    minutes = COLLECT_MIN if reach else minutes
    if around:
        t0, t1 = around - minutes * 60, min(around + minutes * 60, now)
    else:
        t0, t1 = now - minutes * 60, now
    if reach:
        t = first_plug_in(around or now)
        if t and t - 60 < t0:
            t0 = t - 60
            why += ", and back to when the charger was plugged in"
        elif not t:
            why += f"; no plug-in seen in the {COLLECT_REACH} min before: --minutes N reaches further"
    ts = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + " UTC"   # noqa: E731
    snap = collect(root, scrub)
    f = facts(snap)
    caps = pd_caps(snap)
    info = os_info(root)
    src = [c for c in caps if c[1] == "source"]
    pps = [c for c in src if c[3] == "programmable_supply"]
    files = {}
    files["README.txt"] = "\n".join([
        "charge-watch collect: raw charging logs for SteamOS issue #2879",
        "https://github.com/ValveSoftware/SteamOS/issues/2879", "",
        f"Window: {ts(t0)} to {ts(t1)} ({why}).", f"Made: {ts(now)}.", "",
        "journal.txt   the charge daemon (deckard_charge_daemon) and USB-C/PD negotiation (typec-logger-wrapper.sh)",
        "              lines in that window, in order",
        "kernel.txt    kernel USB-C, PD and charger lines in that window",
        "boot-faults.txt  charger faults the kernel found latched at each start-up, the last 20 boots that have them,",
        "              whatever the window; boots are numbered, not dated",
        "pd.txt        the PD capabilities the charger offers (PPS ranges included) and the agreed contract, now",
        "sysfs.txt     power_supply, typec, usb_power_delivery, /run/deckardcharger and charger ADC values, now",
        "system.txt    SteamOS version, build and kernel",
        "events.txt    charge-watch's own warnings in that window", "",
        "READ IT BEFORE YOU SHARE IT. Removed: serial numbers, the hostname, your user name and full name, home",
        "folders, MAC and IP addresses, e-mail addresses, Wi-Fi names, UUIDs and long hex ids. Each shows as a marker:",
        MARKERS + ".",
        "Other devices' batteries (controllers, keyboards) and kernel lines about them or about Wi-Fi and Bluetooth",
        "are left out, with a count. It cannot know every private word: a name a charger or program wrote into a log",
        "stays. Nothing was sent anywhere. pd.txt and sysfs.txt are the state when this was made: plug the charger in",
        "first if you want its capabilities in them.", ""])
    files["journal.txt"] = "\n".join(journal_window(COLLECT_TAGS, t0, t1, scrub)) + "\n"
    files["kernel.txt"] = "\n".join(journal_window((), t0, t1, scrub, kernel=True, pattern=KERNEL_LINES,
                                                    deny=OTHER_DEVICE)) + "\n"
    files["boot-faults.txt"] = "\n".join(boot_latches(scrub)) + "\n"
    pd = [f"Now: {short(f)}", "",
          f"Agreed contract: {f['contract_v']:g} V" if f["contract_v"] else "Agreed contract: none read "
          "(/run/deckardcharger/typec_contract)",
          f"Raw contract: {snap.get(REPORT_RUN + '/typec_contract', '(none)')}", "",
          "PPS offered: " + ("yes, " + "; ".join(c[4] for c in pps) if pps else "no" if src else
                             "unknown (no source capabilities read: is the charger plugged in?)"), "",
          "Capabilities (pd, side, object: value):"]
    pd += [f"  {p} {side} {name}: {text}" for p, side, name, _, text in caps] or ["  (none in sysfs)"]
    files["pd.txt"] = "\n".join(pd) + "\n"
    files["sysfs.txt"] = "\n".join(f"{k} = {v}" for k, v in sorted(snap.items())) + "\n"
    files["system.txt"] = "\n".join([f"name: {info.get('name')}", f"version: {info.get('version')}",
                                     f"build: {info.get('build')}", f"kernel: {info.get('kernel')}"]) + "\n"
    ev = []
    try:
        with open(os.path.join(state_dir or STATE_DIR, "events.jsonl")) as fh:
            for raw in fh:
                try:
                    if t0 - 60 <= float(json.loads(raw).get("t") or 0) <= t1 + 60:
                        ev.append(scrub(raw.rstrip("\n")))
                except (ValueError, AttributeError):
                    pass
    except OSError:
        pass
    files["events.txt"] = "\n".join(ev or ["(none)"]) + "\n"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    name = f"charge-watch-logs-{stamp}"
    out_dir = out_dir or os.path.expanduser("~")
    path = os.path.join(out_dir, name + ".tar.gz")
    tmp = path + ".part"
    with tarfile.open(tmp, "w:gz") as tar:
        for fn, body in files.items():
            data = body.encode()
            ti = tarfile.TarInfo(f"{name}/{fn}")
            ti.size, ti.mtime, ti.mode = len(data), int(now), 0o644   # uid/gid 0, no user or group names
            tar.addfile(ti, io.BytesIO(data))
    os.replace(tmp, path)
    return path


def cmd_collect(a):
    n = COLLECT_MIN if a.minutes is None else a.minutes
    around, why = None, f"the last {n} min"
    if a.last:
        around = last_not_charging()
        if not around:
            print("charge-watch: no not-charging warning in " + os.path.join(STATE_DIR, "events.jsonl") +
                  "; collecting the last %d min instead" % n, file=sys.stderr)
        else:
            why = f"{n} min either side of the last not-charging warning"
    path = collect_bundle(root=a.root, minutes=a.minutes, around=around, out_dir=a.out, why=why)
    print(path)
    print("Read it first (tar -xzf it, or open it in a file manager). To share: attach it to SteamOS #2879, "
          "https://github.com/ValveSoftware/SteamOS/issues/2879, or to your Valve support ticket.", file=sys.stderr)
    return 0


class AutoCollect:
    """collect_on_alert (off by default): one archive when a not-charging warning fires, at most every COLLECT_EVERY s."""

    def __init__(self, on, every=COLLECT_EVERY, clock=time.monotonic, bundle=None):
        self.on, self.every, self.clock, self.last = bool(on), every, clock, None
        self.bundle = bundle or (lambda: collect_bundle(why="automatic, when charge-watch warned"))

    def step(self, k):
        if not self.on or k not in NOT_CHARGING or (self.last is not None and self.clock() - self.last < self.every):
            return None
        self.last = self.clock()

        def go():
            try:
                path = self.bundle()
                home = os.path.expanduser("~")     # the events file gets attached to bug reports: no user name in it
                if home != "/" and path.startswith(home + os.sep):
                    path = "~" + path[len(home):]
                log_event({"t": time.time(), "event": "collected", "alert": k, "path": path})
            except Exception as e:  # noqa: BLE001 - never stop the watcher over a log archive
                _warn(f"collect failed: {e}")
        th = threading.Thread(target=go, daemon=True)
        th.start()
        return th


# ---------- commands ----------

SETTINGS = {"repeat": int, "repeat_low": int, "volume_floor": float, "beeps": int, "push_repeat": int,
            "shutdown_at": int, "countdown": int, "shutdown_hold": int, "startup_grace": int, "alert": str, "say_cmd": str, "voice": str}
ALERT_MODES = ("auto", "chime", "speech", "print")


def _warn(msg):
    print("charge-watch: " + msg, file=sys.stderr, flush=True)


def settings(a, cfg):
    """Each setting from the command line, else config.json, else the default. A bad value in config.json is
    reported and replaced by the default: a typo must never stop the watcher at the moment it is needed."""
    o = {}
    for k, typ in SETTINGS.items():
        v = getattr(a, k, None)
        if v is None:
            v = cfg.get(k)
        if v is None or v == "":
            o[k] = DEFAULTS.get(k)
            continue
        try:
            if typ is int and isinstance(v, float) and v != int(v):
                raise ValueError
            v = typ(v) if not isinstance(v, bool) else None
            if v is None or (typ in (int, float) and v < 0):
                raise ValueError
            o[k] = v
        except (TypeError, ValueError):
            _warn(f"ignoring {k}={v!r} in the settings (want a {typ.__name__}); using {DEFAULTS.get(k)!r}")
            o[k] = DEFAULTS.get(k)
    if o["alert"] not in ALERT_MODES:
        if o["alert"] is not None:
            _warn(f"ignoring alert={o['alert']!r}; using auto")
        o["alert"] = "auto"
    if o["voice"] not in VOICE_MODES:
        _warn(f"ignoring voice={o['voice']!r} (want auto, tts or off); using auto")
        o["voice"] = "auto"
    o["volume_floor"] = min(float(o["volume_floor"]), 1.0)
    o["beeps"] = max(1, min(o["beeps"], 10))
    o["repeat"], o["repeat_low"] = max(10, o["repeat"]), max(10, o["repeat_low"])
    if o["shutdown_at"] == 0:
        o["shutdown_at"] = None          # 0 = off
    if o["shutdown_at"] is not None and not 1 <= o["shutdown_at"] <= 30:
        _warn(f"shutdown_at={o['shutdown_at']} is outside 1-30 %; auto-shutdown is OFF")
        o["shutdown_at"] = None
    if o["startup_grace"] > 3600:
        _warn(f"startup_grace={o['startup_grace']} is over 3600 s; using 3600")
        o["startup_grace"] = 3600
    return o


def describe_settings(o, cfg):
    sv = push_services(cfg)
    return (f"repeat {o['repeat']} s ({o['repeat_low']} s at {DEFAULTS['low']} % or below), "
            f"volume floor {o['volume_floor']}, beeps {o['beeps']}, "
            f"auto-shutdown {'at ' + str(o['shutdown_at']) + ' %, not in the first ' + str(o['startup_grace']) + ' s after boot' if o['shutdown_at'] else 'off'}, "
            f"push {', '.join(sv) if sv else 'off'}, speech: {speech_path(o['voice'], _say(o))}")


def watchers(a, o):
    return (Rules(drop=a.drop, window=a.window, hold=a.hold), Announcer(o["repeat"], o["repeat_low"]),
            ShutdownGuard(o["shutdown_at"], hold=o["shutdown_hold"], countdown=o["countdown"], grace=o["startup_grace"]))


def cmd_replay(a):
    o = settings(a, {})
    if getattr(a, "startup_grace", None) is None:
        o["startup_grace"] = 0           # a saved journal rarely starts at boot: no grace unless asked for
    rules, ann, guard = watchers(a, o)
    alerts, events, n, last = [], [], 0, None
    for s in samples_from_lines(load_saved(a.file), port=rules.port):
        n += 1; last = s
        act = rules.step(s)
        events += rules.take_events()
        for k in ann.step(s["t"], act, plugged(s), charging_now(s), s.get("soc"), rules.src_t) + guard.step(s):
            notes = alert_notes(k, s, rules)
            said = rules.say(k)
            alerts.append({"t": s["t"], "alert": k, "sample": s, **({"say": said} if said != k else {}), **({"notes": notes} if notes else {})})
        if guard.done:
            break                # the headset would have powered off here
    if a.json:
        print(json.dumps({"samples": n, "alerts": alerts, "events": events, "last": last}))
    else:
        print(f"{n} status blocks read" + (f", last: {describe(last)}" if last else ""))
        for e in events:
            if e["event"] == "early-sign":
                print(f"  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e['t']))}  {'early sign':<12}  {e['line']}")
        for e in alerts:
            print(f"  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e['t']))}  {e['alert']:<12}  {describe(e['sample'])}"
                  + (f"  -> {e['say']}" if e.get("say") else ""))
            for note in e.get("notes", []):
                print(f"      {note}")
        if not alerts:
            print("  no alerts")
    return 0


def alert_notes(kind, s, rules=None):
    """Every written note for an alert: a named likely cause (LIKELY), then the rules' own notes."""
    why = likely(s) if kind in SEVERE else None
    return ([LIKELY[why]] if why else []) + (rules.notes(kind, s) if rules else [])


def describe(s):
    parts = []
    if "qph" in s:
        parts.append(f"QPH{s['qph']}")
    if "usb_v" in s:
        parts.append(f"USB {s['usb_v']:.1f} V {s.get('usb_cur', 0):.2f} A (offered {s.get('usb_neg_v', 0):.0f} V {s.get('usb_neg_a', 0):.1f} A)")
    elif "usb_online" in s:
        parts.append("plugged in" if s["usb_online"] else "unplugged")
        if s.get("usb_neg_v"):
            parts.append(f"{s['usb_neg_v']:.1f} V offered")
    if s.get("soc") is not None:
        parts.append(f"{s['soc']} %")
    cur = battery_current(s)
    if cur is not None:
        parts.append(f"battery {cur:+.2f} A")
    if s.get("bat_status") or s.get("chg_stat"):
        parts.append((s.get("bat_status") or s.get("chg_stat")).lower())
    if temp_text(s):
        parts.append(f"battery {temp_text(s)}")
    return ", ".join(parts)


def latest_daemon_sample():
    if not journal_readable():
        return None
    try:
        r = subprocess.run(["journalctl", "-o", "json", "-t", DAEMON, "-n", "20", "--no-pager"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    pairs = [e for e in (_journal_entry(x) for x in r.stdout.splitlines()) if e]
    got = [s for s in samples_from_lines(pairs) if "usb_online" in s]
    return got[-1] if got else None


STALE = 120  # s: a daemon block older than this is not "now"
HISTORY = 900  # s of the daemon's blocks `status` reads first, for what one reading cannot say


# The running service leaves its verdict here after every reading, so `status` and the alarm give one answer.

def state_path(state_dir=None):
    return os.path.join(state_dir or STATE_DIR, "state.json")


def write_state(st, state_dir=None):
    try:
        os.makedirs(state_dir or STATE_DIR, exist_ok=True)
        tmp = state_path(state_dir) + ".part"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, state_path(state_dir))
    except OSError:
        pass


def service_state(now=None, state_dir=None):
    """The running service's last verdict, or None if it is not running (nothing written for STALE s)."""
    try:
        with open(state_path(state_dir)) as f:
            st = json.load(f)
        age = (time.time() if now is None else now) - float(st["t"])
        ok = -5 <= age <= STALE and all(k in MESSAGES for k in st["active"] + list(st["say"].values()))
        return st if ok else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def recent_daemon_samples(now, span=HISTORY):
    """The charge daemon's blocks of the last `span` s of this boot. A stall that began with the input falling to 0 A
    in QPH2 reads as plain "no input" minutes later: only what came before tells the two apart."""
    if not shutil.which("journalctl"):
        return []
    try:
        r = subprocess.run(["journalctl", "-o", "json", "-b", "-t", DAEMON, "--since", "@%d" % (now - span), "--no-pager",
                            "-q"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return list(samples_from_lines(e for e in (_journal_entry(x) for x in r.stdout.splitlines()) if e))


def recent_port_lines(n=80):
    """The USB-C port's last tcpm lines from this boot, as (t, line)."""
    if not shutil.which("journalctl"):
        return []
    try:
        r = subprocess.run(["journalctl", "-o", "json", "-b", "-t", TYPEC_LOGGER, "-n", str(n), "--no-pager"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [e for e in (_journal_entry(x) for x in r.stdout.splitlines()) if e and TCPM_LINE.search(e[1])]


def cmd_status(a):
    cfg = load_config(a.config)
    o = settings(a, cfg)
    sysfs = read_sysfs(a.sysfs)
    s, note = latest_daemon_sample(), None
    if s and time.time() - s["t"] > STALE:
        note = f"the charge daemon last logged {int(time.time() - s['t'])} s ago; using sysfs"
        s = None
    s = merge_sysfs(s, sysfs) if s else sysfs
    p = plugged(s)
    rules = Rules(hold=0, weak_hold=0, drain_hold=0, slow_hold=0)
    for old in recent_daemon_samples(s["t"]):
        if old["t"] < s["t"] - 0.5:
            rules.step(old)
    for t, line in recent_port_lines():
        rules.port.feed(t, line)
    w = rules.port.waiting(s["t"])
    no_power = not p and w is not None and w >= DEFAULTS["hold"]   # a plug-in this second is still negotiating
    act = rules.step(s) if p or no_power else [k for k in rules.step(s) if k == "sourcing"]
    say, by = {k: rules.say(k) for k in act}, "this reading"
    svc = service_state()
    if svc and svc["plugged"] == bool(p) and svc["active"] and (act or not charging_now(s)):
        act, say, by = svc["active"], svc["say"], "the running service"    # what the alarm is saying: one verdict
    elif svc and set(act) & set(SEVERE):
        note = "; ".join(x for x in (note, "the service has not warned yet: a fault has to last first") if x)
    r = {"source": s.get("src"), "sample": s, "plugged": bool(p), "verdict": act or ["ok"], "verdict_by": by,
         "messages": list(dict.fromkeys(MESSAGES[say.get(k, k)] for k in act)), "note": note,
         "notes": list(dict.fromkeys(n for k in act for n in rules.notes(k, s))),
         "likely": (lambda w: {"id": w, "text": LIKELY[w]} if w else None)(likely(s) if set(act) & set(SEVERE) else None),
         "boot_flags": boot_flags(),
         "settings": {**{k: o[k] for k in SETTINGS}, "push": push_services(cfg), "speech": speech_path(o["voice"], _say(o))}}
    if a.json:
        print(json.dumps(r))
    else:
        print(f"{describe(s)}  [{s.get('src')}]" + (f"  ({note})" if note else ""))
        print(("verdict: " + ", ".join(r["verdict"]) + (f"  (from {by})" if act and svc else "")) if p or act else
              "verdict: not plugged in")
        for m in r["messages"]:
            print("  " + m)
        if r["likely"]:
            print("  " + r["likely"]["text"])
        for n in r["notes"]:
            print("  " + n)
        if r["boot_flags"]:
            print("  " + boot_flags_text(r["boot_flags"]))
        print("settings: " + describe_settings(o, cfg))
    return 1 if set(act) - {"slow", "sourcing"} else 0


def _say(o):
    return o["say_cmd"].split() if o["say_cmd"] else None


def cmd_test_alert(a):
    cfg = load_config(a.config)
    o = settings(a, cfg)
    alert("no-input", o["alert"], _say(o), o["volume_floor"], o["beeps"],
          text="This is a charge-watch test. " + MESSAGES["no-input"], voice=o["voice"], spoken=["test", "no-input"])
    if a.push:
        if not push_services(cfg):
            print(f"charge-watch: no push service set up in {a.config or CONFIG}", file=sys.stderr)
            return 1
        res = push("test", "Test from charge-watch: if you can read this, push works.", cfg)
        print("push: " + ", ".join(f"{k} {v}" for k, v in res.items()))
        return 0 if all(v == "ok" for v in res.values()) else 1
    return 0


def cmd_test_shutdown(a):
    cfg = load_config(a.config)
    o = settings(a, cfg)
    alert("shutdown-warn", o["alert"], _say(o), o["volume_floor"], o["beeps"], text=message("shutdown-warn", o),
          voice=o["voice"])
    alert("poweroff", o["alert"], _say(o), o["volume_floor"], 1, voice=o["voice"])
    c = poweroff_command()
    print("test only, nothing powered off. It would run: " + (" ".join(c) if c else "(no power-off command found)"))
    print("auto-shutdown is " + (f"ON at {o['shutdown_at']} %, not in the first {o['startup_grace']} s after boot; "
                                 "cancel a countdown with `charge-watch cancel`" + (" or the notification's button"
                                 if notify_has_actions() else "") if o["shutdown_at"] else
                                 'OFF (turn it on with "shutdown_at": 5 in ' + (a.config or CONFIG) + ")"))
    return 0 if c else 1


def cmd_cancel(a):
    try:
        request_cancel()
    except OSError as e:
        _warn(f"could not leave the cancel request: {e}")
        return 1
    print("Asked charge-watch to cancel the shutdown. It says so out loud within a few seconds if one was under way;\n"
          "it stays off until the battery charges again or climbs back above the threshold, or the headset sleeps.\n"
          "Then plug into a charger that works.")
    return 0


DAEMON_SILENT = 90  # s without a finished daemon block -> poll sysfs until it comes back


def cmd_run(a):
    cfg = load_config(a.config)
    o = settings(a, cfg)
    rules, ann, guard = watchers(a, o)
    guard.booted_at = 0.0                # time.monotonic() counts from boot (Linux), sleep excluded: grace = awake s
    take_cancel()                        # a request left from before this start is stale by definition
    gate = PushGate(o["push_repeat"])
    snapshot = AutoCollect(cfg.get("collect_on_alert") is True)
    use_daemon = not a.sysfs_only and journal_readable()
    print(f"charge-watch: watching via {'the charge daemon journal' if use_daemon else 'sysfs every %ds' % a.every}"
          f"; alerts: {o['alert']}; {describe_settings(o, cfg)}", flush=True)
    log_event({"t": time.time(), "event": "start", "source": "daemon" if use_daemon else "sysfs",
               "shutdown_at": o["shutdown_at"], "push": push_services(cfg)})

    def fire(k, s):
        said = rules.say(k)
        text = message(said, o)
        why = likely(s) if k in SEVERE else None
        note = " ".join(alert_notes(k, s, rules)) or None
        log_event({"t": time.time(), "event": "alert", "alert": k, "sample": s, **({"say": said} if said != k else {}),
                   **({"likely": why} if why else {}),
                   **({"note": note} if note else {})})
        snapshot.step(k)
        th = None
        if push_services(cfg) and gate.allow(s["t"], k, said):
            th = threading.Thread(target=push, args=(k, text + (" " + note if note else ""), cfg, s.get("soc")),
                                  daemon=True)
            th.start()
        button = offer_cancel(text, o["countdown"]) if k == "shutdown-warn" else None
        alert(k, o["alert"], _say(o), o["volume_floor"], 1 if k == "poweroff" else o["beeps"], text=text, voice=o["voice"],
              note=note, notify=button is None, spoken=[said] if said != k else None)
        return th

    last = {"s": None}

    def check_cancel():
        if not take_cancel():
            return
        got = guard.hold_off(time.monotonic())
        log_event({"t": time.time(), "event": "cancel", "held": bool(got)})
        if got:
            fire("shutdown-held", last["s"] or {"t": time.time()})
        else:
            print("charge-watch: cancel asked, but no shutdown was under way", flush=True)

    naps = SleepNote()

    def handle(s):
        last["s"] = s
        check_cancel()
        nap = naps.step(s)
        if nap:
            log_event(nap)
            print(f"charge-watch: was asleep {nap['minutes']} min; battery {nap['soc_before']} -> {nap['soc_after']} %"
                  f"{' (on the charger)' if nap['plugged_before'] else ''}", flush=True)
        act = rules.step(s)
        write_state({"t": time.time(), "active": act, "say": {k: rules.say(k) for k in act}, "plugged": bool(plugged(s))})
        for ev in rules.take_events():
            log_event(ev)
            if ev["event"] == "early-sign":
                print(f"charge-watch: early sign from the charge daemon: {ev['line']}", flush=True)
        for k in ann.step(s["t"], act, plugged(s), charging_now(s), s.get("soc"), rules.src_t) + guard.step(s, time.monotonic()):
            th = fire(k, s)
            if k == "poweroff":
                if th:
                    th.join(15)          # let the phone hear about it before the network goes
                c = power_off()
                log_event({"t": time.time(), "event": "poweroff", "command": c and " ".join(c)})
                if not c:
                    _warn("could not power off (no command worked); will warn and retry")
                    guard.failed(time.monotonic())
                    fire("poweroff-failed", s)

    if not use_daemon:
        while True:
            handle(read_sysfs(a.sysfs))
            end = time.monotonic() + a.every
            while time.monotonic() < end:
                time.sleep(min(2.0, max(0.0, end - time.monotonic())))
                check_cancel()
    jf, bp = JournalFollower(), BlockParser()
    last_block, last_poll, silent = time.time(), 0.0, False
    try:
        while True:
            check_cancel()
            done = []
            for t, line in jf.lines(timeout=5):
                if TCPM_LINE.search(line):
                    rules.port.feed(t, line)
                    continue
                s = bp.feed(t, line)
                if s:
                    done.append(s)
            s = bp.stale(time.time())
            if s:
                done.append(s)
            for s in done:
                if "usb_online" in s:
                    last_block = time.time()
                    if silent:
                        print("charge-watch: the charge daemon is logging again", flush=True); silent = False
                handle(merge_sysfs(s, read_sysfs(a.sysfs)))
            if time.time() - last_block > DAEMON_SILENT and time.time() - last_poll >= a.every:
                if not silent:
                    print("charge-watch: the charge daemon went quiet; polling sysfs", flush=True); silent = True
                last_poll = time.time()
                handle(read_sysfs(a.sysfs))
    finally:
        jf.close()


def cmd_report(a):
    run_report(root=a.root, guided=not a.quick, sleep_test=True if a.sleep_test else (False if a.quick else None),
               charger=a.charger, out_dir=a.out)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="charge-watch", description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n", 2)[2])
    sub = p.add_subparsers(dest="cmd", required=True)

    def rule_args(sp):
        sp.add_argument("--drop", type=int, help=f"battery points lost while plugged in (default {DEFAULTS['drop']})")
        sp.add_argument("--window", type=int, help=f"seconds the drop is measured over (default {DEFAULTS['window']})")
        sp.add_argument("--hold", type=int, help=f"seconds a stuck/no-input state must last (default {DEFAULTS['hold']})")
        sp.add_argument("--repeat", type=int, help=f"seconds between repeated warnings (default {DEFAULTS['repeat']})")
        sp.add_argument("--repeat-low", type=int, help=f"the same at {DEFAULTS['low']} %% or below "
                                                       f"(default {DEFAULTS['repeat_low']})")
        sp.add_argument("--shutdown-at", type=int, metavar="PCT",
                        help="power off at this battery %% or below when not charging (default off; 5 is a reasonable start)")
        sp.add_argument("--countdown", type=int, help=f"seconds of warning before that power-off "
                                                      f"(default {DEFAULTS['countdown']})")
        sp.add_argument("--startup-grace", type=int, metavar="S",
                        help=f"no auto-shutdown in the first S seconds after boot (default {DEFAULTS['startup_grace']}; "
                             "replay: none unless given)")
        sp.add_argument("--shutdown-hold", type=int, help=f"seconds low and not charging before the warning "
                                                          f"(default {DEFAULTS['shutdown_hold']})")

    def alert_args(sp):
        sp.add_argument("--alert", choices=["auto", "chime", "speech", "print"])
        sp.add_argument("--say-cmd", help="your own speech command, given the text as its last argument (e.g. a Piper wrapper)")
        sp.add_argument("--voice", choices=VOICE_MODES, help="auto: the voice clips, else a text-to-speech engine that "
                                                              "works (default); tts: skip the clips; off: no speech")
        sp.add_argument("--volume-floor", type=float, metavar="0-1",
                        help=f"raise the volume to at least this for an alarm (default {DEFAULTS['volume_floor']}; 0 = never)")
        sp.add_argument("--beeps", type=int, help=f"alarm repeats per warning (default {DEFAULTS['beeps']})")
        sp.add_argument("--config", help=f"settings file (default {CONFIG})")

    r = sub.add_parser("run"); rule_args(r); alert_args(r)
    r.add_argument("--sysfs-only", action="store_true"); r.add_argument("--every", type=int, default=20)
    r.add_argument("--sysfs", default="/sys/class/power_supply")
    r.add_argument("--push-repeat", type=int, help=f"seconds between repeated pushes (default {DEFAULTS['push_repeat']})")
    s = sub.add_parser("status"); s.add_argument("--json", action="store_true"); s.add_argument("--sysfs", default="/sys/class/power_supply")
    s.add_argument("--config", help=f"settings file (default {CONFIG})")
    rp = sub.add_parser("replay"); rp.add_argument("file"); rp.add_argument("--json", action="store_true"); rule_args(rp)
    ta = sub.add_parser("test-alert"); alert_args(ta)
    ta.add_argument("--push", action="store_true", help="also send a test push to the services in the config")
    ts = sub.add_parser("test-shutdown"); alert_args(ts)
    ts.add_argument("--shutdown-at", type=int, help=argparse.SUPPRESS); ts.add_argument("--countdown", type=int, help=argparse.SUPPRESS)
    sub.add_parser("cancel", help="cancel a shutdown countdown under way (the running service picks it up)")
    rep = sub.add_parser("report", help="a guided check that writes one text file to read, then share if you want",
                         description="Writes a plain-text charging report: what the headset sees as you unplug and plug "
                                     "the charger, optionally whether it charges while asleep, a result in plain "
                                     "words, and a paragraph for Valve support. Nothing is sent anywhere.")
    rep.add_argument("--quick", action="store_true", help="no questions: just record what it sees now")
    rep.add_argument("--sleep-test", action="store_true", help="include the sleep test without asking")
    rep.add_argument("--charger", help="the charger and cable, e.g. 'Anker 65 W, Valve cable'")
    rep.add_argument("--out", help="folder for the report (default: your home folder)")
    rep.add_argument("--root", default="/", help=argparse.SUPPRESS)
    co = sub.add_parser("collect", help="save the raw charging logs and state to one .tar.gz, for SteamOS #2879",
                        description="Saves the deckard_charge_daemon and typec-logger-wrapper.sh journal lines, the "
                                    "kernel's USB-C/charger lines, the PD capabilities (PPS included), the sysfs state "
                                    "and the SteamOS version to one scrubbed .tar.gz. Nothing is sent anywhere.")
    co.add_argument("--minutes", type=int, help=f"window length, exactly (default: the last {COLLECT_MIN} min, and back "
                    f"to when the charger was plugged in, at most {COLLECT_REACH} min)")
    co.add_argument("--last", action="store_true", help="the window around charge-watch's last not-charging warning "
                                                        "instead (that many minutes either side)")
    co.add_argument("--out", help="folder for the archive (default: your home folder)")
    co.add_argument("--root", default="/", help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    return {"run": cmd_run, "report": cmd_report, "collect": cmd_collect, "status": cmd_status, "replay": cmd_replay, "test-alert": cmd_test_alert,
            "test-shutdown": cmd_test_shutdown, "cancel": cmd_cancel}[a.cmd](a)


def _term(signum, frame):
    raise SystemExit(128 + signum)   # unwinds through Loud.__exit__, so the volume is put back


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGHUP, _term)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
