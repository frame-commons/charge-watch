# charge-watch

**An alarm and a diagnostic for the Steam Frame charging bug. It does not fix the bug.** While the headset is on and
awake, it warns you loudly when it is plugged in but not actually charging, and says why. It also bundles the
charging logs for a bug report.

Some Frames get stuck in a charger state where they take little or no power from the wall
([SteamOS #2879](https://github.com/ValveSoftware/SteamOS/issues/2879), "QPH2"). The headset then drains while
plugged in, and several have died on their chargers. Steam shows a small yellow "!" on the battery icon, which is
easy to miss inside a game. charge-watch sounds an alarm instead, says what's wrong, and repeats it until the headset
is charging again. It can also push the warning to your phone. Only a fix from Valve, or a repair, cures the bug;
what charge-watch buys you is the chance to notice in time to unplug and use a charger that works.

**What it cannot see:**
- **A headset that is asleep or powered off.** Charging is then up to the firmware, and nothing on the headset can
  watch it. #2879 has units that died in exactly those states.
- **A port that sees nothing at all.** If the charger never brings up a voltage, charge-watch can still warn
  (**no-power**, below) as long as the USB-C port notices the cable. If the port doesn't notice the cable either,
  the headset looks unplugged, and it stays quiet.
- **A battery that is already nearly empty.** A warning at that point may come too late. Plug in well before the
  battery is low.

The optional auto-shutdown at a low battery level is a last resort, not protection: a Frame that runs completely flat
may never charge again, and units left powered off on a stuck charger have drained too (#2879).

> **Status: early, and looking for testers.** It has now met the bug on a real headset: ours, on 2026-12-29. The
> alarm came 67 seconds after the input fell to 0 A, and it was right. **It could not help beyond that: nothing we
> tried brought charging back.** See [What happened on our unit](#what-happened-on-our-unit). Its auto-shutdown has
> never powered off a real headset, and whether the notification shows inside VR is untested; the alarm is the part to
> rely on. See [Testing it](#testing-it-please) for what to report.

## What happened on our unit

Our headset had died of this bug once and come back from repair. It then charged normally. On 2026-12-29 it was
plugged into a charger, took power for two seconds, and in every test since has taken none. The charger and the headset
still agree on 15 V 3 A; the current stays at 0 A.

**None of these brought charging back:** reseating the cable, several other chargers, **plain 5 V chargers**,
powering off, taking off the head strap and accessories, re-arming the charger chip from software, a SteamOS beta, a factory
reset. Some owners report that a plain 5 V source got theirs going again, so charge-watch names it as something to
try. It is not a cure, and it did nothing for ours.

If it happens to you: copy off what you need while there is battery left, run `charge-watch collect`, unplug the
headset, power it off, and contact Steam Support.

This is one headset. The log lines and rules here fit it and the logs posted on #2879; yours may differ.

## Install (on the headset, in desktop mode or over ssh)

```sh
git clone https://github.com/frame-commons/charge-watch
cd charge-watch
./install.sh                         # copies one script to ~/.local/bin and starts a systemd user service
~/.local/bin/charge-watch status     # what the charger and battery say right now, and the verdict
~/.local/bin/charge-watch test-alert # hear the warning once (it is loud on purpose)
```

Everything lives in your home directory: no root, nothing changed in SteamOS, and it survives OS updates.
Remove it with `./install.sh --remove`. To update: `git pull && ./install.sh`.

## Find out what your headset is doing: `charge-watch report`

Not every charging problem is the #2879 bug. Some Frames don't see the charger at all while they're on; some only
get 5 V; some charge only while asleep. `report` walks you through a short test and writes one plain-text file
that says which case yours is:

```sh
./charge_watch.py report                # about 2 minutes: unplug, plug back in, it watches what changes
./charge_watch.py report --sleep-test   # adds a sleep test (20 minutes or more): does it charge while asleep?
```

The file has:
- **A result in plain words**, and what to try next. All the patterns, and how many reports showed each one, are
  in [REPORTS.md](REPORTS.md).
- **A paragraph for Valve support**, ready to paste into a ticket.
- **What it saw** at each step: whether the headset sees a charger, what voltage it agreed with the charger, the
  battery current, and every charging value the system exposes before and after.
- **The charge daemon's log lines, in order with the USB-C negotiation lines** (`typec-logger-wrapper.sh`: what
  the charger offered, what the headset asked for, VBUS and the cable state) from this boot, plus the kernel's
  USB-C/charger lines. The negotiation lines are only recorded, not used for the result yet: we have no logs from a
  failing unit to say what they look like then.
- **Charger faults latched at start-up**: what the charger chip had latched when the kernel started, for up to the last
  20 boots that logged it, and how many boots showed each fault. Boots are numbered, not dated. Shown as data, never
  used for the result: a headset that charges normally logs `input missing poller` and `CFLY hard fault` too. If this
  start-up latched `CFLY hard fault` or `soft start not done`, the report and `charge-watch status` name it, with the
  same caveat: ours latched both at earlier start-ups and still charged. Older kernels do not log these lines, and the
  report says so.

It runs no AI and sends nothing anywhere. To share it, open a
[charging report](https://github.com/frame-commons/charge-watch/issues/new?template=charging-report.yml) and drag
the file in, or attach it to your Valve ticket. Each shared report adds a row to [REPORTS.md](REPORTS.md):
its pattern, SteamOS build, charger, and sleep result, nothing else.

**What the file gives away.** Before anything is written, these are removed, and a marker stands where each one
was, so you can see that something was there:

| Removed | Marker |
|---|---|
| Serial numbers (`serial: …`, `SerialNumber=…`, `S/N: …`) | `<serial>` |
| The hostname, in any letter case, and the headset's display name | `<host>` |
| Your user name; your full name as the system has it | `<user>`, `<name>` |
| Your home folder; other accounts' home folders; the names of SD cards and drives | `~`, `/home/<user>`, `<volume>` |
| MAC and Bluetooth addresses | `<mac>` |
| IPv4 and IPv6 addresses | `<ip>` |
| E-mail addresses, Wi-Fi names, UUIDs | `<email>`, `<ssid>`, `<uuid>` |
| Any run of 12 or more hex digits (a machine id, an address written without colons) | `<id>` |

System files whose name says they hold an identifier (`serial_number` and the like) are never read: the report
shows the name with `<removed: an identifier, not read>`. Other devices' batteries (a controller, a keyboard) and
kernel lines about them, Wi-Fi or Bluetooth are left out, and the report says how many. Your typed answer about the
charger goes through the same scrub, and so does the row it becomes in REPORTS.md.

It cannot know every private word. A name you type, or one that a charger or a program wrote into a log without
any of the shapes above, stays. Times are in UTC, so the file shows when you tested, not where you are. **Read the
file before you share it.** Everything the report reads, what stays on purpose and what the scrub cannot catch:
[docs/report-privacy.md](docs/report-privacy.md). `tests/test_report_privacy.py` runs every log fixture, and a fake
headset with an identifier planted in each place the report reads, through `report` and `collect`, and fails if
one comes out.

While the service runs, it also notes each time the headset was asleep and what the battery did meanwhile (in
`events.jsonl`, which the report includes).

## Reporting to SteamOS #2879: `charge-watch collect`

On [#2879](https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7174921489) a commenter (not from Valve) asked for the
`typec-logger-wrapper.sh` and `deckard_charge_daemon` logs for a couple of minutes around plugging in the charger,
and whether the charger offers USB PD PPS and at what voltages. `collect` saves exactly that, with no questions:

```
charge-watch collect                 # from when the charger was plugged in: do that, wait 2-3 minutes, then run it
charge-watch collect --last          # 5 minutes either side of charge-watch's last not-charging warning, or more
charge-watch collect --minutes 10    # exactly this long
```

Without `--minutes` it takes the last 5 minutes and, where that is earlier, goes back to the plug-in that went wrong:
through reseats and charger swaps less than 10 minutes apart to the first of them, at most 60 minutes. The archive's
`README.txt` says which window it took.

It prints the path of one `~/charge-watch-logs-<UTC time>.tar.gz` holding: `journal.txt` (the charge daemon and the
USB-C/PD negotiation log, interleaved in time order), `kernel.txt` (the kernel's USB-C and charger lines),
`boot-faults.txt` (charger faults latched at start-up, last 20 boots that have them, numbered, not dated),
`pd.txt` (every PD capability the charger offers, PPS ranges included, and the agreed contract), `sysfs.txt`
(power_supply, typec, usb_power_delivery, `/run/deckardcharger`), `system.txt` (SteamOS version, build, kernel) and
`events.txt` (charge-watch's own warnings in the window). It is scrubbed exactly like a report
([what that removes](#find-out-what-your-headset-is-doing-charge-watch-report)) and sends nothing. Read it, then
attach it to #2879 or your Valve ticket, with your charger's make and model. `pd.txt` and `sysfs.txt` are the state when you run it, so keep
the charger plugged in until then.

To have one made automatically when a not-charging warning fires (at most once an hour), set
`"collect_on_alert": true` in `config.json`. It is off by default because each one is a new file in your home folder.

Run on our own headset on 2026-12-15: the archive held the charge daemon's, the USB-C logger's and the kernel's
lines, with the user and host names removed. It is also tested on fixture logs and fake sysfs trees, and the log
names come from logs posted on #2879. If the archive comes out empty or wrong on your headset, please open an issue.

## Settings

The installer writes `~/.config/charge-watch/config.json`. Edit it, then `systemctl --user restart charge-watch`.

```json
{
  "shutdown_at": 5,
  "startup_grace": 300,
  "volume_floor": 0.8,
  "beeps": 3,
  "repeat": 60,
  "push": { "ntfy": "https://ntfy.sh/pick-a-long-random-topic-name" }
}
```

**Auto-shutdown** (`shutdown_at`, off by default; `0` = off, otherwise 1-30). When the battery is at or below that %
and not charging (plugged in or not) for a minute of real time, it warns, counts down 60 s (`countdown`), and powers
off. Every source has to agree it isn't charging (the gauge current both ways, and the battery status), so any doubt
means no shutdown. Charging that lasts 30 s during the countdown cancels it; a flicker doesn't. If the headset sleeps
in between, it starts over when it wakes, and never powers off straight from waking. If the power-off fails, it says
so out loud and tries again.

It never powers off in the first `startup_grace` seconds after boot (default 300; awake time, so sleep doesn't count;
`0` = no grace, at most 3600), so a headset switched on at a low battery gives you time to plug in. **To cancel a
countdown:** press **Cancel shutdown** on the warning notification, where your desktop shows one with buttons, or run
`charge-watch cancel` (in a terminal, or over ssh). It says "Shutdown cancelled" and stays off until the battery charges
for 30 s, climbs back above `shutdown_at`, or the headset sleeps; then it is armed again. Whether the notification and
its button show inside VR is untested; `charge-watch cancel` always works. It uses SteamOS's own power-off helper
(`steamos-poweroff-now`, then `systemctl poweroff`), so it needs no root. Both work as the normal user on a Frame
from a terminal; that they also work from the background service is what tester step 4 checks. **Why:** #2879 has several units that ran to 0 % and never charged
again, even on a good charger. 5 % is a guess, not a measured margin.

**Shutting down does not make it safe.** It is a last resort for when nobody hears the warnings. #2879 has units
that were left **powered off on a charger** at 10-15 % in the stuck state and drained overnight to a unit that never
came back. Powered off, the battery keeps draining and nothing can warn you. So when it has shut down (or when you
hear any not-charging warning): **unplug it**, then charge it on a *different*, known-good charger or cable and check
the % goes up, or apply the #2879 workaround. Never let it reach 0 %.

**Loudness.** For each alarm it unmutes and raises the volume to at least `volume_floor` (0-1; `0` = leave the volume
alone), plays a high-low alarm `beeps` times, then puts your volume back. Severe warnings repeat every `repeat`
seconds (default 60), and every 30 s once the battery is at 15 % or below.

**Phone push** (optional; leave all empty for none). Any or all of these:

| Service | Setting | Notes |
|---|---|---|
| [ntfy](https://ntfy.sh) | `"ntfy": "https://ntfy.sh/<topic>"` | Free, no account: install the ntfy app and subscribe to the same topic. Anyone who guesses a topic can read it, so make it long and random. Warnings go out at urgent priority. |
| [Pushover](https://pushover.net) | `"pushover_user"`, `"pushover_token"` | Paid app; high priority for warnings. |
| Discord | `"discord": "<webhook url>"` | A channel webhook. |
| Anything else | `"webhook": "<url>"` | JSON POST: `title`, `message`, `kind`, `soc`, `t`. |

A warning is pushed when it starts, then at most every 10 minutes while it lasts (`push_repeat`). The 5 V notice,
"charging again", and the shutdown warning, cancel and power-off are pushed once each. Check it with `charge-watch test-alert --push`.

## What it warns about

| Warning | What it means | What to do |
|---|---|---|
| **stuck** | The charger chip is in QPH2 with no input: `Input OK: 0` with `IMP Trigger: 1` (or `QPH2: 1`) in `status_detailed`, or `QPH(2)` / `QPH2 Entered` / `Entering QPH2` / `Sel: 1->2` with under 0.10 A in the daemon log. Once input fell to ~0 A on entering QPH2, it stays **stuck** after `QPH2 Timeout, Exiting` while no input comes back (the AICL reruns that never finish), until current returns or you unplug. This is the #2879 bug. | Reseat the cable or switch chargers, once; then see [When reseating does not help](#when-reseating-does-not-help). #2879 also has a workaround (a drop-in that disables QPH2); read the thread first. Don't leave it on that charger, on or off. |
| **no-input** | Plugged in, but under 0.05 A comes in, or the charger chip refuses the input (`Input OK: 0` without QPH2). #2879 reports this with some power banks, and on stuck units that show `QPH(1) - Sel: AICL`. | Try a wall charger, or another cable. |
| **no-power** | A charger is connected but no power reaches the headset at all: the USB-C port saw a charger on its CC line (the kernel's USB-C log, which SteamOS writes as `typec-logger-wrapper.sh`, reached `SNK_DEBOUNCED`) and the voltage never came, for a whole minute. Every other reading then says unplugged. On our own headset, in 41 plug-ins, the voltage always came within a millisecond and this never fired. It has not yet met a real dead port, and it needs the journal (not `--sysfs-only`). Said with the **no-input** clip. | Reseat the cable, try another charger and another cable. If none works, contact Steam Support. |
| ↳ *likely: input stuck at 50 mA* | Not a separate warning: a written note on **no-input** (status, notification, push, report), never spoken. Shown when `pm8550b-charger/aicl_state` reads `66560` while that charger's `online` reads `0` and a cable or bank is attached; that signature alone raises **no-input**. One tester's report on a power bank ([#2879](https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7223902695)), not confirmed on other units or on our own headset, so it is worded as a likely match. Where the attribute is missing or unreadable the check is skipped. | That comment has a possible workaround: it needs Developer Mode, sudo and an unsigned kernel module. charge-watch does not run or include it; read the thread first. Meanwhile try a wall charger and another cable. |
| **hot** | Power is coming in, but the charger has paused charging because the battery is hot: the fuel gauge (sysfs, or `FG` in the beta daemon's `BAT TEMP` line) at 42 °C or over, the `Hot:` flag in its `CHG TEMP` line, or, where the daemon logs no readings, its `Too warm for full charging …` line (matched loosely) within the last 10 minutes. Not a fault and not the QPH2 bug. A hot battery with **no** input is not this: heat pauses charging, it does not cut the power coming in, so that stays **stuck** / **no-input** with a written note that the battery is hot too. | Let it cool: take it off your face and out of the sun, give it a break from heavy games. |
| **cant-keep-up** | Current is coming in, but the battery gauge shows it losing charge anyway. Said at the second reading in a row (about 20 to 40 s), at any battery level below 95 %. | Use a stronger charger (PD, 9 V or more) or a better cable. |
| **discharge** | The battery gauge shows it losing charge while plugged in, cause unknown. | Reseat, then switch chargers. |
| **draining** | Backstop: the battery % itself fell 2 points within 10 minutes while plugged in. Once the battery charges again, only a drop since then counts. | Same. |
| **sourcing** | Not an alarm: a calm note, once per attach. The headset is powering what is plugged in (the USB-C port took the source role), not charging from it. Normal for an accessory; a display adapter gets no note at all. A power bank can end up this way round too: ours drained into one for five minutes while it looked plugged in. No spoken clip yet. | For an accessory, nothing. For a charger or power bank: unplug it, plug it in again, try another port or cable. |
| **slow** | The charger only offers 5 V. Said once per plug-in; the headset may still charge, just slowly. | Fine when idle; use a PD charger when playing. |

### When reseating does not help

charge-watch remembers across replugs that no power came in. Once you have reconnected the cable or changed chargers and
the input is still at about 0 A, it stops saying "reseat" and gives the next step:

1. **Try a plain 5 V source**: a computer's USB-A port, or a basic charger. Some owners report that it helps. It is
   not a cure, and it did not help on our unit.
2. **Once a 5 V source has been tried too:** unplug the headset, power it off to save the battery, and contact Steam
   Support.

Real input for 30 seconds, or half an hour with nothing plugged in, starts it over. These two lines have no voice clip yet, and
no other clip stands in for them, since all of those say "reseat": you hear the alarm, and the notification and
the push carry the words (a text-to-speech engine says them where one works).

**Time left.** Where it can tell, a warning adds in writing "About 45 minutes to empty at this rate": the fuel gauge's charge
divided by the current averaged over the last 3 minutes, rounded down. With too few readings, a load that jumps about or
sensors that disagree, it says nothing. The headset may turn itself off before that.

**Two battery thermometers.** The fuel gauge has one (`FG`), and the charger chip reads another (`PMIC`, its battery
thermistor input). At rest they agree within a degree or so. Under load the chip's reading jumps: on ours, 5 °C over the
gauge on average at 2 A and more out of the battery, 10 at most, and it falls back with the load. Where each sensor sits is not
documented, so we can't say which is nearer the cells. The chip's own `Hot` flag stayed 0 with its reading at 48 °C,
so charge-watch goes by the gauge, and by that flag, and shows both readings when they are 3 °C or more apart.

Not a fault: a full or charge-limited battery takes almost no current. While the charger chip reads `Input OK: 1` and `CV: 1` (holding the battery at its target voltage), low input current alone raises neither **stuck** nor **no-input**; the battery-gauge warnings still apply. A healthy unit on Valve's 45 W charger logs `QPH2 AICL Timeout`, `QPH2 Entered` and then `Exiting QPH2 - Low Current and No Load` ([#2879](https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-6993898843)); the exit line cancels the entry.

Tested on real #2879 logs (`tests/real_logs.py`), among them one headset on two Ugreen power banks that agree the same 15 V / 3 A PPS contract ([GallsVital](https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7145196219)): the 100 W bank, whose input drops to 0 A on entering QPH2, warns **stuck**; the 165 W bank, which keeps charging in QPH2, stays quiet.

Severe warnings repeat every minute (every 30 s at 15 % or below) until fixed. You hear "Charging again" when a
warning clears and the battery gauge shows it charging.

**No warning fires** at 95 % or above. A battery holding steady, at a charge limit for example, is not losing
charge, so it stays quiet too. (A hot battery used to silence every warning; it no longer does, since a real input
failure on a warm headset went unsaid: heat now has its own warning, **hot**.)
Every warning has to last 60–120 s first, so a single replug doesn't set it off. A short unplug (45 s or less: a
reseat, a charger swap, the ~30 s USB blackout after a QPH2 dropout) keeps the timers running, so reseating into
charger after charger that does not charge either still gets a warning.

**Early signs.** The daemon lines that come before the input collapses (`Write … to /sys/…power_supply… failed`,
`QPH2 dropout`, `Exiting QPH2 - USB Voltage Drop`) are logged as events and, when **stuck** or **no-input** follows in
the same plug-in, named in a written note. They raise no warning on their own: in one #2879 log the headset charged
normally for four minutes after them before its input fell to 0 A.

Tested also on a sequence from real-world logs shared on SteamOS #2879 (a warm headset over five boots, reproduced on
synthetic blocks in `tests/test_charge_watch.py`, class `Heat`): every boot warns **stuck**, none says **hot**.

**It is blind while the headset sleeps or is off**, and so is the auto-shutdown. Charging is then handled by firmware, and nothing on the
headset can watch it. #2879 has units that died in exactly those states. Don't leave a headset asleep on a charger
you don't trust.

## How it reads the charger

Best source first:

1. **The charge daemon's status block**, which `deckard_charge_daemon` writes to the system journal every ~20 s.
   The lines can come in any order; these values are made up:
   ```
   ---- Current State ----
   USB(1) - V: 15.0, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: C PD [PD_PPS]
   CHG(1) - V:  7.6, Flt:  8.8;  Cur:  1.10, Lim:  1.0;  Stat: Not charging
   FG INT - V: 7.600;            Cur: -1.20;             SOC:  42 %
   QPH(2) - Sel: 2; Load: 0xE
   ```
   If the daemon goes quiet for 90 s, charge-watch falls back to reading sysfs every 20 s until it comes back.
2. **sysfs and the daemon's state files.** These cover:
   - the battery **fuel gauge** (`status`, `current_now`, `temp`);
   - the charger chip's `status_detailed`;
   - whether a USB-C source is online;
   - `/run/deckardcharger/typec_contract` for the offered voltage.

   The charger chip's own status is not reliable while it is stuck, so charge-watch trusts the fuel gauge.

## Commands

```
charge-watch run [--alert auto|chime|speech|print] [--shutdown-at PCT]   what the service runs
charge-watch status [--json]                     one reading, the verdict (exit 1 = a warning) and your settings
                                                 (while the service runs, its verdict: the one you hear)
charge-watch replay FILE [--json] [--shutdown-at PCT]   run the rules over a saved journal
charge-watch test-alert [--push]                 play the warning once (and send a test push)
charge-watch test-shutdown                       play the shutdown warning; shows the power-off command, runs nothing
charge-watch cancel                              cancel a shutdown countdown under way
charge-watch report [--sleep-test] [--quick]     the guided check: one text file with a result and a Valve paragraph
charge-watch collect [--last] [--minutes N]      the raw logs, PD capabilities and sysfs state, one .tar.gz for #2879
```

Command-line options override `config.json`; `charge-watch run --help` lists them all (the rule timings `--hold`,
`--drop` and `--window` are command-line only). A bad value in `config.json` is reported in the service log and
replaced by its default, so a typo can't stop the watcher.

`replay` takes `journalctl -t deckard_charge_daemon -o json > charge.json` output, so you can check what
happened before a headset died.

**Sound:**
- **The alarm:** generated by the script (no sound files needed), played through `pw-play`, `paplay` or `aplay`,
  plus a desktop notification.
- **Speech:** after the alarm it says the warning out loud.
  - **The voice clips in `voice/`** come first, and `install.sh` installs them. They are synthetic speech, not a
    recording of anyone: made with the open text-to-speech model
    [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) (Apache-2.0), voice `am_puck`, by `tools/make-voice.py`.
    `voice/SOURCES` lists each clip's sha256.
  - **Rather not use them?** `"voice": "tts"` skips the clips, and `"voice": "off"` turns speech off; the alarm and
    the notification stay. Or record your own: any line as `~/.config/charge-watch/voice/<name>.wav` takes the place
    of the shipped one. The names and words are in `SPOKEN` in `charge_watch.py`: `stuck`, `no-input`,
    `cant-keep-up`, `discharge`, `draining`, `slow`, `ok`, `shutdown-warn`, `shutdown-cancel`, `poweroff`,
    `poweroff-failed`, `test`. To remake the set in another voice on a PC: `pip install kokoro`, then
    `python3 tools/make-voice.py --voice <name>`.
  - Without clips it uses a text-to-speech engine, but only one that really speaks. SteamOS ships `spd-say`, but
    its only working module plays a "speech isn't set up" message instead (issue #1), so it's skipped.
  - `--say-cmd` uses your own speech command.
  - `charge-watch status` shows which one it will use.

## Privacy

Nothing leaves the headset unless you set up phone push. Then each push carries the message text and battery % (a
generic webhook also gets the warning's name and the time), and pushes happen only when charge-watch says something. No telemetry. It writes one local log of its warnings,
`~/.local/state/charge-watch/events.jsonl`, and next to it `state.json`: its current verdict, for `status`.
`charge-watch report` and `charge-watch collect` each write one file in your home folder and send nothing; you decide
whether to share it.

## Testing it, please

Ours has the bug and no longer charges, so it cannot show what a recovery looks like: this needs people with a
headset, one that charges or one that has it. Any of these help; post what you find as an
[issue](https://github.com/frame-commons/charge-watch/issues):

1. **On a charger that works:** `charge-watch status`. Paste the output, along with your `grep BUILD_ID /etc/os-release`
   and charger model. It should say `verdict: ok`, and while the % is rising, `battery +…` should show a **plus** sign.
   Anything else is a false alarm, and that's worth knowing.
2. **The alarm:** `charge-watch test-alert`, once in desktop mode and once inside a game. Did you hear it? Did the
   notification show in VR?
3. **Push:** set one up and run `charge-watch test-alert --push`. Did it arrive?
4. **The power-off path:** `charge-watch test-shutdown`. Which command does it show? For a real test of the service:
   at 25 % or less, set `"shutdown_at": 30` in `config.json`, run `systemctl --user restart charge-watch`, unplug, and
   check it warns within about 2 minutes and powers off 60 s after that. Plugging in during the countdown should
   cancel it. Set it back to 5 afterwards.
5. **If your unit has the bug:** did it warn, and was the warning right? Attach
   `journalctl --user -u charge-watch` and `~/.local/state/charge-watch/events.jsonl`, and the charger's side of
   the story: `charge-watch report --quick` gathers it (scrubbed), or by hand

   ```sh
   journalctl -b | grep 'typec-logger-wrapper.sh\|deckard_charge_daemon'
   ```

   Include the lines from a minute before to a minute after the warning, or around the `Entering QPH2` /
   `QPH2 Entered` line. The `deckard_charge_daemon` lines alone miss most of it: `typec-logger-wrapper.sh` logs the
   USB-C power negotiation (thanks to brandond on #2879). Both `journalctl` commands in this step print your
   hostname on every line, and nothing scrubs what you copy by hand; swap it out before posting.
6. **If your unit won't charge, whatever the cause:** run `charge-watch report --sleep-test` and share the file as a
   [charging report](https://github.com/frame-commons/charge-watch/issues/new?template=charging-report.yml). Each
   one makes the patterns table better for the next person.
7. **If you have a USB-C power meter that logs to a computer:** record a full charge with the meter and
   charge-watch side by side, and see where they disagree. The recipe is new and has not run on a real meter yet:
   [REPORTS.md, "Measured with a meter"](REPORTS.md#measured-with-a-meter).

## Other tools, and how this one differs

Another tool already warns when the headset stops charging. Use whichever fits:
- **[cuff](https://github.com/Brobert-in-aus/cuff)** (MIT): a wrist panel with a charging alert (buzz, chime or
  glow), plus time, batteries and quick actions.

charge-watch is narrower:
- **It tells you why** it isn't charging: a stuck QPH2 charger, no input, a charger too weak for the load, or
  5 V only. The fix is different in each case.
- **`replay`** reads a saved journal after the fact.
- **It's small enough to build on.** `charge-watch status --json` gives a verdict any overlay can show.

**Credits:** the field names and states come from the reports in SteamOS #2879, especially IvoryKir's. The
layout (stdlib Python, a user service) follows cympfh's
[frame-vitals-osc](https://github.com/cympfh/frame-vitals-osc).

MIT licence ([LICENSE](LICENSE)). Part of [frame-commons](https://github.com/frame-commons).

Made with help from Claude.
