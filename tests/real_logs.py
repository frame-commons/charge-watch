# SPDX-License-Identifier: MIT
"""Log excerpts posted in public on SteamOS issue #2879, copied as posted except the hostname (dropped).
Unlike fixtures.py these are real headsets. Each says where it came from and what state the unit was in."""

# KangaBearSkippy, 2026-11-18: a replacement headset working fine, charged, on Valve's 45 W charger.
# https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-6993898843
# `journalctl -b -t deckard_charge_daemon | grep -E "QPH2|AICL"` (time, message):
HEALTHY_45W_JOURNAL = [
    ("08:36:32", "Triggering AICL"),
    ("08:36:32", "QPH(1) - Sel: AICL; Load: 0xE"),
    ("08:36:32", "QPH(1) - Sel: AICL; Load: 0xE"),
    ("08:36:32", "QPH(1) - Sel: AICL; Load: 0xE"),
    ("08:36:51", "QPH(1) - Sel: AICL; Load: 0xA"),
    ("08:36:51", "QPH(1) - Sel: AICL; Load: 0x0"),
    ("08:36:51", "QPH(1) - Sel: AICL; Load: 0x0"),
    ("08:37:07", "QPH(1) - Sel: AICL; Load: 0x0"),
    ("08:37:07", "QPH2 AICL Timeout, Trying anyway"),
    ("08:37:07", "QPH2 Entered"),
    ("08:37:07", "Exiting QPH2 - Low Current and No Load"),
]
# `cat /sys/class/power_supply/pm8550b-charger/status_detailed`, same unit, same time:
HEALTHY_45W_STATUS_DETAILED = """JEITA: 0
CV: 1
CC: 0
ICL: 0
Boost: 0
Buck: 1
USB: 1
Input OK: 1
Buck OK: 1
Temp OK: 1
BATT OK: 1
CHG Ctrl OK: 1
USB UV: 0
USB OV: 0
USB Suspend: 0
IMP Trigger: 0
Buck SS Done: 1
Buck OC: 0
VPH UV: 0
Die Temp Bad: 0
JEITA Cold: 0
JEITA Hot: 0
QPH VBAT1 OK: 1
QPH VIN OK: 1
"""

# arealjim, 2026-11-16: the last status block from a unit that later died on the charger. At this moment it was
# in QPH2 but drawing ~1 A at 15 V with the battery full: NOT the 0 A stuck state.
# https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-6931139380
QPH2_WITH_CURRENT_FULL = [
    "QPH(2) - Sel: 2; Load: 0xE",
    "CHG(1) - V:  8.8, Flt:  8.8;  Cur: -0.03, Lim:  1.3;  Stat: Charging",
    "FG INT - V: 8.784;            Cur: -0.00;             SOC: 100 %",
    "USB(1) - V: 14.9, Neg: 15.0;  Cur:  0.99, Neg:  3.0;  Type: Unknown",
]


def secs(hms):
    h, m, s = map(int, hms.split(":"))
    return float(h * 3600 + m * 60 + s)


# brandond, 2026-11-25: `journalctl | grep 'typec-logger-wrapper.sh\|deckard_charge_daemon'` on a Frame entering
# QPH2 on plug-in; typec-logger-wrapper.sh logs the USB-C/PD negotiation (CC, VBUS, PDOs, the request) alongside.
# https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7150610292
# (time, sender, message), in the posted order; cut after the first SNK_READY + discovery, then the QPH2 exit lines.
TYPEC_NEGOTIATION_JOURNAL = [
    ('18:01:57', 'deckard_charge_daemon', 'Entering QPH2 Directly'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5456.986661] CC1: 0 -> 0, CC2: 0 -> 3 [state TOGGLING, polarity 0, connected]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5456.986666] state change TOGGLING -> SNK_ATTACH_WAIT [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5456.986695] CC1: 0 -> 0, CC2: 3 -> 3 [state SNK_ATTACH_WAIT, polarity 0, connected]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5456.986697] state change SNK_ATTACH_WAIT -> SNK_ATTACH_WAIT [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5456.986699] pending state change SNK_ATTACH_WAIT -> SNK_DEBOUNCED @ 200 ms [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5456.986972] VBUS on'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.000819] CC1: 0 -> 0, CC2: 3 -> 5 [state SNK_ATTACH_WAIT, polarity 0, connected]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186724] state change SNK_ATTACH_WAIT -> SNK_DEBOUNCED [delayed 200 ms]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186728] state change SNK_DEBOUNCED -> SNK_ATTACHED [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186730] polarity 1'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186731] Requesting mux state 1, usb-role 2, orientation 2'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186815] state change SNK_ATTACHED -> SNK_STARTUP [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186822] state change SNK_STARTUP -> SNK_DISCOVERY [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186823] Setting voltage/current limit 5000 mV 3000 mA'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186900] vbus=0 charge:=1'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186930] state change SNK_DISCOVERY -> SNK_WAIT_CAPABILITIES [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.186944] pending state change SNK_WAIT_CAPABILITIES -> HARD_RESET_SEND @ 310 ms [rev3 NONE_AMS]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383870] PD RX, header: 0x63a1 [1]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383874]  PDO 0: type 0, 5000 mV, 3000 mA [RE]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383876]  PDO 1: type 0, 9000 mV, 3000 mA []'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383876]  PDO 2: type 0, 12000 mV, 3000 mA []'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383877]  PDO 3: type 0, 15000 mV, 3000 mA []'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383878]  PDO 4: type 0, 20000 mV, 2250 mA []'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.383879]  PDO 5: type 3, PPS 3300-15000 mV, 3000 mA'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.384074] state change SNK_WAIT_CAPABILITIES -> SNK_NEGOTIATE_CAPABILITIES [rev3 POWER_NEGOTIATION]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.384079] Setting usb_comm capable false'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.384095] cc=0 cc1=0 cc2=5 vbus=0 vconn=sink polarity=1'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.384096] Requesting PDO 3: 15000 mV, 3000 mA'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.384098] PD TX, header: 0x1082'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.385961] PD TX complete, status: 0'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.385975] pending state change SNK_NEGOTIATE_CAPABILITIES -> HARD_RESET_SEND @ 60 ms [rev3 POWER_NEGOTIATION]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.387016] PD RX, header: 0x5a3 [1]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.387018] state change SNK_NEGOTIATE_CAPABILITIES -> SNK_TRANSITION_SINK [rev3 POWER_NEGOTIATION]'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.387020] Setting standby current 5000 mV @ 500 mA'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.387021] Setting voltage/current limit 5000 mV 500 mA'),
    ('18:01:57', 'typec-logger-wrapper.sh', '[ 5457.387100] pending state change SNK_TRANSITION_SINK -> HARD_RESET_SEND @ 500 ms [rev3 POWER_NEGOTIATION]'),
    ('18:01:58', 'deckard_charge_daemon', '---- Current State ----'),
    ('18:01:58', 'deckard_charge_daemon', 'USB(1) - V: 14.8, Neg: 15.0;  Cur:  1.29, Neg:  3.0;  Type: [PD_PPS]'),
    ('18:01:58', 'deckard_charge_daemon', 'CHG(1) - V:  8.8, Flt:  8.8;  Cur: -0.54, Lim:  1.0;  Stat: Charging'),
    ('18:01:58', 'deckard_charge_daemon', 'FG INT - V: 8.676;            Cur: -0.92;             SOC:  94 %'),
    ('18:01:58', 'deckard_charge_daemon', 'QPH(1) - Sel: 1->2; Load: 0xE'),
    ('18:01:58', 'deckard_charge_daemon', 'CHG HW - 0x83 FullOn; OC: 0, OV: 0, ST: 0'),
    ('18:01:58', 'deckard_charge_daemon', 'BAT TEMP - PMIC:  25.4 C;  FG:  24.2 C'),
    ('18:01:58', 'deckard_charge_daemon', 'CHG TEMP - 0x0101 OK: 1/1, CHG: 0/0, SMB: 0/0, WLS: 0/0, USB: 0/0, Cold: 0/0, Hot: 0/0, WarmCool: 0'),
    ('18:01:58', 'deckard_charge_daemon', 'BCL(1): l0=3600 l1=3600 [00000000 00000000 00000000]'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.566078] PD RX, header: 0x7a6 [1]'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.566082] Setting voltage/current limit 15000 mV 3000 mA'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.566171] state change SNK_TRANSITION_SINK -> SNK_READY [rev3 POWER_NEGOTIATION]'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.566259] AMS POWER_NEGOTIATION finished'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.566263] AMS DISCOVER_IDENTITY start'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.566264] PD TX, header: 0x128f'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.567918] PD TX complete, status: 0'),
    ('18:01:58', 'typec-logger-wrapper.sh', '[ 5457.597953] AMS DISCOVER_IDENTITY finished'),
    ('18:01:58', 'deckard_charge_daemon', '---- Current State ----'),
    ('18:01:58', 'deckard_charge_daemon', 'USB(1) - V: 14.5, Neg: 15.0;  Cur:  1.13, Neg:  3.0;  Type: [PD_PPS]'),
    ('18:01:58', 'deckard_charge_daemon', 'CHG(1) - V:  8.8, Flt:  8.8;  Cur: -0.67, Lim:  1.0;  Stat: Charging'),
    ('18:01:58', 'deckard_charge_daemon', 'FG INT - V: 8.676;            Cur:  0.00;             SOC:  94 %'),
    ('18:01:58', 'deckard_charge_daemon', 'QPH(1) - Sel: 1->2; Load: 0xE'),
    ('18:01:58', 'deckard_charge_daemon', 'CHG HW - 0x84 Taper; OC: 0, OV: 0, ST: 0'),
    ('18:01:58', 'deckard_charge_daemon', 'BAT TEMP - PMIC:  25.6 C;  FG:  24.2 C'),
    ('18:01:58', 'deckard_charge_daemon', 'CHG TEMP - 0x0101 OK: 1/1, CHG: 0/0, SMB: 0/0, WLS: 0/0, USB: 0/0, Cold: 0/0, Hot: 0/0, WarmCool: 0'),
    ('18:01:58', 'deckard_charge_daemon', 'BCL(1): l0=3600 l1=3600 [00000000 00000000 00000000]'),
    ('18:02:18', 'deckard_charge_daemon', 'QPH2 Timeout, Exiting'),
    ('18:02:18', 'deckard_charge_daemon', 'aicl_complete 0'),
    ('18:02:18', 'deckard_charge_daemon', '---- Current State ----'),
    ('18:02:18', 'deckard_charge_daemon', 'USB(1) - V: 14.9, Neg: 15.0;  Cur:  1.31, Neg:  3.0;  Type: [PD_PPS]'),
    ('18:02:18', 'deckard_charge_daemon', 'CHG(1) - V:  8.8, Flt:  8.8;  Cur: -0.16, Lim:  1.0;  Stat: Charging'),
    ('18:02:18', 'deckard_charge_daemon', 'FG INT - V: 8.715;            Cur:  0.23;             SOC:  94 %'),
    ('18:02:18', 'deckard_charge_daemon', 'QPH(1) - Sel: 2->1; Load: 0xE'),
    ('18:02:18', 'deckard_charge_daemon', 'CHG HW - 0x84 Taper; OC: 0, OV: 0, ST: 0'),
    ('18:02:18', 'deckard_charge_daemon', 'BAT TEMP - PMIC:  25.5 C;  FG:  24.2 C'),
    ('18:02:18', 'deckard_charge_daemon', 'CHG TEMP - 0x0101 OK: 1/1, CHG: 0/0, SMB: 0/0, WLS: 0/0, USB: 0/0, Cold: 0/0, Hot: 0/0, WarmCool: 0'),
    ('18:02:18', 'deckard_charge_daemon', 'BCL(1): l0=3600 l1=3600 [00000000 00000000 00000000]'),
    ('18:02:18', 'deckard_charge_daemon', 'QPH2 Timeout, Exiting'),
    ('18:02:18', 'deckard_charge_daemon', 'aicl_complete 0'),
]
