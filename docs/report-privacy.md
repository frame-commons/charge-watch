# What a charge-watch report shares

`charge-watch report` writes one text file and `charge-watch collect` writes one archive. Both stay on the headset
until you share them. This page lists everything that goes into them, what is removed first, what stays on
purpose, and what the removal cannot catch. It also records the check behind those claims.

The short version: the files hold charging values, charging log lines and your answer about the charger. Things
shaped like identifiers are replaced by markers. A private word with no such shape is not caught, so read the file
before you share it.

## Everything that reaches the file

| Part of the report | Read from | What it holds | How it is treated |
|---|---|---|---|
| Header | the clock | the date and time of the test, to the minute, in UTC | as is |
| Result, "What it saw", sleep test | computed | yes/no and numbers: volts, amps, battery %, mAh, minutes; two charger fault names if this start-up latched them | numbers and fixed words only |
| For Valve support | computed, plus your charger answer | SteamOS name and build, your charger text, the voltages the charger offers | charger text is scrubbed |
| System | `/etc/os-release`, the kernel release | SteamOS name, version, build; kernel version. The same on every headset with that build. The hostname is not read | as is |
| Charger and cable | what you typed, or `--charger` | free text | scrubbed |
| Charge daemon and USB-C negotiation log | the journal, this boot, senders `deckard_charge_daemon` and `typec-logger-wrapper.sh` only, last 400 lines | time (UTC), sender, message. No other journal field: the journal's hostname, machine id and boot id fields are never copied | each message is scrubbed |
| Kernel log | the kernel's journal lines, this boot, only lines with a USB-C, PD, charger or battery word, last 150 | time (UTC), message | scrubbed; lines about another device, Wi-Fi or Bluetooth are left out and counted |
| Charger faults latched at start-up | the kernel's journal lines, any boot still held, only the charger's `PON … LT` status lines, last 20 boots that have them | register values and flag names, and a count per flag. Boots are numbered: no date, time or boot id | scrubbed |
| charge-watch's own events | `~/.local/state/charge-watch/events.jsonl`, last 50 lines | what charge-watch wrote itself: its warnings with the numbers at that moment, sleeps, start-ups (the names of the push services set up, never their addresses or keys) | each line is scrubbed |
| Values | `/sys/class/power_supply`, `/sys/class/typec`, `/sys/class/usb_power_delivery`, `/run/deckardcharger`, and the charger's ADC channels under `/sys/bus/iio/devices` | every readable file, up to 4096 characters each: path and value | paths and values are scrubbed; identifier files are not read; other devices' batteries are left out and counted |
| Summary line | computed | pattern, build, version, your charger text (scrubbed), offered voltages, sleep numbers. This line is all that goes into [REPORTS.md](../REPORTS.md) | as above |

The file's name carries the UTC time. A `collect` archive holds the same sources in separate files for a time
window you choose, through the same scrub, and its archive entries carry no user or group name.

Nothing else is read. In particular: no Wi-Fi or Bluetooth state, no USB device list, no account or Steam data, no
file from your home folder other than charge-watch's own events.

## What is removed

Each removal leaves a marker, so a reader sees that something was there.

| What | Shape it is recognised by | Marker |
|---|---|---|
| Serial numbers | `serial: X`, `SerialNumber=X`, `serial no X`, `S/N: X`, `sn=X`; `serial X` when X mixes letters and digits | `<serial>` |
| The hostname | the kernel's hostname, `/etc/hostname` and the display name in `/etc/machine-info`, in any letter case | `<host>` |
| Your user name | the account running the report, as a whole word | `<user>` |
| Your full name | the account's name field, if set | `<name>` |
| Home folders | yours becomes `~`; any other `/home/…`, `/var/home/…`, `/Users/…` loses the account name | `~`, `/home/<user>` |
| SD cards and drives | `/run/media/account/label` | `/run/media/<user>/<volume>` |
| MAC and Bluetooth addresses | six pairs of hex digits joined by `:`, `-` or `_`; three groups of four joined by `.` | `<mac>` |
| IP addresses | IPv4; IPv6, whole or shortened with `::` | `<ip>` |
| E-mail addresses | `name@domain.tld` | `<email>` |
| Wi-Fi names | the word after `ssid` or `bssid`, quoted or not | `<ssid>` |
| UUIDs | 8-4-4-4-12 hex digits | `<uuid>` |
| Long ids | 12 or more hex digits in a row with a letter among them: a machine id, an address written without colons | `<id>` |

## What is left out whole

- **Identifier files.** A file whose name contains `serial`, `uuid`, `guid`, `unique`, `barcode` or `imei`, or has
  `sn`, `uid`, `mac`, `addr` or `address` as a part of it, is never opened. The report lists its name with
  `<removed: an identifier, not read>`. `uevent` files (they repeat the serial number) are skipped.
- **Other devices' batteries.** A controller, keyboard or mouse shows up next to the headset's own battery, often
  named after its serial number or Bluetooth address and carrying the name you gave it. Any power supply that
  marks itself as a peripheral, or whose name says so, is left out. One line says how many.
- **Kernel lines about other devices or radios.** A kernel line can match a charging word and still be about a
  controller's battery, a Bluetooth device or a Wi-Fi network. Those are left out, and the last line of the
  section says how many.

## What stays, on purpose

These are not identifiers, but you should know they are in the file:

- **Times, in UTC.** When you ran the test and when each log line was written. UTC does not show your time zone.
- **The unit's condition.** Battery level, capacity, cycle count, temperature, and the manufacture date and model
  name if the gauge reports them. They describe the battery, not you, but two reports from one headset can be told
  to be from the same headset by them.
- **The charger's make.** Its USB vendor and product numbers and what it offers. The same for every charger of
  that model.
- **SteamOS build and kernel version.**
- **Register values written with `0x`**, however long: they are chip state.
- **What you typed about the charger**, after the scrub.

## What the scrub cannot catch

It works on shapes and on the names this system knows. It does not understand text.

- A serial number with no label and no hex shape, in the middle of a log line.
- A name you type, or the name of a person, place or network that a program wrote into one of the two logs,
  when it has none of the shapes above. The kernel-line filter drops the usual sources (Wi-Fi, Bluetooth,
  controllers, keyboards), but a new kind of line could carry one.
- A hostname or user name of one or two letters. They are too short to replace without wrecking the text.
- A file under `/run/deckardcharger` or a charger chip's folder that holds an identifier under a plain name. Its
  value still goes through the scrub, so only an unlabelled, shapeless one would pass.

It also removes too much in places, which costs nothing but a moment's confusion: a stock user name such as
`steamos` turns into `<user>` wherever that word appears in a log, a firmware version written as four numbers
becomes `<ip>`, and a deep USB port path can too.

So: **read the file before you share it**, and delete what you don't want public. To look for the markers and for
anything that still looks like an address:

```sh
grep -n '<[a-z]*>\|left out\|removed' ~/charge-watch-report-*.txt     # what was taken out
grep -n -i 'serial\|@\|/home/' ~/charge-watch-report-*.txt           # worth a second look
```

## The check behind this (2026-11-27)

The report path was read end to end and every source above listed. Then:

1. **Real logs.** Each log excerpt in `tests/real_logs.py` (copied from public posts on SteamOS issue #2879) was
   run through `report` and `collect`. Nothing identifying came out, before or after the changes below, and the
   scrub changes no line of them.
2. **A hostile headset.** A fake headset with an invented identifier planted in every place the report reads
   (`tests/fixtures.py`, `PLANTED`). The scrub as it stood let these through:
   - IPv6 addresses, although the report said IP addresses were removed;
   - MAC addresses written with dots or with no separators, and a machine id;
   - serial numbers written as `S/N: …`, `sn=…` or `serial no …`, and identifier files not called "serial"
     (`battery_sn`, `device_uuid`, `bd_addr`);
   - another account's home folder, and an SD card's name;
   - the hostname in capitals, the headset's display name, the account's full name, an e-mail address;
   - a controller's battery that did not mark itself as a peripheral (the kernel names it after the controller's
     serial number), a Bluetooth keyboard's name, and kernel lines naming them or a Wi-Fi network;
   - the typed charger answer, word for word, in the report and in the summary line that becomes a public table
     row.

   All are fixed where the text is read, and each leaves a marker.
3. **Reports already public.** None. [REPORTS.md](../REPORTS.md) had no rows, no charging report had been filed
   on this repository, and no report file or collect archive had been posted on SteamOS issue #2879. So nothing
   made by the earlier scrub is public.

One smaller thing found on the way: with `collect_on_alert` on, charge-watch wrote the archive's full path, user
name included, into its events file. It now writes `~/…`. The report always scrubbed that line; a raw
`events.jsonl` attached by hand did not.

`tests/test_report_privacy.py` keeps this true. It runs every fixture in `tests/real_logs.py` (new ones are picked
up by name), the synthetic headsets and the hostile headset through both commands, and fails on any planted value
or anything shaped like an identifier. Its patterns are written apart from the scrubber's, so a gap in one is not
hidden by the same gap in the other. What it cannot show is what a real Steam Frame's files hold that nobody has
posted yet: the check has run on posted logs and fake file trees, not on a headset.
