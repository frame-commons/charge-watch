# SPDX-License-Identifier: MIT
"""A stall in which the charger agrees a contract and no input current ever comes, whatever is plugged in. The
numbers are made up; the order of events follows a real one. Run: python3 -m unittest discover tests"""
import contextlib, io, json, os, sys, tempfile, time, unittest, unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
import charge_watch as cw  # noqa: E402
import fixtures as fx  # noqa: E402

REAL_LATEST = cw.latest_daemon_sample      # another test file replaces it
T0 = 1_800_000_000.0
DEAD = dict(qph=2, cur=-0.02, fg_cur=-2.4, soc=60, stat="Not charging")           # 15 V agreed, 0 A
DEAD_5V = dict(qph=1, usb_v=5.1, neg_v=5.0, neg_a=0.9, cur=-0.02, fg_cur=-1.1, soc=50, stat="Not charging")
OFF = dict(online=0, usb_v=0.0, neg_v=0.0, neg_a=0.0, cur=-0.02, fg_cur=-2.4, soc=59, stat="Discharging")
GOOD = dict(qph=1, cur=1.8, fg_cur=0.9, soc=60)


def replay(blocks, port=(), **kw):
    """Daemon blocks every 20 s from T0, plus USB-C logger lines at offsets: [(seconds after T0, line), …]."""
    rows = [json.loads(x) for x in fx.journal(blocks, t0=T0, fmt="lines").splitlines()]
    rows = sorted(rows + [{"t": T0 + dt, "line": line} for dt, line in port], key=lambda r: r["t"])
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cw.main(["replay", f.name, "--json"] + sum(([f"--{k}", str(v)] for k, v in kw.items()), []))
    os.unlink(f.name)
    return json.loads(out.getvalue())


def kinds(r):
    return [a["alert"] for a in r["alerts"]]


class Advice(unittest.TestCase):
    """What to try when no power comes in: a plain 5 V source, then unplug and power off. Never sold as a cure."""

    def test_written_with_every_warning_that_no_power_comes_in(self):
        r = replay([DEAD] * 8)
        self.assertEqual(kinds(r)[0], "stuck")
        self.assertIn(cw.LADDER, r["alerts"][0]["notes"])

    def test_words(self):
        for need in ("5 V", "USB-A", "basic charger", "Some owners report", "not a cure", "unplug", "power it off"):
            self.assertIn(need, cw.LADDER)

    def test_not_for_a_charger_that_is_only_too_weak(self):
        r = replay([dict(DEAD, cur=0.8)] * 12)          # 5 V would make this one worse
        self.assertIn("cant-keep-up", kinds(r))
        self.assertFalse([a for a in r["alerts"] if cw.LADDER in a.get("notes", [])])


class NextStep(unittest.TestCase):
    """Once reconnecting has been tried and still nothing comes in, stop saying "reseat"."""

    def said(self, r):
        return [a.get("say", a["alert"]) for a in r["alerts"]]

    def test_reseat_first_then_5v_then_power_off(self):
        r = replay([DEAD] * 5 + [OFF] + [DEAD] * 5 + [OFF] + [DEAD_5V] * 6)
        said = self.said(r)
        self.assertEqual(said[0], "stuck")
        self.assertEqual(list(dict.fromkeys(said)), ["stuck", "next-5v", "next-off"])
        self.assertNotIn(said[0], said[said.index("next-5v"):])            # never back to "reseat"

    def test_next_steps_never_say_reseat(self):
        for k in ("next-5v", "next-off"):
            self.assertNotRegex(cw.MESSAGES[k].lower(), "reseat|another charger")
            self.assertIn("power it off", cw.MESSAGES[k])
        self.assertIn("five volt", cw.MESSAGES["next-5v"])
        r = replay([DEAD] * 5 + [OFF] + [DEAD] * 5)
        last = r["alerts"][-1]
        self.assertEqual(last["say"], "next-5v")
        self.assertNotIn(cw.LADDER, last["notes"]); self.assertTrue(any("not a cure" in n for n in last["notes"]))

    def test_a_longer_walk_to_another_charger_is_the_same_episode(self):
        r = replay([DEAD] * 5 + [OFF] * 15 + [DEAD] * 6)                # 5 min away: the timers restart, the memory stays
        self.assertEqual(self.said(r)[-1], "next-5v")

    def test_real_input_ends_the_episode(self):
        r = replay([DEAD] * 5 + [OFF] + [GOOD] * 6 + [DEAD] * 6)
        self.assertEqual(self.said(r)[-1], "stuck")

    def test_a_blip_of_current_on_plugging_in_does_not(self):
        r = replay([DEAD] * 5 + [OFF, GOOD] + [DEAD] * 6)
        self.assertEqual(self.said(r)[-1], "next-5v")

    def test_a_fast_reseat_is_seen_in_the_port_log(self):
        reseat = [(110, "[1.0] state change SNK_READY -> SNK_UNATTACHED [rev3 NONE_AMS]"),
                  (112, "[3.0] state change SNK_ATTACH_WAIT -> SNK_DEBOUNCED [delayed 200 ms]"),
                  (112, "[3.0] state change SNK_DEBOUNCED -> SNK_ATTACHED [rev3 NONE_AMS]")]
        self.assertEqual(self.said(replay([DEAD] * 10, port=reseat))[-1], "next-5v")
        self.assertEqual(self.said(replay([DEAD] * 10))[-1], "stuck")

    def test_a_dead_port_too(self):
        cc = "[1.0] state change SNK_ATTACH_WAIT -> SNK_DEBOUNCED [delayed 200 ms]"
        off = "[2.0] state change SNK_DEBOUNCED -> SNK_UNATTACHED [delayed 20 ms]"
        r = replay([OFF] * 20, port=[(5, cc), (150, off), (165, cc)])
        self.assertEqual(self.said(r)[0], "no-power"); self.assertEqual(self.said(r)[-1], "next-5v")

    def test_no_clip_says_reseat_in_its_place(self):
        """No clip was made for these lines: with no text-to-speech engine the alarm and the notification carry them."""
        with tempfile.TemporaryDirectory() as d:
            env = {"PATH": d, "XDG_CONFIG_HOME": d, "XDG_DATA_HOME": d}
            log = os.path.join(d, "played")
            with open(os.path.join(d, "pw-play"), "w") as f:
                f.write(f'#!/bin/sh\necho "$1" >> "{log}"\n')
            os.chmod(os.path.join(d, "pw-play"), 0o755)
            cw._TTS.clear()
            with unittest.mock.patch.dict(os.environ, env):
                for k in ("next-5v", "next-off"):
                    self.assertIn(k, cw.UNVOICED); self.assertNotIn(k, cw.CLIP_FOR)
                    self.assertIsNone(cw.speak([k], cw.MESSAGES[k]))
                self.assertFalse(os.path.exists(log))
                with contextlib.redirect_stdout(io.StringIO()):
                    cw.alert("stuck", beeps=1, volume_floor=0, text=cw.MESSAGES["next-5v"], spoken=["next-5v"])
                with open(log) as f:
                    played = f.read().split()
                self.assertEqual(len(played), 1)                          # the alarm, and no clip after it
                self.assertNotIn("stuck.wav", played[0])
            cw._TTS.clear()

    def test_a_new_step_is_pushed_at_once(self):
        g = cw.PushGate(600)
        self.assertTrue(g.allow(0, "stuck", "stuck")); self.assertFalse(g.allow(60, "stuck", "stuck"))
        self.assertTrue(g.allow(120, "stuck", "next-5v")); self.assertFalse(g.allow(180, "discharge", "next-5v"))


class TimeLeft(unittest.TestCase):
    """'About N minutes to empty', from the gauge's charge and the averaged current; left out when unreliable."""

    def at(self, amps, every=20):
        return [(i * every, a) for i, a in enumerate(amps)]

    def test_the_sum(self):
        m = cw.minutes_to_empty(1900, self.at([-2.4, -2.5, -2.6, -2.5]))
        self.assertAlmostEqual(m, 45.6, places=1)
        self.assertEqual(cw.time_left_text(m), "About 45 minutes to empty at this rate.")

    def test_rounding(self):
        for m, text in ((3, "Less than 5 minutes"), (9.9, "About 5 minutes"), (119, "About 115 minutes"),
                        (200, "About 3 hours"), (225, "About 3.5 hours")):
            self.assertTrue(cw.time_left_text(m).startswith(text), (m, cw.time_left_text(m)))
        self.assertEqual(cw.time_left_text(None), "")

    def test_left_out_when_unreliable(self):
        steady = self.at([-2.5] * 4)
        for charge, readings, avg in ((None, steady, None), (0, steady, None), (1900, [], None),
                                      (1900, self.at([-2.5, -2.5]), None),            # too few, no gauge average
                                      (1900, self.at([-2.5]), -0.9),                  # the average says otherwise
                                      (1900, self.at([-0.4, -3.0, -0.5, -2.9]), None),    # a load that jumps about
                                      (1900, self.at([1.0] * 4), None), (1900, self.at([-0.05] * 4), None),
                                      (1900, self.at([-0.25] * 4), None)):            # over 6 hours: anyone's guess
            self.assertIsNone(cw.minutes_to_empty(charge, readings, avg), (charge, readings, avg))

    def test_one_odd_reading_does_not_spoil_it(self):
        self.assertAlmostEqual(cw.minutes_to_empty(1900, self.at([0.17, -2.5, -2.5, -2.5, -2.5])), 45.6, places=1)

    def test_one_reading_uses_the_gauges_average(self):
        self.assertAlmostEqual(cw.minutes_to_empty(1900, self.at([-2.6]), -2.5), 45.6, places=1)

    def test_from_sysfs_to_the_note(self):
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, soc=60, status="Discharging", bat_ua=-2_500_000)
            for n, v in (("charge_now", 1_900_000), ("current_avg", -2_480_000)):
                with open(os.path.join(d, "max1720x_bat_0-00", n), "w") as f:
                    f.write(f"{v}\n")
            sysfs = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
            rules = cw.Rules()
            for i in range(5):
                s = cw.merge_sysfs({"t": 20.0 * i, "src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_cur": -0.02,
                                    "fg_cur": -2.5, "soc": 60, "qph": 2}, sysfs)
                active = rules.step(s)
            self.assertEqual(active, ["stuck"])
            self.assertEqual(rules.notes("stuck", s)[0], "About 45 minutes to empty at this rate.")
            self.assertEqual(rules.time_left(dict(s, fg_cur=0.4)), "")          # the two readings disagree


class OneVerdict(unittest.TestCase):
    """`status` and the running service name the same fault the same way."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); self.d = d.name
        os.makedirs(os.path.join(self.d, "bin"))
        self.log = os.path.join(self.d, "daemon.json"); open(self.log, "w").close()
        stub = os.path.join(self.d, "bin", "journalctl")
        with open(stub, "w") as f:
            f.write(f'#!/bin/sh\ncase "$*" in *deckard_charge_daemon*) /bin/cat "{self.log}";; esac\n')
        os.chmod(stub, 0o755)
        fx.sysfs(os.path.join(self.d, "ps"), soc=60, status="Discharging", bat_ua=-2_400_000)
        for p in (unittest.mock.patch.dict(os.environ, {"PATH": os.path.join(self.d, "bin")}),
                  unittest.mock.patch.object(cw, "STATE_DIR", os.path.join(self.d, "state")),
                  unittest.mock.patch.object(cw, "latest_daemon_sample", REAL_LATEST)):
            p.start(); self.addCleanup(p.stop)

    def journal(self, blocks):
        with open(self.log, "w") as f:
            f.write(fx.journal(blocks, t0=time.time() - 20 * (len(blocks) - 1) - 1))

    def status(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cw.main(["status", "--sysfs", os.path.join(self.d, "ps"), "--config", "/nonexistent", *extra])
        return rc, (json.loads(out.getvalue()) if extra else out.getvalue())

    AFTER = dict(DEAD, qph=1)      # QPH2 left again, the input still at 0 A: on its own this reads as "no-input"

    def test_history_names_it_without_the_service(self):
        self.journal([self.AFTER])
        self.assertEqual(self.status("--json")[1]["verdict"], ["no-input"])
        self.journal([DEAD, self.AFTER, self.AFTER])
        rc, r = self.status("--json")
        self.assertEqual((rc, r["verdict"], r["verdict_by"]), (1, ["stuck"], "this reading"))

    def test_the_services_verdict_wins(self):
        self.journal([self.AFTER])
        cw.write_state({"t": time.time() - 15, "active": ["stuck"], "say": {"stuck": "next-5v"}, "plugged": True})
        _, r = self.status("--json")
        self.assertEqual((r["verdict"], r["verdict_by"]), (["stuck"], "the running service"))
        self.assertEqual(r["messages"], [cw.MESSAGES["next-5v"]])
        self.assertIn("verdict: stuck  (from the running service)", self.status()[1])

    def test_stale_broken_or_about_another_plug_state_is_ignored(self):
        self.journal([self.AFTER])
        ok = {"t": time.time(), "active": ["stuck"], "say": {}, "plugged": True}
        for bad in (dict(ok, t=time.time() - 600), dict(ok, active=["nonsense"]), dict(ok, plugged=False), {"t": "x"}, []):
            cw.write_state(bad)
            self.assertEqual(self.status("--json")[1]["verdict"], ["no-input"], bad)

    def test_charging_again_is_not_held_back(self):
        self.journal([GOOD])
        fx.sysfs(os.path.join(self.d, "ps"), soc=60, bat_ua=900_000)
        cw.write_state({"t": time.time() - 15, "active": ["stuck"], "say": {}, "plugged": True})
        self.assertEqual(self.status("--json")[1]["verdict"], ["ok"])

    def test_says_when_the_service_has_not_warned_yet(self):
        self.journal([DEAD])
        cw.write_state({"t": time.time(), "active": [], "say": {}, "plugged": True})
        _, r = self.status("--json")
        self.assertEqual(r["verdict"], ["stuck"]); self.assertIn("has not warned yet", r["note"])

    def test_the_service_writes_it(self):
        blocks = [DEAD] * 5
        self.journal(blocks)
        class Follower:
            def __init__(self): self.sent = False
            def close(self): pass
            def lines(self, timeout):
                if self.sent:
                    raise EOFError
                self.sent = True
                with open(OneVerdict.log_path) as f:
                    return [e for e in (cw._journal_entry(x) for x in f) if e]
        OneVerdict.log_path = self.log
        with open(self.log, "a") as f:                         # a header ends the last block
            f.write(json.dumps({"__REALTIME_TIMESTAMP": str(int(time.time() * 1e6)), "MESSAGE": cw.HEADER}) + "\n")
        with unittest.mock.patch.object(cw, "JournalFollower", Follower), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(EOFError):
                cw.main(["run", "--alert", "print", "--sysfs", os.path.join(self.d, "ps"), "--config", "/nonexistent"])
        st = cw.service_state()
        self.assertEqual((st["active"], st["plugged"]), (["stuck"], True))
        self.assertEqual(self.status("--json")[1]["verdict_by"], "the running service")


class CollectReach(unittest.TestCase):
    """`collect` reaches back to the plug-in that went wrong, not just the last 5 minutes."""
    NOW = T0 + 7200

    def window(self, edges, daemon=False, **kw):
        """edges: [(minutes before now, plugged in)] -> (window start in minutes before now, README text)."""
        rows = []
        for ago, on in edges:
            t = self.NOW - ago * 60
            msg = f"[1.0] state change X -> SNK_{'ATTACHED' if on else 'UNATTACHED'} [rev3 NONE_AMS]"
            if daemon:
                msg = f"USB({int(on)}) - V: 15.0, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: C PD"
            rows.append(json.dumps({"__REALTIME_TIMESTAMP": str(int(t * 1e6)), "MESSAGE": msg}))
        calls = []

        def run(cmd, **k):
            calls.append(cmd)
            since = float(cmd[cmd.index("--since") + 1][1:]) if "--since" in cmd else 0
            return unittest.mock.Mock(returncode=0, stderr="", stdout="\n".join(
                r for r in rows if int(json.loads(r)["__REALTIME_TIMESTAMP"]) / 1e6 >= since))
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(cw.subprocess, "run", run):
            path = cw.collect_bundle(root=d, out_dir=d, now=self.NOW, state_dir=d, **kw)
            import tarfile
            with tarfile.open(path) as tar:
                readme = next(tar.extractfile(m).read().decode() for m in tar if m.name.endswith("README.txt"))
        logs = [c for c in calls if cw.TYPEC_LOGGER in c]
        return round((self.NOW - int(logs[-1][logs[-1].index("--since") + 1][1:])) / 60, 1), readme

    def test_back_through_the_reseats_to_the_first_plug_in(self):
        # Unplugged half an hour ago, plugged in 12 min ago (this failed), then two reseats, the last 2 min ago.
        edges = [(39, False), (12, True), (8, False), (7.9, True), (2.5, False), (2, True)]
        start, readme = self.window(edges)
        self.assertEqual(start, 13.0); self.assertIn("back to when the charger was plugged in", readme)

    def test_never_shorter_than_five_minutes(self):
        self.assertEqual(self.window([(2, True)])[0], 5.0)

    def test_capped(self):
        self.assertEqual(self.window([(55, True)])[0], 56.0)
        start, readme = self.window([(300, True)])
        self.assertEqual(start, 5.0); self.assertIn("no plug-in seen in the 60 min", readme)

    def test_minutes_is_exact(self):
        self.assertEqual(self.window([(12, True)], minutes=3)[0], 3.0)

    def test_from_the_daemons_lines_without_the_usb_c_log(self):
        self.assertEqual(self.window([(20, False), (12, True), (11, True)], daemon=True)[0], 13.0)

    def test_around_a_warning(self):
        self.assertEqual(self.window([(40, True)], around=self.NOW - 30 * 60)[0], 41.0)
        self.assertEqual(self.window([(33, True)], around=self.NOW - 30 * 60)[0], 35.0)


class WhichThermometer(unittest.TestCase):
    """The fuel gauge decides whether the battery is hot; the charger chip's reading, which jumps with load, is named."""

    def sample(self, **kw):
        return {"t": 0.0, "src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_cur": -0.02, "qph": 2, "soc": 60,
                "fg_cur": -2.5, "chg_stat": "Not charging", **kw}

    def notes(self, **kw):
        rules = cw.Rules()
        for i in range(5):
            s = self.sample(t=20.0 * i, **kw); active = rules.step(s)
        self.assertEqual(active, ["stuck"])
        return " ".join(rules.notes("stuck", s))

    def test_a_high_chip_reading_under_load_is_not_a_hot_battery(self):
        self.assertNotIn("hot too", self.notes(pmic_temp=43.0, fg_temp=35.4, chg_hot=0))

    def test_a_hot_battery_names_both(self):
        self.assertIn("hot too (44 °C by the fuel gauge, 52 °C by the charger chip)", self.notes(pmic_temp=52.0, fg_temp=44.0))
        self.assertIn("hot too (44 °C).", self.notes(pmic_temp=45.0, fg_temp=44.0))

    def test_the_chips_own_hot_flag_still_counts(self):
        self.assertIn("hot too", self.notes(pmic_temp=43.0, fg_temp=35.4, chg_hot=1))

    def test_the_chip_reading_counts_where_there_is_no_gauge_reading(self):
        self.assertEqual(cw.battery_temp({"pmic_temp": 43.0}), 43.0)
        self.assertIn("hot too (43 °C)", self.notes(pmic_temp=43.0))

    def test_describe_names_both_only_when_apart(self):
        self.assertIn("battery 35 °C by the fuel gauge, 43 °C by the charger chip",
                      cw.describe(self.sample(pmic_temp=43.0, fg_temp=35.4)))
        self.assertTrue(cw.describe(self.sample(pmic_temp=26.0, fg_temp=24.6)).endswith("battery 25 °C"))


SRC_ON = ("[10.0] state change SRC_ATTACH_WAIT -> SRC_ATTACHED [delayed 200 ms]",
          "[10.1] state change AMS_START -> SRC_SEND_CAPABILITIES [rev3 POWER_NEGOTIATION]",
          "[15.0] state change SRC_SEND_CAPABILITIES -> SRC_READY [rev3 POWER_NEGOTIATION]")
SRC_OFF = ("[90.0] state change SRC_READY -> SNK_UNATTACHED [rev3 NONE_AMS]",)


class Sourcing(unittest.TestCase):
    """The headset powers what is plugged in: a neutral note, once per attach, never an alarm."""
    POWERING = dict(OFF, usb_v=5.2)

    def at(self, dt, lines):
        return [(dt, l) for l in lines]

    def test_said_once_per_attach(self):
        r = replay([self.POWERING] * 30, port=self.at(5, SRC_ON) + self.at(300, SRC_OFF) + self.at(306, SRC_ON))
        self.assertEqual(kinds(r), ["sourcing", "sourcing"])
        first, second = (a["t"] - T0 for a in r["alerts"])
        self.assertEqual((first, second), (20.0, 320.0))

    def test_a_display_adapter_says_nothing(self):
        mode = ("[16.0]  Alternate mode 0: SVID 0xff01, VDO 1: 0x00000c05",)
        self.assertEqual(kinds(replay([self.POWERING] * 12, port=self.at(5, SRC_ON + mode))), [])

    def test_a_passing_try_of_the_source_role_says_nothing(self):
        self.assertEqual(kinds(replay([dict(OFF)] + [GOOD] * 10, port=self.at(5, SRC_ON[:1]) + self.at(8, SRC_OFF))), [])
        self.assertEqual(kinds(replay([OFF] * 10)), [])

    def test_words_and_volume_are_calm(self):
        m = cw.MESSAGES["sourcing"]
        self.assertIn("For an accessory that is normal", m); self.assertNotIn("warning", m.lower())
        self.assertNotIn("sourcing", cw.SEVERE + cw.URGENT + cw.NOT_CHARGING)
        with unittest.mock.patch.object(cw, "Loud") as loud, unittest.mock.patch.object(cw, "speak"), \
                contextlib.redirect_stdout(io.StringIO()):
            cw.alert("sourcing", mode="speech")
        loud.assert_called_once_with(0)                            # the volume is left alone

    def typec(self, d, role, partner=True, mode=False):
        port = os.path.join(d, "typec", "port0"); os.makedirs(port)
        with open(os.path.join(port, "power_role"), "w") as f:
            f.write(role + "\n")
        if partner:
            os.makedirs(os.path.join(d, "typec", "port0-partner", *(["port0-partner.0"] if mode else [])))

    def test_from_sysfs_without_the_usb_c_log(self):
        for role, partner, mode, want in (("[source] sink", True, False, ["sourcing"]), ("source [sink]", True, False, []),
                                          ("[source] sink", False, False, []), ("[source] sink", True, True, [])):
            with tempfile.TemporaryDirectory() as d:
                fx.sysfs(os.path.join(d, "ps"), online=0, volts=0, status="Discharging", bat_ua=-900_000)
                self.typec(d, role, partner, mode)
                os.makedirs(os.path.join(d, "run"))
                with open(os.path.join(d, "run", "typec_contract"), "w") as f:
                    f.write("Voltage=15000mV, Current=3000mA\n")            # left over from the last charger
                s = cw.read_sysfs(os.path.join(d, "ps"), run_dir=os.path.join(d, "run"))
                if want:
                    self.assertFalse(cw.plugged(s))
                elif not partner:
                    self.assertFalse(cw.plugged(s))
                rules = cw.Rules()
                if not cw.plugged(s):
                    rules.step(dict(s, t=0.0))
                    self.assertEqual(rules.step(dict(s, t=20.0)), want, (role, partner, mode))

    def test_report_names_it(self):
        with tempfile.TemporaryDirectory() as d:
            fx.headset(d, online=0, contract_v=None, bat_ua=-900_000)
            with open(os.path.join(d, "sys/class/typec/port0/power_role"), "w") as f:
                f.write("[source] sink\n")
            f = cw.facts(cw.collect(d))
            self.assertEqual(cw.diagnose([("plugged in", f)], user_plugged=True), "sourcing")
            self.assertIn("gives power", cw.short(f))


class BootFlags(unittest.TestCase):
    """What the charger chip had latched when this boot started: a line in status and report, never a verdict."""
    DEV = "qcom,pm8550b-charger charger@2600: "
    BOTH = ("PON  USB  LT 0x0a (RT 0x01): USB OV, input missing poller",
            "PON  BUCK LT 0x03 (RT 0x01): soft start not done, CFLY hard fault")
    NONE = ("PON  CHG  LT 0x00 (RT 0x8d): input not OK, buck not OK", "PON  BUCK LT 0x00 (RT 0x01): none")

    def run_with(self, lines, args):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "kernel.json")
            with open(src, "w") as f:
                f.writelines(json.dumps({"__REALTIME_TIMESTAMP": str(int(T0 * 1e6)), "_BOOT_ID": "b", "MESSAGE":
                                         self.DEV + x}) + "\n" for x in lines)
            with open(os.path.join(d, "journalctl"), "w") as f:
                f.write(f'#!/bin/sh\ncase "$*" in *"-b _TRANSPORT=kernel"*) /bin/cat "{src}";; esac\n')
            os.chmod(os.path.join(d, "journalctl"), 0o755)
            out, root = io.StringIO(), fx.headset(os.path.join(d, "root"))
            with unittest.mock.patch.dict(os.environ, {"PATH": d}), contextlib.redirect_stdout(out), \
                    unittest.mock.patch.object(cw, "STATE_DIR", d), \
                    unittest.mock.patch.object(cw, "latest_daemon_sample", REAL_LATEST):
                if args == "report":
                    with open(cw.run_report(root=root, guided=False, out_dir=d, say=lambda *a: None)) as f:
                        return 0, f.read()
                rc = cw.main(["status", "--sysfs", os.path.join(root, "sys/class/power_supply"), "--config", "/none", *args])
            return rc, out.getvalue()

    def test_status_names_both_with_the_caveat_and_no_verdict(self):
        rc, text = self.run_with(self.BOTH, [])
        self.assertIn("CFLY hard fault, soft start not done", text); self.assertIn("not a verdict", text)
        self.assertIn("still charged", text)
        self.assertEqual(rc, 0); self.assertIn("verdict: ok", text)
        self.assertEqual(json.loads(self.run_with(self.BOTH, ["--json"])[1])["boot_flags"],
                         ["CFLY hard fault", "soft start not done"])

    def test_quiet_when_not_latched(self):
        for lines in (self.NONE, ()):
            self.assertNotIn("start-up", self.run_with(lines, [])[1])
            self.assertEqual(json.loads(self.run_with(lines, ["--json"])[1])["boot_flags"], [])

    def test_report_says_it_next_to_what_it_saw(self):
        text = self.run_with(self.BOTH, "report")[1]
        saw = text.split("== What it saw ==")[1].split("\n== ")[0]
        self.assertIn("CFLY hard fault", saw); self.assertIn("still charged", saw)


if __name__ == "__main__":
    unittest.main()
