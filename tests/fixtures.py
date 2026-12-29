# SPDX-License-Identifier: MIT
"""Synthetic charge-daemon journals and sysfs trees. Every number here is made up to exercise a rule;
none of it is a recording from a real headset."""
import json, os

D = "deckard_charge_daemon[1000]: "


REAL_ORDER = ("hdr", "usb", "chg", "fg", "qph", "bcl")        # the order SteamOS logs them in (#2879 dumps)
OLD_ORDER = ("hdr", "bcl", "chg", "fg", "qph", "usb")


def block(qph=1, usb_v=15.0, neg_v=15.0, cur=1.5, neg_a=3.0, soc=60, stat="Charging", online=1, fg_cur=0.5,
          order=REAL_ORDER, qph_sel=None):
    lines = {
        "hdr": D + "---- Current State ----",
        "bcl": D + "BCL(1): l0=3600 l1=3600 [00000000 00000000 00000000]",
        "chg": D + f"CHG(1) - V:  8.4, Flt:  8.8;  Cur: {0.8 if stat == 'Charging' else -0.6:5.2f}, Lim:  1.3;  Stat: {stat}",
        "fg": D + f"FG INT - V: 8.100;            Cur: {fg_cur:5.2f};             SOC: {soc:3d} %",
        "qph": D + f"QPH({qph}) - Sel: {qph_sel or qph}; Load: 0xE",
        "usb": D + f"USB({online}) - V: {usb_v:4.1f}, Neg: {neg_v:4.1f};  Cur: {cur:5.2f}, Neg: {neg_a:4.1f};  Type: C PD [PD_PPS]",
    }
    return [lines[k] for k in order]


def journal(blocks, t0=1_800_000_000.0, every=20.0, fmt="journalctl"):
    """blocks: list of kwargs for block(); returns JSON lines like `journalctl -o json` (or {"t","line"})."""
    out = []
    for i, kw in enumerate(blocks):
        t = t0 + i * every
        for j, line in enumerate(block(**kw)):
            if fmt == "journalctl":
                out.append(json.dumps({"__REALTIME_TIMESTAMP": str(int((t + j * 0.001) * 1e6)), "SYSLOG_IDENTIFIER": "deckard_charge_daemon",
                                       "MESSAGE": line.split(": ", 1)[1]}))
            else:
                out.append(json.dumps({"t": t, "line": line}))
    return "\n".join(out) + "\n"


def sysfs(root, soc=50, status="Charging", online=1, volts=15_000_000, bat_ua=500_000, temp_dc=300, detail=None,
          aicl=None):
    """A fake /sys/class/power_supply: a fuel gauge, a charger chip that always claims 'Charging', a USB source.
    aicl=(aicl_state, online) adds a pm8550b-charger with those two files (the #2879 50 mA signature is
    (66560, 0)); None leaves it out, as on kernels without the attribute."""
    for d in ("max1720x_bat_0-00", "pm0000-charger", "tcpm-source-psy-0"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    def w(p, v):
        with open(os.path.join(root, p), "w") as f:
            f.write(f"{v}\n")
    w("max1720x_bat_0-00/type", "Battery"); w("max1720x_bat_0-00/capacity", soc); w("max1720x_bat_0-00/status", status)
    w("max1720x_bat_0-00/current_now", bat_ua); w("max1720x_bat_0-00/temp", temp_dc)
    w("pm0000-charger/type", "Battery"); w("pm0000-charger/status", "Charging"); w("pm0000-charger/capacity", 99)
    det = {"Input OK": 1, "IMP Trigger": 0, "QPH2": 0, "Buck OK": 1, **(detail or {})}
    w("pm0000-charger/status_detailed", "\n".join(f"{k}: {v}" for k, v in det.items()))
    w("tcpm-source-psy-0/type", "USB"); w("tcpm-source-psy-0/online", online); w("tcpm-source-psy-0/voltage_now", volts)
    if aicl is not None:
        os.makedirs(os.path.join(root, "pm8550b-charger"), exist_ok=True)
        w("pm8550b-charger/aicl_state", aicl[0]); w("pm8550b-charger/online", aicl[1])
    return root


def headset(root, soc=50, online=1, partner=True, contract_v=15.0, pdos=((5, 3), (9, 3), (15, 3)), bat_ua=500_000,
            charge_uah=2_000_000, detail=None, serial="ABC123SERIAL", build="20261106.1", aicl=None):
    """A fake root: power_supply (via sysfs()), typec, usb_power_delivery, /run/deckardcharger, /etc/os-release.
    Call again on the same root to change it (unplug, plug in, sleep)."""
    import shutil
    for d in ("sys/class/typec/port0-partner", "sys/class/usb_power_delivery", "run/deckardcharger"):
        shutil.rmtree(os.path.join(root, d), ignore_errors=True)
    ps = os.path.join(root, "sys/class/power_supply")
    sysfs(ps, soc=soc, online=online, volts=int((contract_v or 5) * 1e6) if online else 0, bat_ua=bat_ua,
          detail=detail, aicl=aicl)

    def w(p, v):
        p = os.path.join(root, p)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(f"{v}\n")
    w("sys/class/power_supply/max1720x_bat_0-00/charge_now", charge_uah)
    w("sys/class/power_supply/max1720x_bat_0-00/serial_number", serial)
    w("sys/class/typec/port0/data_role", "[host] device")
    if partner:
        w("sys/class/typec/port0-partner/usb_power_delivery_revision", "3.0")
        for i, (v, a) in enumerate(pdos or (), 1):
            w(f"sys/class/usb_power_delivery/pd0/source-capabilities/{i}:fixed_supply/voltage", f"{int(v * 1000)}mV")
            w(f"sys/class/usb_power_delivery/pd0/source-capabilities/{i}:fixed_supply/maximum_current",
              f"{int(a * 1000)}mA")
    if online and contract_v:
        w("run/deckardcharger/typec_contract", f"Voltage={int(contract_v * 1000)}mV Current=3000mA")
        w("run/deckardcharger/ac_status", "Connected")
    w("etc/os-release", f'NAME="SteamOS"\nPRETTY_NAME="SteamOS"\nVERSION_ID=3.8\nBUILD_ID={build}\n')
    return root


# ---- identifiers planted to prove the report removes them (tests/test_report_privacy.py) ----
# Every value is invented. Each is put where a real headset could carry one; none may reach a report.
PLANTED = {
    "host": "sams-frame",                    # hostname, also in other letter case and as the "pretty" name
    "pretty_host": "Sam's Frame",
    "user": "samantha",
    "full_name": "Samantha Okafor",
    "other_user": "ptrkowal",                    # another account's home folder
    "battery_serial": "ABC123SERIAL",
    "battery_sn": "SN77CANARY01",            # an identifier file not called "serial"
    "controller_serial": "FXA9CANARY02",     # hid-steam names a controller's battery after its serial
    "usb_serial": "USB5CANARY03",
    "mac": "a4:5e:60:c1:d2:e3",
    "mac_dashes": "A4-5E-60-C1-D2-E4",
    "mac_dots": "a45e.60c1.d2e5",
    "mac_bare": "a45e60c1d2e6",
    "ipv4": "203.0.113.20",
    "ipv6": "2001:db8:85a3::8a2e:370:7334",
    "ipv6_link": "fe80::a65e:60ff:fec1:d2e3",
    "uuid": "0f3a9c1e-77aa-4b2c-9d10-5e6f7a8b9c0d",
    "machine_id": "9f86d081884c7d659a2feaa0c55ad015",
    "ssid": "OkaforHome-5G",
    "email": "samantha.okafor@example.org",
    "volume": "SAMS-SDCARD",
    "keyboard": "Samantha's Keyboard",
}


def hostile_headset(root, **kw):
    """headset() plus identifiers in every place the report reads: identifier files under other names, another
    device's battery that does not say it is one, the daemon's run directory, /etc."""
    p = PLANTED
    headset(root, serial=p["battery_serial"], **kw)

    def w(rel, v):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(f"{v}\n")
    bat = "sys/class/power_supply/max1720x_bat_0-00/"
    w(bat + "battery_sn", p["battery_sn"]); w(bat + "device_uuid", p["uuid"]); w(bat + "manufacturer", "Maxim")
    w(bat + "uevent", f"POWER_SUPPLY_SERIAL_NUMBER={p['battery_serial']}")
    w("sys/class/power_supply/pm0000-charger/bd_addr", p["mac_bare"])
    # hid-steam: steam-controller-<serial>-battery. Here without the scope file that would mark it as a peripheral.
    ctl = f"sys/class/power_supply/steam-controller-{p['controller_serial']}-battery/"
    w(ctl + "type", "Battery"); w(ctl + "capacity", 71); w(ctl + "model_name", "Steam Controller")
    kb = f"sys/class/power_supply/hid-{p['mac']}-battery/"
    w(kb + "type", "Battery"); w(kb + "model_name", p["keyboard"]); w(kb + "capacity", 80)
    w("sys/class/typec/port0-partner/identity/id_header", "0x2b890000")
    w("sys/class/typec/port0-partner/identity/product", "0x00550211")
    w("run/deckardcharger/charger_info", f"Serial: {p['usb_serial']} owner={p['user']} log=/home/{p['user']}/charge.log")
    w("run/deckardcharger/pack_serial", p["battery_serial"])
    w("run/deckardcharger/last_host", f"{p['host']} {p['ipv4']} {p['ipv6']} {p['machine_id']}")
    w("etc/hostname", p["host"]); w("etc/machine-id", p["machine_id"])
    w("etc/machine-info", f'PRETTY_HOSTNAME="{p["pretty_host"]}"')
    return root


def hostile_journal():
    """(daemon and USB-C logger entries, kernel entries) as `journalctl -o json` dicts, each carrying planted
    identifiers in a line the report would keep."""
    p, t0 = PLANTED, 1_800_000_000

    def e(i, who, msg):
        d = {"__REALTIME_TIMESTAMP": str((t0 + i) * 1_000_000), "MESSAGE": msg, "_HOSTNAME": p["host"],
             "_MACHINE_ID": p["machine_id"]}
        if who:
            d["SYSLOG_IDENTIFIER"] = who
        return d
    dm, ty = "deckard_charge_daemon", "typec-logger-wrapper.sh"
    daemon = [e(i, who, msg) for i, (who, msg) in enumerate((
        (dm, "---- Current State ----"),
        (dm, "USB(1) - V: 15.1, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: [PD_PPS]"),
        (dm, f"state saved to /home/{p['user']}/.local/state/x by {p['user']} on {p['host']}"),
        (dm, f"also {p['host'].upper()} and {p['pretty_host']}, owner {p['full_name']} <{p['email']}>"),
        (dm, f"other account /home/{p['other_user']}/notes and /var/home/{p['other_user']}/x, card /run/media/"
             f"{p['user']}/{p['volume']}/logs"),
        (dm, f"peer {p['mac']} {p['mac_dashes']} {p['mac_dots']} bdaddr {p['mac_bare']}"),
        (dm, f"net {p['ipv4']} {p['ipv6']} {p['ipv6_link']}%wlan0"),
        (dm, f"ids {p['uuid']} machine {p['machine_id']}"),
        (dm, f"pack serial no {p['battery_serial']}, S/N: {p['battery_sn']}, serial_number {p['usb_serial']}"),
        (ty, f"[ 5457.18] partner SerialNumber: {p['usb_serial']} sn={p['battery_sn']}"),
        (ty, "[ 5457.38]  PDO 3: type 0, 15000 mV, 3000 mA []"),
    ))]
    kernel = [e(100 + i, None, msg) for i, msg in enumerate((
        "tcpm tcpm-source-psy-0: VBUS on",
        "pm8550b-charger: QPH2 entered",
        f"pm8550b-charger on {p['host']}: PON  USB  LT 0x0a (RT 0x01): USB OV, input missing poller {p['mac']}",
        f"power_supply steam-controller-{p['controller_serial']}-battery: driver failed to report `capacity' property",
        f"hid-generic 0005:004C:026C.0007: battery strength for [{p['keyboard']}] on {p['mac']}",
        f"Bluetooth: hci0: battery level from {p['mac_bare']}",
        f"wlan0: associated with {p['mac']} (SSID \"{p['ssid']}\"), battery saver on",
        f"usb 3-1: USB PD dock, SerialNumber: {p['usb_serial']}",
        f"typec port0-partner: charger serial {p['usb_serial']} at {p['ipv6_link']}",
        f"input: {p['keyboard']} as /devices/virtual/input/input23 (battery)",
        "wifi: roamed",
    ))]
    return daemon, kernel
