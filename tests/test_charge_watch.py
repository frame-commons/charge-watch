# SPDX-License-Identifier: MIT
"""Tests on synthetic journals and sysfs trees (tests/fixtures.py). Run: python3 -m unittest discover tests"""
import contextlib, io, json, os, sys, tempfile, time, unittest, unittest.mock, wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
import charge_watch as cw  # noqa: E402
import fixtures as fx  # noqa: E402
import real_logs as rl  # noqa: E402

OK = dict(qph=1, cur=1.5, soc=60)


def replay(blocks, fmt="journalctl", **kw):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        f.write(fx.journal(blocks, fmt=fmt))
    args = ["replay", f.name, "--json"] + sum(([f"--{k}", str(v)] for k, v in kw.items()), [])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cw.main(args)
    os.unlink(f.name)
    return json.loads(out.getvalue())


def kinds(r):
    return [a["alert"] for a in r["alerts"]]


class Parse(unittest.TestCase):
    def test_block_fields(self):
        got = list(cw.samples_from_lines([(1.0, l) for l in fx.block(qph=2, usb_v=14.6, neg_v=15.0, cur=0.75, neg_a=3.0,
                                                                         soc=100)]))
        self.assertEqual(len(got), 1); got = got[0]
        self.assertEqual(got["qph"], 2); self.assertEqual(got["soc"], 100)
        self.assertAlmostEqual(got["usb_v"], 14.6); self.assertAlmostEqual(got["usb_cur"], 0.75)
        self.assertAlmostEqual(got["usb_neg_v"], 15.0); self.assertEqual(got["chg_stat"], "Charging")

    def test_any_line_order_gives_one_block_each(self):
        for order in (fx.REAL_ORDER, fx.OLD_ORDER, ("usb", "fg", "qph"), ("qph", "chg", "fg", "usb")):
            r = replay([dict(OK, order=order)] * 7)
            self.assertEqual(r["samples"], 7, order)

    def test_not_charging_status_and_negative_input(self):
        got = list(cw.samples_from_lines([(1.0, l) for l in fx.block(stat="Not charging", cur=-0.02)]))[0]
        self.assertEqual(got["chg_stat"], "Not charging"); self.assertAlmostEqual(got["usb_cur"], -0.02)

    def test_time_gap_splits_headerless_blocks(self):
        lines = [(t0 + j * 0.001, l) for t0 in (10.0, 30.0) for j, l in enumerate(fx.block(order=("usb", "fg", "qph")))]
        self.assertEqual(len(list(cw.samples_from_lines(lines))), 2)

    def test_stale_flushes_a_quiet_block(self):
        bp = cw.BlockParser()
        for l in fx.block():
            bp.feed(100.0, l)
        self.assertIsNone(bp.stale(101.0)); self.assertIsNotNone(bp.stale(104.0))

    def test_byte_array_message(self):
        self.assertEqual(cw.message_text(list(b"QPH(2) - Sel: 2")), "QPH(2) - Sel: 2")
        t, m = cw._journal_entry(json.dumps({"__REALTIME_TIMESTAMP": "5000000", "MESSAGE": list(b"USB(1) x")}))
        self.assertEqual((t, m), (5.0, "USB(1) x"))

    def test_both_saved_formats(self):
        for fmt in ("journalctl", "tline"):
            self.assertEqual(replay([OK] * 5, fmt=fmt)["samples"], 5)

    def test_partial_block_without_header(self):
        got = list(cw.samples_from_lines([(1, "USB(1) - V:  5.0, Neg:  5.0;  Cur:  0.40, Neg:  1.5;  Type: Unknown")]))
        self.assertEqual(got[0]["usb_v"], 5.0)

    def test_parse_detail_several_fields_per_line(self):
        d = cw.parse_detail("Input OK: 0\nIMP Trigger: 1\nQPH2: 1\nUSB UV: 0   USB OV: 0   USB Suspend: 0\nJEITA Hot: 0")
        self.assertEqual(d, {"Input OK": 0, "IMP Trigger": 1, "QPH2": 1, "USB UV": 0, "USB OV": 0, "USB Suspend": 0,
                             "JEITA Hot": 0})


class Rules(unittest.TestCase):
    def test_healthy_is_silent(self):
        self.assertEqual(kinds(replay([OK] * 30)), [])

    def test_unplugged_is_silent(self):
        self.assertEqual(kinds(replay([dict(online=0, usb_v=0.0, neg_v=0.0, cur=0.0, soc=40)] * 30)), [])

    def test_stuck_qph2_fires_after_hold_then_repeats_then_clears(self):
        bad = dict(qph=2, cur=0.0, soc=60)
        r = replay([OK] * 3 + [bad] * 12 + [OK] * 3, hold=60, repeat=120)
        k = kinds(r)
        self.assertEqual(k[0], "stuck")
        self.assertEqual(k.count("stuck"), 2)          # 220 s of stuck at 20 s blocks: once at 60 s, again at 180 s
        self.assertEqual(k[-1], "ok")
        first = r["alerts"][0]["t"] - 1_800_000_000.0
        self.assertGreaterEqual(first, 3 * 20 + 60)     # not before the hold time

    def test_qph2_with_current_is_fine(self):
        self.assertEqual(kinds(replay([dict(qph=2, cur=1.10, soc=100)] * 20)), [])

    def test_short_glitch_does_not_fire(self):
        self.assertEqual(kinds(replay([OK] * 3 + [dict(qph=2, cur=0.0, soc=60)] * 2 + [OK] * 5, hold=60)), [])

    def test_draining_while_plugged(self):
        blocks = [dict(qph=1, cur=0.4, soc=s) for s in (60, 60, 59, 59) + (58,) * 8]
        self.assertIn("draining", kinds(replay(blocks, drop=2)))

    def _drained(self, *after, bat=-0.7):
        """A battery that lost 3 points in 3 minutes on a weak charger, then `after`: (battery A, %) or None = unplugged."""
        rules, out = cw.Rules(), []
        for i, x in enumerate([(bat, 60 - i // 3) for i in range(10)] + list(after)):
            s = {"t": 1000 + 20 * i, "src": "daemon", "usb_online": 1, "usb_v": 14.7, "usb_neg_v": 15.0, "usb_cur": 1.2, "qph": 1}
            s.update({"usb_online": 0, "usb_v": 0.0, "usb_cur": 0.0} if x is None else {"fg_cur": x[0], "soc": x[1]})
            out.append(list(rules.step(s)))
        return out[9], out[10:]

    def test_a_better_charger_ends_the_warning_at_once(self):
        self.assertEqual(self._drained(None, *[(1.5, 57)] * 10), (["cant-keep-up"], [[]] * 11))
        self.assertEqual(self._drained(*[(1.5, 57)] * 10), (["cant-keep-up"], [[]] * 10))     # the game was closed

    def test_draining_ends_at_the_second_charging_reading(self):
        # -0.05 A is under the gauge rule, so only the backstop speaks here
        low = (-0.05, 57)
        _, after = self._drained(low, low, (0.5, 57), low, (0.5, 57), (0.5, 57), (0.5, 57), bat=-0.05)
        self.assertEqual(after, [[]] + [["draining"]] * 4 + [[], []])

    def test_draining_still_catches_a_gauge_that_says_charging(self):
        _, after = self._drained(*[(0.5, 57 - i // 3) for i in range(9)])
        self.assertEqual(after[0], []); self.assertEqual(after[-1], ["draining"])

    def test_real_order_stuck_case_from_2879_fires(self):
        """The reviewer's case: 40 blocks in the real order, QPH(2), -0.02 A in, the gauge at -1.03 A, 74 -> 70 %."""
        blocks = [dict(qph=2, cur=-0.02, fg_cur=-1.03, soc=74 - i // 10, stat="Not charging") for i in range(40)]
        self.assertEqual(kinds(replay(blocks))[0], "stuck")

    def test_stuck_shown_as_qph1_aicl_is_no_input(self):
        blocks = [dict(qph=1, qph_sel="AICL", cur=-0.02, fg_cur=-1.23, soc=16, stat="Not charging")] * 8
        self.assertEqual(kinds(replay(blocks))[0], "no-input")

    def test_no_charging_again_while_still_discharging(self):
        bad = dict(qph=2, cur=0.0, fg_cur=-0.9, soc=90)
        hot = dict(qph=1, cur=1.2, fg_cur=-0.3, soc=90)       # recovered input, but the gauge still says losing
        k = kinds(replay([bad] * 6 + [dict(hot, soc=96)] * 3))   # crossing 95 % clears the warning, not charging
        self.assertIn("stuck", k); self.assertNotIn("ok", k)

    def test_unplug_resets_drain_window(self):
        blocks = [dict(qph=1, cur=1.0, soc=60), dict(online=0, usb_v=0.0, neg_v=0.0, cur=0.0, soc=59),
                  dict(qph=1, cur=1.0, soc=58), dict(qph=1, cur=1.0, soc=58)]
        self.assertNotIn("draining", kinds(replay(blocks, drop=2)))

    def test_slow_5v_said_once(self):
        k = kinds(replay([dict(qph=1, usb_v=5.0, neg_v=5.0, cur=1.4, neg_a=3.0, soc=50)] * 20))
        self.assertEqual(k, ["slow"])

    def test_slow_not_said_when_nearly_full(self):
        self.assertEqual(kinds(replay([dict(qph=1, usb_v=5.0, neg_v=5.0, cur=0.4, soc=97)] * 20)), [])

    def test_no_input_without_qph_state(self):
        s = [{"t": 1000 + 20 * i, "src": "daemon", "usb_online": 1, "usb_v": 5.1, "usb_neg_v": 9.0, "usb_cur": 0.0, "soc": 40}
             for i in range(6)]
        rules, act = cw.Rules(hold=60), []
        for x in s:
            act = rules.step(x)
        self.assertIn("no-input", act)

    def _sys(self, n, **kw):
        base = {"src": "sysfs", "usb_online": 1, "usb_neg_v": 15.0, "soc": 50, "bat_status": "Charging", "bat_cur": 0.5,
                "bat_temp": 30.0, "detail": {"Input OK": 1, "QPH2": 0}}
        rules, act = cw.Rules(), []
        for i in range(n):
            act = rules.step({**base, **kw, "t": 1000 + 20 * i})
        return act

    def test_gauge_discharging_while_plugged(self):
        self.assertEqual(self._sys(6, bat_status="Discharging", bat_cur=-0.8), ["discharge"])
        self.assertEqual(self._sys(4, bat_status="Discharging", bat_cur=-0.8), [])        # 60 s < the 90 s hold

    def test_charger_chip_claims_charging_but_gauge_wins(self):
        self.assertIn("discharge", self._sys(6, bat_cur=-0.6))                            # status says Charging

    def test_status_detailed_stuck(self):
        self.assertIn("stuck", self._sys(4, detail={"Input OK": 0, "IMP Trigger": 1, "QPH2": 1}, bat_cur=-0.9))

    def test_status_detailed_stuck_without_a_qph2_field(self):
        """#2879's confirmed sign on QPH2 entry is IMP Trigger 1 with Input OK 0; some drivers print no QPH2 line."""
        act = self._sys(4, detail={"Input OK": 0, "IMP Trigger": 1}, bat_cur=-0.4)
        self.assertIn("stuck", act); self.assertNotIn("no-input", act)

    def test_stuck_from_the_two_commands_in_2879(self):
        """The shape of the check #2879 asks testers to run: `journalctl -t deckard_charge_daemon | grep -E
        "QPH2|AICL"` and `cat .../pm8550b-charger/status_detailed`. Values are made up; the field names and log
        lines are the ones reported there."""
        root = tempfile.mkdtemp()
        fx.headset(root, soc=12, bat_ua=-400_000)
        ps = os.path.join(root, "sys/class/power_supply")
        os.rename(os.path.join(ps, "pm0000-charger"), os.path.join(ps, "pm8550b-charger"))
        with open(os.path.join(ps, "pm8550b-charger/status_detailed"), "w") as f:
            f.write("USB: 1\nInput OK: 0\nIMP Trigger: 1\nUSB UV: 0   USB OV: 0   USB Suspend: 0\n"
                    "Buck OK: 1  BATT OK: 1  CHG Ctrl OK: 1\n")
        s = cw.read_sysfs(ps, run_dir=os.path.join(root, "run/deckardcharger"))
        self.assertEqual((s["detail"]["Input OK"], s["detail"]["IMP Trigger"]), (0, 1))
        self.assertTrue(cw.qph2_stuck(s["detail"]))
        lines = ["Triggering AICL", "QPH2 AICL Timeout, Trying anyway", "QPH2 Entered",
                 "USB(1) - V: 15.1, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: C PD [PD_PPS]",
                 "FG INT - V: 7.400;            Cur: -0.40;             SOC:  12 %"]
        got = list(cw.samples_from_lines([(1.0, l) for l in lines]))
        self.assertEqual(len(got), 1); self.assertEqual(got[0]["qph"], 2)
        rules, act = cw.Rules(hold=60), []
        for i in range(5):
            act = rules.step({**got[0], "t": 1000 + 20 * i})
        self.assertIn("stuck", act)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("\n".join(["QPH(1) - Sel: AICL; Load: 0x0", "wifi: roamed"] + lines) + "\n")
        kept = [l for _, l in cw.load_saved(f.name)]
        os.unlink(f.name)
        self.assertIn("QPH2 Entered", kept); self.assertNotIn("wifi: roamed", kept)

    # ---- real logs from #2879 (tests/real_logs.py) ----

    def _topoff(self, soc, qph=None, usb_cur=0.03, fg_cur=0.0, detail=None, n=8):
        """Daemon blocks every 20 s with the charger chip's detail merged in, as the live watcher sees them."""
        detail = detail if detail is not None else cw.parse_detail(rl.HEALTHY_45W_STATUS_DETAILED)
        rules, act = cw.Rules(), []
        for i in range(n):
            s = {"t": 1000 + 20 * i, "src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_neg_v": 15.0,
                 "usb_cur": usb_cur, "fg_cur": fg_cur, "soc": soc, "chg_stat": "Charging", "detail": detail}
            if qph is not None:
                s["qph"] = qph
            act = rules.step(s)
        return act

    def test_healthy_45w_unit_from_2879_is_not_a_fault(self):
        """KangaBearSkippy's healthy replacement unit, full on Valve's 45 W charger: its log has 'QPH2 AICL
        Timeout', 'QPH2 Entered' and 'Exiting QPH2 - Low Current and No Load'; status_detailed has Input OK 1,
        CV 1. None of it may raise a warning."""
        got = list(cw.samples_from_lines([(rl.secs(t), m) for t, m in rl.HEALTHY_45W_JOURNAL]))
        self.assertTrue(got)
        self.assertNotEqual(got[-1].get("qph"), 2)            # it exited QPH2 in the same breath
        tail = [(rl.secs("08:37:07"), m) for _, m in rl.HEALTHY_45W_JOURNAL[-3:]] + [   # + a status block 1 s on
            (rl.secs("08:37:08"), "USB(1) - V: 15.0, Neg: 15.0;  Cur:  0.03, Neg:  3.0;  Type: C PD [PD_PPS]"),
            (rl.secs("08:37:08"), "FG INT - V: 8.780;            Cur:  0.00;             SOC: 100 %")]
        self.assertNotIn("qph", list(cw.samples_from_lines(tail))[-1])
        root = tempfile.mkdtemp()
        fx.headset(root, soc=100, bat_ua=0)
        ps = os.path.join(root, "sys/class/power_supply")
        os.rename(os.path.join(ps, "pm0000-charger"), os.path.join(ps, "pm8550b-charger"))
        with open(os.path.join(ps, "pm8550b-charger/status_detailed"), "w") as f:
            f.write(rl.HEALTHY_45W_STATUS_DETAILED)
        s = cw.read_sysfs(ps, run_dir=os.path.join(root, "run/deckardcharger"))
        self.assertFalse(cw.qph2_stuck(s["detail"])); self.assertTrue(cw.topping_off(s["detail"]))
        for soc in (100, 94, 85, 70):            # full, or held at a charge limit below the 95 % quiet line
            for qph in (None, 1, 2):            # even if a block were still read as QPH2
                self.assertEqual(self._topoff(soc, qph=qph), [], (soc, qph))
        snap = cw.collect(root)
        self.assertNotIn(cw.diagnose([("plugged in", cw.facts(snap))], user_plugged=True),
                         ("qph2-stuck", "input-refused"))

    def test_topping_off_still_warns_when_the_gauge_drains(self):
        """Input OK 1 + CV 1 only excuses low input current; a battery really losing charge still warns."""
        self.assertEqual(self._topoff(80, usb_cur=0.03, fg_cur=-0.6), ["discharge"])

    def test_stuck_still_fires_without_the_exit_line(self):
        """The #2879 bug: QPH2 entered and never left, ~0 A in, Input OK 0 / IMP Trigger 1."""
        lines = [(rl.secs(t), m) for t, m in rl.HEALTHY_45W_JOURNAL[:-1]] + [
            (rl.secs("08:37:07"), "USB(1) - V: 15.1, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: C PD [PD_PPS]"),
            (rl.secs("08:37:07"), "FG INT - V: 7.400;            Cur: -0.40;             SOC:  12 %")]
        last = list(cw.samples_from_lines(lines))[-1]
        self.assertEqual(last["qph"], 2)
        rules, act = cw.Rules(), []
        for i in range(5):
            act = rules.step({**last, "t": 1000 + 20 * i})
        self.assertIn("stuck", act)
        stuck = {"Input OK": 0, "IMP Trigger": 1, "CV": 1}       # CV 1 never excuses Input OK 0
        self.assertIn("stuck", self._topoff(40, qph=2, usb_cur=0.0, fg_cur=-0.4, detail=stuck))
        self.assertIn("stuck", self._topoff(40, qph=2, usb_cur=0.0, fg_cur=-0.4, detail={}))   # no sysfs detail
        self.assertIn("no-input", self._topoff(40, qph=1, usb_cur=0.0, fg_cur=-0.4, detail={"Input OK": 1, "CV": 0}))

    def test_qph2_with_current_at_full_from_2879_is_quiet(self):
        """arealjim's last block before that unit died: QPH2, but ~1 A coming in at 100 %. That moment was
        charging, not the 0 A state, so it must parse as QPH2 and stay quiet (the death came later, unlogged)."""
        got = list(cw.samples_from_lines([(1.0, l) for l in rl.QPH2_WITH_CURRENT_FULL]))
        self.assertEqual(len(got), 1)
        b = got[0]
        self.assertEqual((b["qph"], b["usb_cur"], b["soc"]), (2, 0.99, 100))
        rules, act = cw.Rules(), []
        for i in range(10):
            act = rules.step({**b, "t": 1000 + 20 * i})
        self.assertEqual(act, [])
        rules = cw.Rules()                                   # same current at a lower charge: still not stuck
        for i in range(10):
            act = rules.step({**b, "soc": 60, "t": 1000 + 20 * i})
        self.assertNotIn("stuck", act)

    def test_qph2_timeout_is_not_entry(self):
        got = list(cw.samples_from_lines([(1.0, "QPH2 Timeout, Exiting"),
                                          (1.0, "USB(1) - V: 15.1, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: C PD")]))
        self.assertNotEqual(got[0].get("qph"), 2)

    # GallsVital's two Ugreen banks on one headset (#2879): same 15 V / 3 A PPS contract, one fails, one works.

    def _ugreen_100w_timeline(self, minutes=4):
        """The 100 W log as the live watcher would read it: the posted QPH2 entry and timeout, then the posted stuck
        state (USB/CHG/FG lines and status_detailed) every 20 s after the next AICL run starts, as the poster says it
        stayed. Returns (t, line) pairs and the detail to merge, the way the live watcher merges sysfs."""
        lines = rl.timed(rl.UGREEN_100W_FAIL) + rl.timed(rl.UGREEN_100W_STUCK)
        state = [l for l in rl.UGREEN_100W_STUCK.splitlines() if l.startswith(("USB(", "CHG(", "FG INT"))]
        t0 = rl.secs("22:31:30")
        for i in range(minutes * 3):
            lines += [(t0 + 20 * i, "QPH(1) - Sel: AICL; Load: 0x1")] + [(t0 + 20 * i + 1, l) for l in state]
        return lines, cw.parse_detail(rl.UGREEN_100W_STUCK_DETAIL)

    def test_ugreen_100w_entry_block_parses_as_qph2_at_zero_amps(self):
        """'AICL ICL at max ... - Entering QPH2' and 'QPH(1) - Sel: 1->2' are the entry in this log (no 'QPH2
        Entered' line), and USB Cur -0.02 at 15.5 V is no input (a reading offset, not an error)."""
        got = list(cw.samples_from_lines(rl.timed(rl.UGREEN_100W_FAIL)))
        before, entry = got[0], got[1]
        self.assertEqual((before["usb_cur"], before["chg_stat"]), (0.84, "Charging"))
        self.assertEqual((entry["qph"], entry["usb_cur"], entry["usb_v"], entry["chg_stat"]),
                         (2, -0.02, 15.5, "Discharging"))
        self.assertTrue(cw.plugged(entry))
        self.assertIn("QPH2", cw.describe(entry))
        self.assertEqual(len(got), 2)                       # the timeout line alone carries no reading
        after = list(cw.samples_from_lines(rl.timed(rl.UGREEN_100W_FAIL)[-1:] + [
            (rl.secs("22:31:06"), "USB(1) - V: 15.3, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: [PD_PPS]")]))
        self.assertNotEqual(after[-1].get("qph"), 2)        # 'QPH2 Timeout, Exiting' leaves QPH2
        stuck = list(cw.samples_from_lines([(1.0, l) for l in rl.UGREEN_100W_STUCK.splitlines()]))
        self.assertTrue(any(s.get("usb_cur") == -0.02 and s.get("soc") == 72 and s.get("fg_cur") == -0.44
                            for s in stuck), stuck)
        d = cw.parse_detail(rl.UGREEN_100W_STUCK_DETAIL)
        self.assertEqual((d["Input OK"], d["IMP Trigger"], d["QPH VIN OK"], d["USB"]), (0, 0, 0, 1))

    def test_ugreen_100w_fail_warns_stuck(self):
        """QPH2 entered, input to ~0 A at full VBUS, then AICL never completes with Input OK 0: the QPH2 warning
        ('stuck'), not the generic no-input one, and it holds through the AICL retries after the timeout."""
        lines, detail = self._ugreen_100w_timeline()
        rules, seen = cw.Rules(), set()
        for s in cw.samples_from_lines(lines):
            if s.get("t", 0) >= rl.secs("22:31:30"):
                s["detail"] = detail
            seen.update(rules.step(s))
        self.assertIn("stuck", seen)
        self.assertNotIn("no-input", seen)
        self.assertEqual(rules.active[0], "stuck")
        self.assertFalse(cw.qph2_stuck(detail))           # status_detailed alone does not say QPH2 here (IMP 0)

    def test_ugreen_100w_fail_replay(self):
        """The same log through `charge-watch replay`, as saved journal lines: the QPH2 lines survive the filter."""
        lines, _ = self._ugreen_100w_timeline()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write("".join(json.dumps({"t": t, "line": l}) + "\n" for t, l in lines))
        self.assertIn("QPH2 Timeout, Exiting", [l for _, l in cw.load_saved(f.name)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cw.main(["replay", f.name, "--json"])
        os.unlink(f.name)
        self.assertEqual(kinds(json.loads(out.getvalue()))[:1], ["stuck"])

    def test_healthy_45w_exit_survives_replay(self):
        """'Exiting QPH2' must reach the parser from a saved journal too, or replay calls a healthy unit stuck."""
        lines = [(rl.secs(t), m) for t, m in rl.HEALTHY_45W_JOURNAL]
        for i in range(8):
            lines += [(rl.secs("08:37:07") + 20 * i, "QPH2 Entered"), (rl.secs("08:37:07") + 20 * i, "Exiting QPH2 - Low Current and No Load"),
                      (rl.secs("08:37:08") + 20 * i, "USB(1) - V: 15.0, Neg: 15.0;  Cur:  0.03, Neg:  3.0;  Type: C PD [PD_PPS]"),
                      (rl.secs("08:37:08") + 20 * i, "FG INT - V: 8.780;            Cur:  0.00;             SOC: 100 %")]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write("".join(json.dumps({"t": t, "line": l}) + "\n" for t, l in lines))
        kept = [l for _, l in cw.load_saved(f.name)]
        os.unlink(f.name)
        self.assertIn("Exiting QPH2 - Low Current and No Load", kept)

    def test_ugreen_165w_ok_is_quiet(self):
        """Same headset, same contract, the 165 W bank: QPH2 entered with 1.20 A in. No warning, ever."""
        got = list(cw.samples_from_lines([(1.0, l) for l in rl.UGREEN_165W_OK.splitlines()]))
        self.assertEqual(len(got), 1)
        b = got[0]
        self.assertEqual((b["qph"], b["usb_cur"], b["usb_v"]), (2, 1.20, 14.7))
        for extra in ({}, {"soc": 72, "fg_cur": 1.30}, {"soc": 72, "fg_cur": 1.30, "chg_stat": "Charging"}):
            rules, seen = cw.Rules(), set()
            for i in range(30):                               # ten minutes of the same reading
                seen.update(rules.step({**b, **extra, "t": 1000 + 20 * i}))
            self.assertEqual(seen, set(), extra)

    def test_qph2_dip_that_recovers_clears_the_qph2_memory(self):
        """A QPH2 drop to 0 A followed by real current again: a later 0 A without QPH2 is no-input, not stuck."""
        rules, act = cw.Rules(), []
        base = {"src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_neg_v": 15.0, "soc": 60}
        rules.step({**base, "t": 0, "qph": 2, "usb_cur": -0.02})
        rules.step({**base, "t": 20, "qph": 1, "usb_cur": 0.85})
        for i in range(6):
            act = rules.step({**base, "t": 40 + 20 * i, "qph": 1, "usb_cur": 0.0})
        self.assertEqual(act, ["no-input"])

    def test_shutdown_text_never_calls_powered_off_safe(self):
        """#2879: units left powered off on a stuck charger drained and never came back. The power-off lines must
        tell you to unplug, and none may say shutting down protects the battery."""
        for k in ("shutdown-warn", "poweroff"):
            self.assertNotIn("protect", cw.MESSAGES[k].lower()); self.assertNotIn("protect", cw.SPOKEN[k].lower())
            self.assertNotIn("protect", cw.TITLES[k].lower())
        self.assertIn("unplug", cw.MESSAGES["poweroff"].lower())
        self.assertIn("unplug", cw.TITLES["poweroff"].lower())

    def test_power_bank_variant(self):
        act = self._sys(4, detail={"Input OK": 0, "IMP Trigger": 0, "QPH2": 0}, bat_cur=-0.9)
        self.assertIn("no-input", act); self.assertNotIn("stuck", act)

    def test_power_bank_with_every_supply_offline(self):
        """#2879 (eikaramba, INIU 100 W bank): 15 V/3 A agreed, VBUS 15.3 V, but Input OK 0, the charger chip
        online=0 and Discharging, the tcpm supply offline too. The sysfs path must still warn."""
        root = tempfile.mkdtemp()
        fx.headset(root, online=0, partner=True, contract_v=None, bat_ua=-1_200_000,
                   detail={"Input OK": 0, "IMP Trigger": 0, "QPH2": 0})
        run = os.path.join(root, "run/deckardcharger"); os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "typec_contract"), "w") as f:
            f.write("Voltage=15000mV Current=3000mA\n")
        s = cw.read_sysfs(os.path.join(root, "sys/class/power_supply"), run_dir=run)
        self.assertTrue(cw.plugged(s))
        rules, act = cw.Rules(), []
        for i in range(8):
            act = rules.step({**s, "t": 1000 + 20 * i})
        self.assertIn("no-input", act)
        os.rename(os.path.join(root, "sys/class/typec/port0-partner"), os.path.join(root, "gone"))   # unplugged:
        self.assertFalse(cw.plugged(cw.read_sysfs(os.path.join(root, "sys/class/power_supply"), run_dir=run)))

    def test_hot_battery_paused_is_hot(self):
        # The charger paused on a hot battery, the headset runs from the input: heat, said as heat.
        self.assertEqual(self._sys(10, bat_status="Not charging", bat_cur=0.0, bat_temp=44.0), ["hot"])
        self.assertEqual(self._sys(10, bat_status="Not charging", bat_cur=0.0, bat_temp=38.0), [])   # cool: a limit

    def test_hot_battery_does_not_hide_a_failure(self):
        # A hot battery used to silence every warning; a battery going down on a warm headset still counts.
        self.assertEqual(self._sys(10, bat_status="Discharging", bat_cur=-0.4, bat_temp=44.0), ["discharge"])
        self.assertEqual(self._sys(10, bat_status="Charging", bat_cur=0.5, bat_temp=44.0), [])       # warm, charging

    def test_full_or_at_limit_is_quiet(self):
        self.assertEqual(self._sys(10, soc=100, bat_cur=-0.0), [])
        self.assertEqual(self._sys(10, soc=80, bat_cur=0.0), [])
        self.assertEqual(self._sys(10, soc=80, bat_cur=-0.01, bat_status="Discharging"), [])   # a charge limit
        self.assertEqual(self._sys(10, soc=80, bat_cur=None, bat_status="Discharging"), ["discharge"])  # no current: status counts

    def test_cant_keep_up_when_current_flows(self):
        rules, act = cw.Rules(), []
        for i in range(6):
            act = rules.step({"t": 1000 + 20 * i, "src": "daemon", "usb_online": 1, "usb_v": 14.7, "usb_neg_v": 15.0,
                              "usb_cur": 1.2, "qph": 1, "soc": 60, "fg_cur": -0.7})
        self.assertEqual(act, ["cant-keep-up"])

    def _weak(self, *readings, soc=60):
        """The warnings active after each (seconds, input A, battery A) reading."""
        rules = cw.Rules()
        return [rules.step({"t": 1000 + t, "src": "daemon", "usb_online": 1, "usb_v": 14.7, "usb_neg_v": 15.0,
                            "usb_cur": usb, "qph": 1, "soc": soc, "fg_cur": bat}) for t, usb, bat in readings]

    def test_a_weak_charger_is_said_at_the_second_reading_at_any_level(self):
        for soc in (94, 60, 10):
            self.assertEqual(self._weak((0, 1.2, -0.7), (19.98, 1.2, -0.7), soc=soc), [[], ["cant-keep-up"]])

    def test_a_charger_sagging_under_4_5_volts_is_still_plugged_in(self):
        # A 5 V / 2 A charger under load on a working headset: 4.3 V, 1.49 A in, the battery still losing 0.7 A.
        s = {"src": "daemon", "usb_online": 1, "usb_v": 4.3, "usb_neg_v": 5.0, "usb_cur": 1.49, "chg_stat": "Charging",
             "qph": 1, "soc": 27, "fg_cur": -0.7}
        rules = cw.Rules()
        self.assertEqual([rules.step({**s, "t": 1000 + 20 * i}) for i in range(2)], [[], ["cant-keep-up"]])
        self.assertFalse(cw.plugged({**s, "usb_v": 1.5, "usb_cur": -0.02}))      # a dropout: no voltage, no current
        self.assertFalse(cw.plugged({**s, "usb_online": 0}))

    def test_one_dip_or_a_burst_of_readings_is_not_a_weak_charger(self):
        self.assertEqual(self._weak((0, 1.2, -0.7), (20, 1.2, 0.5), (40, 1.2, -0.7)), [[], [], []])
        self.assertEqual(self._weak((0, 1.2, -2.4), (0.5, 1.2, -2.4), (1, 1.2, -2.4)), [[], [], []])

    def test_no_input_keeps_its_longer_hold_and_its_own_name(self):
        got = self._weak(*[(20 * i, 0.0, -0.9) for i in range(4)])
        self.assertEqual(got, [[], [], [], ["no-input"]])
        # a dip to 0 A while the charger changes mode does not count towards the weak-charger time
        self.assertEqual(self._weak((0, 0.0, -0.9), (20, 0.0, -0.9), (40, 1.2, -0.3), (60, 1.2, 0.8)), [[]] * 4)


class RegisterTraces2879(unittest.TestCase):
    """Charger register traces posted on #2879 (2026-12-03): a working replacement unit charging normally in QPH2,
    and the failing-unit markers from the workaround author's table. Typed by hand from the posted values; no
    script from the thread is used. charge-watch reads no charger registers: it reads the charge daemon's log and
    sysfs (status_detailed). Each case is therefore given as what charge-watch would see, with the register values
    carried alongside as unread keys, so these tests also prove that none of them, 0x2769 (CFLY) above all, can
    raise a warning on its own. Reading the registers as daemon/sysfs state is our mapping, not confirmed on a
    headset: 0x26B2=08 as IMP Trigger 1, 0x2707 at 01 (ICL collapsed) as Input OK 0 with ~0 A in."""

    HEALTHY_QPH2 = {"reg_2540": 0x27, "reg_26b2": 0x00, "reg_2707": 0x3c, "reg_2710": 0x80, "reg_2769": 0x05,
                    "reg_2c06": 0x00}
    FAILING_QPH2 = {"reg_2540": 0x27, "reg_26b2": 0x08, "reg_2707": 0x01, "reg_2710": 0xa0, "reg_2769": 0x05,
                    "reg_2c06": 0x24}

    def _run(self, samples, hold=60):
        rules, seen = cw.Rules(hold=hold), []
        for i, s in enumerate(samples):
            seen.append(rules.step({"usb_online": 1, "usb_v": 15.0, "usb_neg_v": 15.0, "soc": 60, "t": 1000 + 20 * i, **s}))
            self.assertTrue(cw.plugged({"usb_online": 1, "usb_v": 15.0, **s}))        # never vacuous: read as plugged in
        return seen

    def test_a_working_unit_in_qph2_is_healthy(self):
        """(a) In QPH2 and charging: 2540=27, 26b2=00, 2707=3c, 2710=80, 2769=05 (the retracted CFLY sign), 2c06=00."""
        daemon = {"src": "daemon", "qph": 2, "usb_cur": 1.5, "fg_cur": 0.8, "chg_stat": "Charging", **self.HEALTHY_QPH2}
        sysfs = {"src": "sysfs", "bat_status": "Charging", "bat_cur": 0.8, "bat_temp": 30.0,
                 "detail": {"Input OK": 1, "IMP Trigger": 0, "QPH2": 1}, **self.HEALTHY_QPH2}
        for s in (daemon, sysfs):
            self.assertEqual([a for a in self._run([s] * 30) if a], [], s["src"])
        self.assertEqual(kinds(replay([dict(qph=2, cur=1.5, soc=60)] * 30)), [])        # through the journal path

    def test_b_qph1_to_qph2_icl_dip_is_healthy(self):
        """(b) The working unit's switch to QPH2: ICL dips and is back at 3c within ~8 ms. A 20 s poll can catch
        it at most once, as one low reading; that must not warn."""
        before = {"src": "daemon", "qph": 1, "usb_cur": 1.5, "fg_cur": 0.8, "chg_stat": "Charging"}
        dip = {"src": "daemon", "qph": 2, "usb_cur": 0.0, "fg_cur": 0.8, "chg_stat": "Charging",
               **self.HEALTHY_QPH2, "reg_2707": 0x01}
        after = {"src": "daemon", "qph": 2, "usb_cur": 1.5, "fg_cur": 0.8, "chg_stat": "Charging", **self.HEALTHY_QPH2}
        self.assertEqual([a for a in self._run([before] * 3 + [dip] + [after] * 20) if a], [])
        dip_sys = {"src": "sysfs", "bat_status": "Charging", "bat_cur": 0.8, "bat_temp": 30.0,
                   "detail": {"Input OK": 0, "IMP Trigger": 0, "QPH2": 1}}
        ok_sys = {**dip_sys, "detail": {"Input OK": 1, "IMP Trigger": 0, "QPH2": 1}}
        self.assertEqual([a for a in self._run([ok_sys] * 3 + [dip_sys] + [ok_sys] * 20) if a], [])
        self.assertEqual(kinds(replay([OK] * 3 + [dict(qph=2, cur=0.0, soc=60)] + [dict(qph=2, cur=1.5, soc=60)] * 20)), [])

    def test_c_failing_unit_is_the_qph2_fault(self):
        """(c) The failing unit per the workaround author's table: 2c06=20 then 24, 2710=a0, 26b2=08, 2707 walking
        down to 01 within ~140 ms of entering QPH2, and staying there."""
        sysfs = {"src": "sysfs", "bat_status": "Discharging", "bat_cur": -0.5, "bat_temp": 30.0,
                 "detail": {"Input OK": 0, "IMP Trigger": 1, "QPH2": 1}, **self.FAILING_QPH2}
        first = {**sysfs, "reg_2c06": 0x20}
        act = self._run([first] + [sysfs] * 5)[-1]
        self.assertIn("stuck", act); self.assertNotIn("no-input", act)
        no_qph2_field = {**sysfs, "detail": {"Input OK": 0, "IMP Trigger": 1}}       # drivers without a QPH2 line
        self.assertIn("stuck", self._run([no_qph2_field] * 6)[-1])
        daemon = {"src": "daemon", "qph": 2, "usb_cur": 0.0, "fg_cur": -0.5, "chg_stat": "Not charging",
                  **self.FAILING_QPH2}
        self.assertIn("stuck", self._run([daemon] * 6)[-1])
        self.assertEqual(kinds(replay([OK] * 3 + [dict(qph=2, cur=0.0, fg_cur=-0.5, soc=60, stat="Not charging")] * 10))[0],
                         "stuck")

    def test_cfly_bit_alone_never_warns(self):
        """0x2769=05 sits in both the healthy and the failing traces, so it cannot tell them apart: whatever the
        other values, adding or removing it changes nothing."""
        for case in (self.HEALTHY_QPH2, self.FAILING_QPH2):
            healthy = {"src": "daemon", "qph": 2, "usb_cur": 1.5, "fg_cur": 0.8, "chg_stat": "Charging"}
            with_bit = self._run([{**healthy, **case, "reg_26b2": 0, "reg_2707": 0x3c}] * 10)
            without = self._run([healthy] * 10)
            self.assertEqual(with_bit, without)
            self.assertEqual([a for a in with_bit if a], [])


class Sysfs(unittest.TestCase):
    def test_read_and_status(self):
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, soc=42, status="Discharging", online=1, volts=5_000_000, bat_ua=-700_000)
            s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
            self.assertEqual((s["soc"], s["bat_status"], s["usb_online"]), (42, "Discharging", 1))   # the gauge, not the chip
            self.assertAlmostEqual(s["usb_neg_v"], 5.0); self.assertAlmostEqual(s["bat_cur"], -0.7)
            self.assertEqual(s["detail"]["Input OK"], 1); self.assertAlmostEqual(s["bat_temp"], 30.0)
            cw.latest_daemon_sample = lambda: None  # no journal in the test
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cw.main(["status", "--json", "--sysfs", d])
            r = json.loads(out.getvalue())
            self.assertEqual(rc, 1)
            self.assertIn("discharge", r["verdict"]); self.assertIn("slow", r["verdict"])


class Aicl50mA(unittest.TestCase):
    """One tester's #2879 signature (comment 7223902695): pm8550b-charger/aicl_state 66560 with its online 0 while a
    bank is attached. Read-only, named as a likely match, and skipped quietly where the attribute is missing."""
    LINK = "https://github.com/ValveSoftware/SteamOS/issues/2879#issuecomment-7223902695"

    def status(self, d):
        cw.latest_daemon_sample = lambda: None  # no journal in the test
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cw.main(["status", "--json", "--sysfs", d])
        return rc, json.loads(out.getvalue())

    def report_pattern(self, aicl, **kw):
        root = tempfile.mkdtemp()
        fx.headset(root, aicl=aicl, **kw)
        return cw.diagnose([("plugged in", cw.facts(cw.collect(root)))], user_plugged=True)

    def test_match(self):
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, soc=40, status="Discharging", bat_ua=-300_000, aicl=(66560, 0))
            s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
            self.assertEqual((s["aicl_state"], s["chg_online"]), (66560, 0))
            self.assertEqual(cw.likely(s), "aicl-50ma")
            rc, r = self.status(d)
            self.assertEqual(rc, 1); self.assertIn("no-input", r["verdict"])
            self.assertEqual(r["likely"]["id"], "aicl-50ma")
            text = r["likely"]["text"]
            self.assertIn(self.LINK, text); self.assertIn("one tester", text)
            for need in ("Developer Mode", "sudo", "unsigned kernel module"):
                self.assertIn(need, text)
        self.assertEqual(self.report_pattern((66560, 0), bat_ua=-300_000), "aicl-50ma")
        self.assertIn(self.LINK, cw.FINDINGS["aicl-50ma"][1])

    def test_match_raises_no_input_from_sysfs_alone(self):
        """sysfs-only mode has no input-current reading: the signature by itself is enough for no-input."""
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, soc=40, status="Charging", bat_ua=10_000, aicl=(66560, 0))
            s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
            self.assertEqual(cw.Rules(hold=0, drain_hold=0, slow_hold=0).step(s), ["no-input"])

    def test_daemon_block_carries_it_through_merge(self):
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, aicl=(66560, 0))
            s = cw.merge_sysfs({"t": 1, "src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_cur": 0.05},
                               cw.read_sysfs(d, run_dir=os.path.join(d, "none")))
            self.assertEqual(cw.likely(s), "aicl-50ma")

    def test_non_match(self):
        for aicl in ((66560, 1), (12345, 0), (0, 0)):
            with tempfile.TemporaryDirectory() as d:
                fx.sysfs(d, soc=60, aicl=aicl)
                s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
                self.assertIsNone(cw.likely(s), aicl)
                rc, r = self.status(d)
                self.assertEqual((rc, r["verdict"], r["likely"]), (0, ["ok"], None), aicl)
            self.assertEqual(self.report_pattern(aicl), "charging", aicl)
        # the signature with nothing attached is not this fault: nothing seen stays "not detected"
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, online=0, aicl=(66560, 0))
            rc, r = self.status(d)
            self.assertFalse(r["plugged"]); self.assertIsNone(r["likely"])
        self.assertEqual(self.report_pattern((66560, 0), online=0, partner=False), "not-detected")

    def test_attribute_absent_or_unreadable(self):
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, soc=60)                                         # no pm8550b-charger at all
            s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
            self.assertNotIn("aicl_state", s); self.assertIsNone(cw.likely(s))
            self.assertEqual(self.status(d)[1]["verdict"], ["ok"])
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, soc=60, aicl=(66560, 0))
            os.unlink(os.path.join(d, "pm8550b-charger/aicl_state"))   # the charger is there, the attribute isn't
            s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
            self.assertNotIn("aicl_state", s); self.assertIsNone(cw.likely(s))
        if os.geteuid() != 0:
            with tempfile.TemporaryDirectory() as d:
                fx.sysfs(d, soc=60, aicl=(66560, 0))
                os.chmod(os.path.join(d, "pm8550b-charger/aicl_state"), 0)
                s = cw.read_sysfs(d, run_dir=os.path.join(d, "none"))
                self.assertNotIn("aicl_state", s)
                self.assertEqual(self.status(d)[1]["verdict"], ["ok"])
        self.assertEqual(self.report_pattern(None), "charging")

    def test_alert_writes_the_note_but_never_speaks_it(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cw.alert("no-input", mode="print", note=cw.LIKELY["aicl-50ma"])
        self.assertIn(self.LINK, out.getvalue())
        self.assertNotIn("2879", cw.SPOKEN["no-input"])


class RunDir(unittest.TestCase):
    def test_typec_contract_and_ac_status(self):
        with tempfile.TemporaryDirectory() as d:
            fx.sysfs(d, online=0)
            run = os.path.join(d, "run"); os.makedirs(run)
            for n, v in (("ac_status", "Connected"), ("typec_contract", "Valid=1, Voltage=9000mV, Current=3000mA")):
                with open(os.path.join(run, n), "w") as f:
                    f.write(v + "\n")
            s = cw.read_sysfs(d, run_dir=run)
            self.assertEqual(s["usb_online"], 1); self.assertAlmostEqual(s["usb_neg_v"], 9.0)


class Alert(unittest.TestCase):
    def test_chime_is_a_valid_wav(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.wav"); cw.chime_wav(p)
            with wave.open(p) as w:
                self.assertGreater(w.getnframes(), 5000); self.assertEqual(w.getnchannels(), 1)

    def test_print_mode_never_touches_audio(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cw.alert("stuck", mode="print")
        self.assertIn("stuck", out.getvalue())


class RunLoop(unittest.TestCase):
    """`charge-watch run` against a stub journalctl on PATH that logs a stuck charger, in the real line order."""

    def test_run_warns_on_a_live_stuck_journal(self):
        import subprocess, time as _t
        with tempfile.TemporaryDirectory() as d:
            now = _t.time()
            data = os.path.join(d, "journal.json")
            with open(data, "w") as f:
                f.write(fx.journal([dict(qph=2, cur=-0.02, fg_cur=-1.0, soc=70, stat="Not charging")] * 8, t0=now))
            stub = os.path.join(d, "journalctl")
            with open(stub, "w") as f:
                f.write("#!/bin/sh\n"
                        f'case "$*" in *-f*) cat "{data}"; sleep 9 ;; *) echo "---- Current State ----" ;; esac\n')
            os.chmod(stub, 0o755)
            env = dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", ""), XDG_STATE_HOME=d, XDG_CONFIG_HOME=d)
            script = os.path.join(os.path.dirname(HERE), "charge_watch.py")
            try:
                out = subprocess.run([sys.executable, script, "run", "--alert", "print", "--sysfs", os.path.join(d, "none")],
                                     env=env, capture_output=True, text=True, timeout=8).stdout
            except subprocess.TimeoutExpired as e:
                out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            self.assertIn("charge daemon journal", out)
            self.assertIn("stuck:", out)
            self.assertTrue(os.path.exists(os.path.join(d, "charge-watch", "events.jsonl")))


LOW_UNPLUGGED = dict(online=0, usb_v=0.0, neg_v=0.0, cur=0.0, fg_cur=-1.1, stat="Not charging")



# Synthetic status blocks in the SteamOS-beta layout, which adds BAT TEMP and CHG TEMP lines. The numbers are made
# up; the sequences follow the real-world logs shared on SteamOS #2879 (2026-11-28).
HEAT_LINE = "Too warm for full charging managed with the fuel gauge prescription"
EARLY = ("Write 1200000 to /sys/class/power_supply/pm8550b-charger/constant_charge_current failed on -1",
         "QPH2 dropout #1: USB 3.70 V -0.01 A (contract 15.0 V 3.00 A); FG Cur 1.10 A; holding off QPH2 60 s",
         "Exiting QPH2 - USB Voltage Drop")


def beta_block(online=1, usb_v=14.8, cur=1.6, stat="Charging", fg_cur=1.0, soc=60, qph=2, pmic=35.0, fg=33.0,
               hot=0, temps=True):
    neg_v = 15.0 if online else 0.0
    lines = ["---- Current State ----",
             f"USB({online}) - V: {usb_v:4.1f}, Neg: {neg_v:4.1f};  Cur: {cur:5.2f}, Neg:  3.0;  Type: C PD [PD_PPS]",
             f"CHG({online}) - V:  8.2, Flt:  8.8;  Cur: {fg_cur:5.2f}, Lim:  1.2;  Stat: {stat}",
             f"FG INT - V: 8.200;            Cur: {fg_cur:5.2f};             SOC: {soc:3d} %",
             f"QPH({qph}) - Sel: {qph}; Load: 0xE",
             "CHG HW - 0x07 Enabled; OC: 0, OV: 0, ST: 0"]
    if temps:
        lines += [f"BAT TEMP - PMIC: {pmic:5.1f} C;  FG: {fg:5.1f} C",
                  f"CHG TEMP - 0x0101 OK: 1/1, CHG: 0/0, SMB: 0/0, WLS: 0/0, USB: 0/0, Cold: 0/0, Hot: {hot}/0, WarmCool: 0"]
    return lines + ["BCL(1): l0=3600 l1=3600 [00000000 00000000 00000000]"]


def replay_beta(steps, **kw):
    """steps: a list of dicts for beta_block(), or ('line', text) for a lone daemon line, one every 20 s."""
    t0, out = 1_800_000_000.0, []
    for i, st in enumerate(steps):
        t = t0 + 20 * i
        lines = [st[1]] if isinstance(st, tuple) else beta_block(**st)
        out += [json.dumps({"t": t + j * 0.001, "line": "deckard_charge_daemon[1]: " + l}) for j, l in enumerate(lines)]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        f.write("\n".join(out) + "\n")
    args = ["replay", f.name, "--json"] + sum(([f"--{k}", str(v)] for k, v in kw.items()), [])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cw.main(args)
    os.unlink(f.name)
    return json.loads(buf.getvalue())


def at(r, i):
    """Alerts at or after step i."""
    return [a for a in r["alerts"] if a["t"] >= 1_800_000_000.0 + 20 * i]


class Heat(unittest.TestCase):
    """Card 2: heat is said as heat, not as the QPH2 bug, and only where it is the cause. Card 3: the beta's lines."""

    def test_temperature_lines_parse(self):
        s = list(cw.samples_from_lines([(1.0, "deckard_charge_daemon[1]: " + l) for l in beta_block(pmic=41.5, fg=39.2, hot=1)]))
        self.assertEqual(len(s), 1); s = s[0]
        self.assertAlmostEqual(s["pmic_temp"], 41.5); self.assertAlmostEqual(s["fg_temp"], 39.2)
        self.assertTrue(s["chg_hot"]); self.assertAlmostEqual(cw.battery_temp(s), 39.2)
        s = list(cw.samples_from_lines([(1.0, "deckard_charge_daemon[1]: " + l) for l in beta_block()]))[0]
        self.assertFalse(s.get("chg_hot")); self.assertFalse(s.get("heat")); self.assertFalse(s.get("early"))

    def test_heat_string_matches_loosely(self):
        for line in (HEAT_LINE, HEAT_LINE.lower(), "Too hot for full charging managed with the fuel gauge prescription",
                     "too warm for full charging, managed by fuel gauge prescription", "Battery too warm: charge reduced",
                     "JEITA warm: reduced charge current", "Battery over-temp, charging paused"):
            self.assertTrue(cw.EVENTS["heat"].search(line), line)
        for line in ("BAT TEMP - PMIC:  25.4 C;  FG:  24.2 C", beta_block()[-2], "QPH(2) - Sel: 2; Load: 0xE",
                     "Exiting QPH2 - USB Voltage Drop", "aicl_complete 0"):
            self.assertFalse(cw.EVENTS["heat"].search(line) and not cw.STATUS_LINE.search(line), line)

    def test_early_sign_strings(self):
        for line in EARLY:
            self.assertTrue(cw.EVENTS["early"].search(line), line)
        self.assertFalse(cw.EVENTS["early"].search("Open /sys/kernel/debug/dri/0/bcl_throttle_accum failed on -1"))

    def test_heat_line_alone_with_power_coming_in_is_hot(self):
        # The heat line, no temperature readings (a daemon without BAT TEMP), the charger paused, input flowing.
        paused = dict(cur=0.6, stat="Not charging", fg_cur=0.0, qph=1, temps=False)
        r = replay_beta([("line", HEAT_LINE)] + [paused] * 6)
        self.assertEqual(kinds(r), ["hot"])
        self.assertIn(cw.HOT_DETAIL, r["alerts"][0]["notes"])
        self.assertEqual([e["event"] for e in r["events"]], ["heat-line"])

    def test_hot_reading_with_power_coming_in_is_hot(self):
        r = replay_beta([dict(cur=0.6, stat="Not charging", fg_cur=0.0, qph=1, pmic=46.0, fg=44.0)] * 6)
        self.assertEqual(kinds(r), ["hot"])
        self.assertIn("not the charger bug", cw.MESSAGES["hot"]); self.assertIn("too hot", cw.MESSAGES["hot"])

    def test_chip_hot_flag_counts(self):
        self.assertEqual(kinds(replay_beta([dict(cur=0.6, stat="Not charging", fg_cur=0.0, qph=1, pmic=39.0, hot=1)] * 6)),
                         ["hot"])

    def test_heat_line_at_a_cool_daemon_start_is_quiet(self):
        # The beta says the heat line at every daemon start; with cool readings it is not a cause.
        self.assertEqual(kinds(replay_beta([("line", HEAT_LINE)] + [dict(pmic=36.0, fg=34.0)] * 20)), [])
        paused = dict(cur=0.4, stat="Not charging", fg_cur=0.0, qph=1, pmic=37.0, fg=35.0)    # a charge limit
        self.assertEqual(kinds(replay_beta([("line", HEAT_LINE)] + [paused] * 10)), [])

    def test_hot_with_no_input_is_the_input_failing(self):
        # One reading of a #2879 log: heat stopped it. The input fell to 0 A while cool; the heat came after, from the
        # game running on the battery. Heat does not cut the input: 'stuck', with a written note that it is hot too.
        steps = [("line", HEAT_LINE)] + [dict(pmic=36.0, fg=34.0)] * 10
        steps += [dict(cur=-0.02, stat="Not charging", fg_cur=-2.6, soc=60 - i, pmic=36.5 + 1.5 * i, fg=34.0 + 1.2 * i)
                  for i in range(10)]
        r = replay_beta(steps)
        k = kinds(r)
        self.assertNotIn("hot", k); self.assertEqual(k[0], "stuck")
        self.assertGreaterEqual(r["alerts"][0]["t"], 1_800_000_000.0 + 20 * 11)
        late = [a for a in r["alerts"] if a["alert"] == "stuck" and cw.battery_temp(a["sample"]) >= 42]
        self.assertTrue(late)
        self.assertTrue(any("The battery is hot too" in n for n in late[-1].get("notes", [])))
        self.assertFalse(any("hot too" in n for n in r["alerts"][0].get("notes", [])))      # still cool at the first

    def test_heat_line_before_a_voltage_drop(self):
        # One #2879 boot in shape: the heat line at start, charging, then the input
        # collapses (a failed write, a QPH2 dropout, 'USB Voltage Drop'), ~30 s with USB offline, charging again
        # for minutes, then the input stays at 0 A. The early signs are kept and named; it is 'stuck', not 'hot'.
        steps = [("line", HEAT_LINE)] + [dict(pmic=35.0)] * 5
        steps += [("line", l) for l in EARLY]
        steps += [dict(online=0, usb_v=1.5, cur=-0.02, stat="Discharging", fg_cur=-1.5, qph=1)] * 2
        steps += [dict(pmic=36.0)] * 12                                                          # 4 min charging
        stop = len(steps)
        steps += [dict(cur=-0.02, stat="Not charging", fg_cur=-2.5, soc=58, pmic=37.0)] * 6
        r = replay_beta(steps)
        self.assertEqual([e["event"] for e in r["events"]], ["heat-line"] + ["early-sign"] * 3)
        self.assertEqual(r["alerts"][0]["t"] >= 1_800_000_000.0 + 20 * stop, True)         # nothing while it charged
        k = kinds(r)
        self.assertIn("stuck", k); self.assertNotIn("hot", k)
        notes = next(a for a in r["alerts"] if a["alert"] == "stuck")["notes"]
        self.assertTrue(any(n.startswith("Early sign at") and "Write 1200000" in n for n in notes), notes)

    def test_early_signs_end_with_a_long_unplug(self):
        steps = [dict()] * 3 + [("line", l) for l in EARLY] + [dict(online=0, usb_v=0.0, cur=0.0, qph=1)] * 4
        steps += [dict()] * 3 + [dict(cur=-0.02, stat="Not charging", fg_cur=-2.0)] * 6
        notes = next(a for a in replay_beta(steps)["alerts"] if a["alert"] == "stuck").get("notes", [])
        self.assertFalse(any(n.startswith("Early sign") for n in notes))       # 80 s unplugged: a new plug-in

    def test_short_replugs_keep_the_hold(self):
        # Another boot of that log in shape: reseats every ~40 s into chargers that never charge; the 60 s hold used to
        # restart at each one, so nothing was ever said.
        stuck = dict(cur=0.0, stat="Not charging", fg_cur=-2.0)
        off = dict(online=0, usb_v=0.0, cur=0.0, stat="Discharging", fg_cur=-2.0, qph=1)
        r = replay_beta([stuck, stuck, off, stuck, stuck, off, stuck, stuck, off, stuck, stuck])
        self.assertIn("stuck", kinds(r))
        long_off = [stuck, stuck] + [off] * 4 + [stuck, stuck] + [off] * 4 + [stuck, stuck]   # 80 s away: start over
        self.assertNotIn("stuck", kinds(replay_beta(long_off)))

    def test_charging_status_while_unplugged_is_not_ok(self):
        # The chip can say 'Stat: Charging' while USB reads offline (#2879): no false 'Charging again'.
        stuck = dict(cur=0.0, stat="Not charging", fg_cur=-2.0)
        ghost = dict(online=0, usb_v=0.0, cur=0.0, stat="Charging", fg_cur=-2.0, qph=1)
        k = kinds(replay_beta([stuck] * 5 + [ghost] * 2 + [stuck] * 2))
        self.assertIn("stuck", k); self.assertNotIn("ok", k)

    def test_shutdown_still_fires_on_a_warm_stuck_headset(self):
        stuck = dict(cur=0.0, stat="Not charging", fg_cur=-3.0, soc=8, pmic=47.0, fg=45.0)
        k = kinds(replay_beta([stuck] * 12, **{"shutdown-at": 10, "countdown": 60}))
        self.assertEqual(k[0], "stuck"); self.assertIn("shutdown-warn", k); self.assertEqual(k[-1], "poweroff")
        self.assertNotIn("hot", k)


class Shutdown(unittest.TestCase):
    def test_off_by_default(self):
        k = kinds(replay([dict(LOW_UNPLUGGED, soc=3)] * 20))
        self.assertNotIn("poweroff", k); self.assertNotIn("shutdown-warn", k)

    def test_low_and_not_charging_warns_then_powers_off(self):
        r = replay([dict(LOW_UNPLUGGED, soc=4)] * 20, **{"shutdown-at": 5, "countdown": 60})
        k = kinds(r)
        self.assertEqual(k, ["shutdown-warn", "poweroff"])
        t = [a["t"] - 1_800_000_000.0 for a in r["alerts"]]
        self.assertGreaterEqual(t[0], 60)               # held 60 s first
        self.assertGreaterEqual(t[1] - t[0], 60)        # then the whole countdown
        self.assertLess(r["samples"], 20)               # replay stops where the headset would be off

    def test_plugged_in_but_stuck_also_counts(self):
        k = kinds(replay([dict(qph=2, cur=0.0, fg_cur=-1.0, soc=5, stat="Not charging")] * 20, **{"shutdown-at": 5}))
        self.assertIn("stuck", k); self.assertEqual(k[-1], "poweroff")

    def test_charging_cancels_the_countdown(self):
        low = [dict(LOW_UNPLUGGED, soc=4)] * 5                       # warn at 80 s, deadline 140 s
        good = [dict(qph=1, cur=1.5, fg_cur=0.8, soc=4)] * 5
        k = kinds(replay(low + good, **{"shutdown-at": 5, "countdown": 60}))
        self.assertIn("shutdown-warn", k); self.assertIn("shutdown-cancel", k); self.assertNotIn("poweroff", k)

    def test_charging_slowly_at_low_battery_is_left_alone(self):
        k = kinds(replay([dict(qph=1, cur=0.6, fg_cur=0.2, soc=3)] * 20, **{"shutdown-at": 5}))
        self.assertNotIn("shutdown-warn", k)

    def test_above_threshold_is_left_alone(self):
        self.assertEqual(kinds(replay([dict(LOW_UNPLUGGED, soc=6)] * 20, **{"shutdown-at": 5})), [])

    def test_settings_validate_shutdown_at(self):
        a = cw.argparse.Namespace(shutdown_at=None)
        self.assertIsNone(cw.settings(a, {"shutdown_at": 0})["shutdown_at"])
        self.assertEqual(cw.settings(a, {"shutdown_at": "5"})["shutdown_at"], 5)
        self.assertIsNone(cw.settings(a, {"shutdown_at": 60})["shutdown_at"])     # out of range: off, not a crash
        self.assertEqual(cw.settings(cw.argparse.Namespace(shutdown_at=3), {"shutdown_at": 5})["shutdown_at"], 3)


class Escalation(unittest.TestCase):
    def test_repeats_faster_when_low(self):
        bad = dict(qph=2, cur=0.0, fg_cur=-1.0, stat="Not charging")
        high = kinds(replay([dict(bad, soc=60)] * 30, repeat=60, **{"repeat-low": 30}))
        low = kinds(replay([dict(bad, soc=10)] * 30, repeat=60, **{"repeat-low": 30}))
        self.assertGreater(low.count("stuck"), high.count("stuck"))

    def test_push_gate(self):
        g = cw.PushGate(600)
        self.assertTrue(g.allow(0, "stuck")); self.assertFalse(g.allow(60, "stuck")); self.assertTrue(g.allow(600, "stuck"))
        self.assertTrue(g.allow(601, "ok")); self.assertTrue(g.allow(602, "stuck"))   # a new episode pushes at once
        self.assertTrue(g.allow(603, "poweroff"))


def _stub(d, name, body):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        f.write("#!/bin/sh\n" + body + "\n")
    os.chmod(p, 0o755)
    return p


class Loudness(unittest.TestCase):
    def _with_wpctl(self, answer, floor):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "calls")
            _stub(d, "wpctl", f'echo "$*" >> "{log}"; case "$1" in get-volume) echo "{answer}";; esac')
            old = os.environ["PATH"]; os.environ["PATH"] = d + os.pathsep + old
            try:
                with cw.Loud(floor):
                    pass
            finally:
                os.environ["PATH"] = old
            with open(log) as f:
                return [l.split()[0] + " " + l.split()[-1] for l in f.read().split("\n") if l]

    def test_raises_and_unmutes_then_restores(self):
        calls = self._with_wpctl("Volume: 0.30 [MUTED]", 0.8)
        self.assertEqual(calls, ["get-volume @DEFAULT_AUDIO_SINK@", "set-mute 0", "set-volume 0.80",
                                 "set-volume 0.30", "set-mute 1"])

    def test_leaves_loud_volume_alone(self):
        self.assertEqual(self._with_wpctl("Volume: 0.95", 0.8), ["get-volume @DEFAULT_AUDIO_SINK@"])

    def test_floor_zero_never_touches_volume(self):
        with tempfile.TemporaryDirectory() as d:
            _stub(d, "wpctl", f'touch "{d}/touched"')
            old = os.environ["PATH"]; os.environ["PATH"] = d + os.pathsep + old
            try:
                with cw.Loud(0):
                    pass
            finally:
                os.environ["PATH"] = old
            self.assertFalse(os.path.exists(os.path.join(d, "touched")))

    def test_alarm_is_longer_and_louder_than_ok(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a.wav"), os.path.join(d, "b.wav")
            cw.chime_wav(a, "warn", beeps=3); cw.chime_wav(b, "ok")
            with wave.open(a) as w, wave.open(b) as v:
                self.assertGreater(w.getnframes(), 3 * v.getnframes())


class Push(unittest.TestCase):
    def setUp(self):
        import http.server, threading
        self.got = []
        got = self.got

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                got.append((self.path, dict(self.headers), self.rfile.read(n).decode()))
                self.send_response(200); self.end_headers()

            def log_message(self, *a):
                pass
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()

    def test_ntfy_discord_webhook(self):
        cfg = {"push": {"ntfy": self.url + "/my-topic", "discord": self.url + "/dc", "webhook": self.url + "/wh"}}
        res = cw.push("stuck", cw.MESSAGES["stuck"], cfg, soc=40)
        self.assertEqual(res, {"ntfy": "ok", "discord": "ok", "webhook": "ok"})
        by = {p: (h, b) for p, h, b in self.got}
        self.assertEqual(by["/my-topic"][0]["Priority"], "urgent")
        self.assertIn("40 %", by["/my-topic"][1])
        self.assertIn("charger stuck", json.loads(by["/dc"][1])["content"])
        self.assertEqual(json.loads(by["/wh"][1])["kind"], "stuck")

    def test_calm_kinds_are_not_urgent(self):
        cw.push("ok", cw.MESSAGES["ok"], {"push": {"ntfy": self.url + "/t"}})
        self.assertEqual(self.got[0][1]["Priority"], "default")

    def test_pushover_form(self):
        sent = []
        orig = cw._post
        cw._post = lambda url, data, headers, timeout=10: sent.append((url, data)) or 200
        try:
            cw.push("poweroff", "x", {"push": {"pushover_user": "u", "pushover_token": "k"}})
        finally:
            cw._post = orig
        self.assertIn("api.pushover.net", sent[0][0]); self.assertIn(b"priority=1", sent[0][1])

    def test_a_dead_service_never_raises(self):
        res = cw.push("stuck", "x", {"push": {"ntfy": "http://127.0.0.1:9/nothing"}})
        self.assertNotEqual(res["ntfy"], "ok")

    def test_nothing_configured_sends_nothing(self):
        self.assertEqual(cw.push("stuck", "x", {}), {}); self.assertEqual(self.got, [])


class PowerOffLoop(unittest.TestCase):
    """`run --shutdown-at 5` on a stub journal of a battery at 4 % and not charging: it must run the power-off
    command (a stub here; CHARGE_WATCH_POWEROFF and PATH both point at it, so nothing real can power off)."""

    def _env(self, d):
        marker = os.path.join(d, "powered-off")
        off = _stub(d, "fake-poweroff", f'touch "{marker}"')
        _stub(d, "systemctl", f'touch "{marker}.systemctl"'); _stub(d, "pkexec", f'touch "{marker}.pkexec"')
        env = dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", ""), XDG_STATE_HOME=d,
                   XDG_CONFIG_HOME=d, CHARGE_WATCH_POWEROFF=off)
        return env, marker

    def _live_journal(self, d, blocks, every):
        """A stub journalctl that, with -f, prints one block every `every` s of real time, stamped with real time."""
        lines = [l.split(": ", 1)[1] for kw in blocks for l in fx.block(**kw)]
        stub = os.path.join(d, "journalctl")
        with open(stub, "w") as f:
            f.write(f"""#!{sys.executable}
import json, sys, time
if "-f" not in sys.argv:
    print("---- Current State ----"); sys.exit(0)
lines = {lines!r}
for i in range(0, len(lines), 6):
    for l in lines[i:i + 6]:
        print(json.dumps({{"__REALTIME_TIMESTAMP": str(int(time.time() * 1e6)), "MESSAGE": l}}), flush=True)
    time.sleep({every})
time.sleep(30)
""")
        os.chmod(stub, 0o755)

    def _run(self, env, d, extra, timeout):
        """Startup grace off: a CI runner may have booted under five minutes ago, and the grace counts from boot."""
        import subprocess
        script = os.path.join(os.path.dirname(HERE), "charge_watch.py")
        try:
            return subprocess.run([sys.executable, script, "run", "--alert", "print", "--sysfs", os.path.join(d, "none")]
                                  + ["--startup-grace", "0"] + extra, env=env, capture_output=True, text=True, timeout=timeout).stdout
        except subprocess.TimeoutExpired as e:
            return (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")

    def test_run_powers_off_after_real_hold_and_countdown(self):
        import time as _t
        with tempfile.TemporaryDirectory() as d:
            env, marker = self._env(d)
            self._live_journal(d, [dict(LOW_UNPLUGGED, soc=4)] * 30, every=0.5)
            t0 = _t.monotonic()
            self._run(env, d, ["--shutdown-at", "5", "--shutdown-hold", "2", "--countdown", "2"], timeout=10)
            self.assertTrue(os.path.exists(marker))
            self.assertFalse(os.path.exists(marker + ".systemctl"))
            with open(os.path.join(d, "charge-watch", "events.jsonl")) as f:
                ev = [json.loads(l) for l in f]
            off = [e for e in ev if e.get("event") == "poweroff" and e.get("command")]
            self.assertEqual(len(off), 1)
            warn = [e["t"] for e in ev if e.get("alert") == "shutdown-warn"]
            self.assertGreaterEqual(off[0]["t"] - warn[0], 2)        # the countdown really elapsed

    def test_old_journal_lines_cannot_power_off(self):
        """The v2 review's case: a journal whose timestamps span minutes but arrives all at once (a replay at
        start-up) must not count as minutes of low battery."""
        import time as _t
        with tempfile.TemporaryDirectory() as d:
            env, marker = self._env(d)
            data = os.path.join(d, "journal.json")
            with open(data, "w") as f:
                f.write(fx.journal([dict(LOW_UNPLUGGED, soc=4)] * 30, t0=_t.time() - 600))
            _stub(d, "journalctl", f'case "$*" in *-f*) cat "{data}"; sleep 9 ;; *) echo "---- Current State ----" ;; esac')
            self._run(env, d, ["--shutdown-at", "5", "--countdown", "1"], timeout=6)
            self.assertFalse(os.path.exists(marker))

    def test_test_shutdown_never_powers_off(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            env, marker = self._env(d)
            script = os.path.join(os.path.dirname(HERE), "charge_watch.py")
            out = subprocess.run([sys.executable, script, "test-shutdown", "--alert", "print"],
                                 env=env, capture_output=True, text=True, timeout=10).stdout
            self.assertIn("nothing powered off", out)
            self.assertFalse(any(os.path.exists(marker + x) for x in ("", ".systemctl", ".pkexec")))


class GuardTiming(unittest.TestCase):
    """ShutdownGuard against explicit processing times (`now`), as the live loop feeds it."""

    def s(self, **kw):
        return {"t": 0, "src": "daemon", "soc": kw.pop("soc", 4), "fg_cur": kw.pop("fg_cur", -1.0), **kw}

    def feed(self, g, times, **kw):
        out = []
        for n in times:
            out += [(n, k) for k in g.step(self.s(**kw), now=n)]
        return out

    def test_sleep_gap_restarts_instead_of_powering_off(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60)
        got = self.feed(g, range(0, 81, 20))                      # warns at 60 s
        self.assertEqual([k for _, k in got], ["shutdown-warn"])
        got = self.feed(g, [80 + 600])                             # wakes 10 min later
        self.assertEqual(got, [])                                  # no instant power-off
        got = self.feed(g, range(700, 900, 20))
        self.assertEqual([k for _, k in got], ["shutdown-warn", "poweroff"])   # a fresh hold + countdown

    def test_stale_then_fresh_sample_skips_nothing(self):
        g = cw.ShutdownGuard(5, hold=60)
        self.assertEqual(self.feed(g, [0, 7200]), [])

    def test_flapping_current_does_not_cancel_or_block(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60)
        got = []
        for i, n in enumerate(range(0, 400, 20)):
            got += [k for k in g.step(self.s(fg_cur=0.2 if i % 3 == 2 else -1.0), now=n)]
        self.assertIn("poweroff", got); self.assertNotIn("shutdown-cancel", got)

    def test_lasting_charge_cancels(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=120)
        got = self.feed(g, range(0, 81, 20)) + self.feed(g, range(100, 200, 20), fg_cur=0.5)
        self.assertEqual([k for _, k in got], ["shutdown-warn", "shutdown-cancel"])

    def test_status_charging_with_negative_current_is_left_alone(self):
        g = cw.ShutdownGuard(5, hold=0, countdown=0)
        self.assertEqual(self.feed(g, range(0, 300, 20), bat_status="Charging"), [])

    def test_positive_sysfs_current_is_left_alone(self):
        g = cw.ShutdownGuard(5, hold=0, countdown=0)
        self.assertEqual(self.feed(g, range(0, 300, 20), bat_cur=0.4), [])

    def test_failed_poweroff_retries(self):
        g = cw.ShutdownGuard(5, hold=0, countdown=20)
        got = [k for _, k in self.feed(g, [0, 20])]
        self.assertEqual(got, ["shutdown-warn", "poweroff"])
        g.failed(20)
        self.assertEqual([k for _, k in self.feed(g, [30, 40])], ["poweroff"])


class StartupGraceAndCancel(unittest.TestCase):
    """The first minutes after boot never power off, and the person can cancel a countdown."""
    s, feed = GuardTiming.s, GuardTiming.feed

    def test_no_shutdown_inside_the_startup_grace(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60, grace=300, booted_at=0)
        got = self.feed(g, range(0, 500, 10))
        self.assertEqual([k for _, k in got], ["shutdown-warn", "poweroff"])
        self.assertGreaterEqual(got[0][0], 360)          # the hold only starts once the grace is over

    def test_grace_counts_from_boot_not_from_the_first_sample(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60, grace=300, booted_at=0)
        got = self.feed(g, range(1000, 1100, 10))       # started long after boot: no grace left
        self.assertEqual(got[0], (1060, "shutdown-warn"))

    def test_replay_has_no_grace_unless_asked(self):
        low = [dict(LOW_UNPLUGGED, soc=4)] * 30
        plain = replay(low, **{"shutdown-at": 5})
        graced = replay(low, **{"shutdown-at": 5, "startup-grace": 120})
        t0 = lambda r: r["alerts"][0]["t"] - 1_800_000_000.0
        self.assertEqual(kinds(plain)[0], "shutdown-warn"); self.assertEqual(kinds(graced)[0], "shutdown-warn")
        self.assertGreaterEqual(t0(graced) - t0(plain), 100)

    def test_cancel_stops_the_countdown_and_holds_while_still_low(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60)
        got = self.feed(g, range(0, 61, 20))
        self.assertEqual([k for _, k in got], ["shutdown-warn"])
        self.assertEqual(g.hold_off(70), ["shutdown-held"])
        self.assertEqual(self.feed(g, range(80, 600, 20)), [])          # still low, still not charging: quiet

    def test_after_a_cancel_charging_rearms_it(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60)
        self.feed(g, range(0, 61, 20)); g.hold_off(70)
        self.assertEqual(self.feed(g, range(80, 141, 20), fg_cur=0.5), [])   # charged 60 s: re-armed, nothing said
        got = self.feed(g, range(160, 400, 20))                             # the charger gave up again
        self.assertEqual([k for _, k in got], ["shutdown-warn", "poweroff"])

    def test_after_a_cancel_sleep_rearms_it(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60)
        self.feed(g, range(0, 61, 20)); g.hold_off(70)
        got = self.feed(g, range(3000, 3300, 20))                           # woke an hour later, still low
        self.assertEqual([k for _, k in got], ["shutdown-warn", "poweroff"])

    def test_cancel_with_nothing_under_way_does_nothing(self):
        g = cw.ShutdownGuard(5, hold=60)
        self.assertEqual(g.hold_off(0), [])
        self.feed(g, [0], soc=50)
        self.assertEqual(g.hold_off(10), [])
        self.assertEqual(cw.ShutdownGuard(None).hold_off(0), [])
        self.assertFalse(g.held)

    def test_cancel_during_the_hold_also_counts(self):
        g = cw.ShutdownGuard(5, hold=60, countdown=60)
        self.feed(g, [0, 20])
        self.assertEqual(g.hold_off(30), ["shutdown-held"])
        self.assertEqual(self.feed(g, range(40, 400, 20)), [])

    def test_cancel_request_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(cw.take_cancel(d))
            cw.request_cancel(d)
            self.assertTrue(cw.take_cancel(d)); self.assertFalse(cw.take_cancel(d))     # used up
            cw.request_cancel(d)
            self.assertFalse(cw.take_cancel(d, now=time.time() + cw.CANCEL_FRESH + 5))  # stale: dropped
            self.assertFalse(os.path.exists(cw.cancel_path(d)))

    def test_cancel_command(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(cw, "STATE_DIR", d):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cw.main(["cancel"]), 0)
            self.assertTrue(cw.take_cancel(d)); self.assertIn("cancel", out.getvalue())

    def _notify(self, d, body):
        _stub(d, "notify-send", body)
        cw._ACTIONS.clear()
        return unittest.mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ["PATH"]})

    def test_notification_button_leaves_a_cancel_request(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as st:
            with self._notify(d, 'case "$1" in --help) echo "  -A, --action=[NAME=]Text  --wait";; *) echo cancel;; esac'):
                th = cw.offer_cancel("Shutting down in 60 seconds.", 60, state_dir=st)
                self.assertIsNotNone(th); th.join(10)
            cw._ACTIONS.clear()
            self.assertTrue(cw.take_cancel(st))

    def test_dismissed_notification_cancels_nothing(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as st:
            with self._notify(d, 'case "$1" in --help) echo "--action --wait";; *) echo 1;; esac'):
                cw.offer_cancel("x", 60, state_dir=st).join(10)
            cw._ACTIONS.clear()
            self.assertFalse(cw.take_cancel(st))

    def test_old_notify_send_gets_no_button(self):
        with tempfile.TemporaryDirectory() as d:
            with self._notify(d, 'echo "Usage: notify-send [OPTION...] <SUMMARY> [BODY]"'):
                self.assertIsNone(cw.offer_cancel("x", 60))
            cw._ACTIONS.clear()

    def test_settings_startup_grace(self):
        a = cw.argparse.Namespace()
        self.assertEqual(cw.settings(a, {})["startup_grace"], 300)
        self.assertEqual(cw.settings(a, {"startup_grace": 0})["startup_grace"], 0)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cw.settings(a, {"startup_grace": 99999})["startup_grace"], 3600)
            self.assertEqual(cw.settings(a, {"startup_grace": "soon"})["startup_grace"], 300)
        self.assertEqual(cw.settings(cw.argparse.Namespace(startup_grace=60), {"startup_grace": 600})["startup_grace"], 60)

    def test_held_message_is_honest(self):
        m = cw.MESSAGES["shutdown-held"].lower()
        self.assertIn("charger that works", m); self.assertNotIn("protect", m)
        self.assertIn("shutdown-held", cw.TITLES)


T0 = 1_800_000_000.0
# tcpm lines as SteamOS's typec-logger-wrapper.sh logs them (format from the kernel; times made up)
CC_ON = ["[100.000001] CC1: 0 -> 0, CC2: 0 -> 5 [state TOGGLING, polarity 0, connected]",
         "[100.000040] state change TOGGLING -> SNK_ATTACH_WAIT [rev3 NONE_AMS]",
         "[100.000046] pending state change SNK_ATTACH_WAIT -> SNK_DEBOUNCED @ 200 ms [rev3 NONE_AMS]",
         "[100.200070] state change SNK_ATTACH_WAIT -> SNK_DEBOUNCED [delayed 200 ms]"]
VBUS_CAME = ["[100.200075] state change SNK_DEBOUNCED -> SNK_ATTACHED [rev3 NONE_AMS]", "[100.200100] VBUS on"]
CC_OFF = ["[300.000001] CC1: 0 -> 0, CC2: 5 -> 0 [state SNK_DEBOUNCED, polarity 1, disconnected]",
          "[300.020001] state change SNK_DEBOUNCED -> SNK_UNATTACHED [delayed 20 ms]"]
UNPLUGGED = dict(online=0, usb_v=0.0, neg_v=0.0, cur=0.0, fg_cur=-1.1, stat="Not charging", soc=50)


def replay_with_port(blocks, port_lines, **kw):
    """Daemon blocks every 20 s from T0, plus tcpm lines at given offsets: [(seconds after T0, line), …]."""
    rows = [json.loads(x) for x in fx.journal(blocks, fmt="lines").splitlines()]
    rows += [{"t": T0 + dt, "line": line} for dt, line in port_lines]
    rows.sort(key=lambda r: r["t"])
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")
    args = ["replay", f.name, "--json"] + sum(([f"--{k}", str(v)] for k, v in kw.items()), [])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cw.main(args)
    os.unlink(f.name)
    return json.loads(out.getvalue())


class NoPower(unittest.TestCase):
    """A charger the port sees on its CC line, but no VBUS: every other reading says unplugged."""

    def test_charger_seen_but_no_vbus_warns_after_the_hold(self):
        r = replay_with_port([UNPLUGGED] * 12, [(5, l) for l in CC_ON])
        self.assertIn("no-power", kinds(r))
        first = next(a for a in r["alerts"] if a["alert"] == "no-power")
        self.assertGreaterEqual(first["t"] - T0, 65)          # held a whole minute after the CC attach

    def test_a_normal_plug_in_says_nothing(self):
        ok = dict(qph=1, cur=1.5, fg_cur=0.8, soc=50)
        r = replay_with_port([ok] * 12, [(5, l) for l in CC_ON + VBUS_CAME])
        self.assertNotIn("no-power", kinds(r))

    def test_vbus_late_but_inside_the_hold_says_nothing(self):
        lines = [(5, l) for l in CC_ON] + [(40, l) for l in VBUS_CAME]
        r = replay_with_port([UNPLUGGED] * 3 + [dict(qph=1, cur=1.5, fg_cur=0.8, soc=50)] * 9, lines)
        self.assertNotIn("no-power", kinds(r))

    def test_unplugged_with_no_port_lines_says_nothing(self):
        self.assertEqual(kinds(replay_with_port([UNPLUGGED] * 12, [])), [])

    def test_a_pending_line_alone_does_not_arm_it(self):
        r = replay_with_port([UNPLUGGED] * 12, [(5, CC_ON[2])])
        self.assertEqual(kinds(r), [])
        w = cw.PortWatch()
        w.feed(0, CC_ON[2])                       # "pending state change … -> SNK_DEBOUNCED": not there yet
        self.assertIsNone(w.waiting(100))

    def test_unplugging_the_dead_charger_stops_it_quietly(self):
        r = replay_with_port([UNPLUGGED] * 20, [(5, l) for l in CC_ON] + [(150, l) for l in CC_OFF])
        k = kinds(r)
        self.assertIn("no-power", k); self.assertNotIn("ok", k)
        self.assertTrue(all(a["t"] - T0 < 150 for a in r["alerts"] if a["alert"] == "no-power"))

    def test_repeats_like_the_other_severe_warnings(self):
        r = replay_with_port([UNPLUGGED] * 20, [(5, l) for l in CC_ON], repeat=60)
        self.assertGreaterEqual(kinds(r).count("no-power"), 3)

    def test_full_battery_is_left_alone(self):
        self.assertEqual(kinds(replay_with_port([dict(UNPLUGGED, soc=97)] * 12, [(5, l) for l in CC_ON])), [])

    def test_port_watch(self):
        w = cw.PortWatch()
        self.assertIsNone(w.waiting(0))
        for line in CC_ON:
            w.feed(10, line)
        w.feed(20, "[1.0] state change SNK_DEBOUNCED -> SNK_DEBOUNCED [rev3 NONE_AMS]")   # a CC bounce: keeps the start
        self.assertEqual(w.waiting(70), 60)
        w.feed(80, "[1.1] VBUS on")
        self.assertIsNone(w.waiting(90))
        for line in CC_ON:
            w.feed(100, line)
        w.feed(101, CC_OFF[0])
        self.assertIsNone(w.waiting(200))

    def test_port_lines_never_reach_the_block_parser(self):
        pairs = [(T0, l) for l in CC_ON + VBUS_CAME]
        self.assertEqual(list(cw.samples_from_lines(pairs)), [])

    def test_spoken_with_the_no_input_clip(self):
        self.assertIn(cw.CLIP_FOR["no-power"], cw.SPOKEN)
        self.assertIn("no power", cw.SPOKEN[cw.CLIP_FOR["no-power"]].lower())
        self.assertIn("no-power", cw.SEVERE); self.assertIn("no-power", cw.TITLES)

    def test_status_says_no_power(self):
        with tempfile.TemporaryDirectory() as d:
            now = __import__("time").time()
            rows = [json.dumps({"__REALTIME_TIMESTAMP": str(int((now - 300) * 1e6)), "MESSAGE": l}) for l in CC_ON]
            src = os.path.join(d, "port.jsonl")
            with open(src, "w") as f:
                f.write("\n".join(rows) + "\n")
            _stub(d, "journalctl", f'case "$*" in *typec-logger-wrapper.sh*) cat "{src}";; esac')
            fx.sysfs(os.path.join(d, "ps"), soc=40, status="Discharging", online=0, volts=0, bat_ua=-900000)
            out = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ["PATH"]}), \
                    contextlib.redirect_stdout(out):
                rc = cw.main(["status", "--json", "--sysfs", os.path.join(d, "ps"), "--config", "/nonexistent"])
            r = json.loads(out.getvalue())
            self.assertEqual(r["verdict"], ["no-power"]); self.assertEqual(rc, 1)


class Settings(unittest.TestCase):
    def test_bad_config_values_fall_back(self):
        a = cw.argparse.Namespace()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            o = cw.settings(a, {"repeat": "abc", "countdown": None, "volume_floor": "loud", "beeps": 2.5,
                                "push_repeat": "300", "alert": "siren", "shutdown_at": True})
        self.assertEqual(o["repeat"], cw.DEFAULTS["repeat"]); self.assertEqual(o["countdown"], cw.DEFAULTS["countdown"])
        self.assertEqual(o["volume_floor"], cw.DEFAULTS["volume_floor"]); self.assertEqual(o["beeps"], cw.DEFAULTS["beeps"])
        self.assertEqual(o["push_repeat"], 300); self.assertEqual(o["alert"], "auto"); self.assertIsNone(o["shutdown_at"])
        self.assertIn("ignoring", err.getvalue())

    def test_cli_beats_config(self):
        o = cw.settings(cw.argparse.Namespace(repeat=45), {"repeat": 90, "beeps": 5})
        self.assertEqual((o["repeat"], o["beeps"]), (45, 5))


class Sigterm(unittest.TestCase):
    def test_killed_mid_alarm_puts_volume_back(self):
        import signal, subprocess, time as _t
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "calls")
            _stub(d, "wpctl", f'echo "$*" >> "{log}"; case "$1" in get-volume) echo "Volume: 0.30 [MUTED]";; esac')
            _stub(d, "pw-play", f'touch "{d}/playing"; sleep 20')
            env = dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", ""), XDG_CONFIG_HOME=d, XDG_STATE_HOME=d)
            script = os.path.join(os.path.dirname(HERE), "charge_watch.py")
            p = subprocess.Popen([sys.executable, script, "test-alert", "--alert", "chime"], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if os.path.exists(os.path.join(d, "playing")):
                    break
                _t.sleep(0.1)
            p.send_signal(signal.SIGTERM); p.wait(10)
            with open(log) as f:
                calls = [l.split()[0] + " " + l.split()[-1] for l in f.read().split("\n") if l]
            self.assertEqual(calls[-2:], ["set-volume 0.30", "set-mute 1"])


class Speech(unittest.TestCase):
    """Issue #1: SteamOS on the Frame ships spd-say whose only working module is 'dummy', which plays a recording
    saying speech isn't set up. Being installed must not count as working; the bundled clips speak instead."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.log = os.path.join(self.d, "calls")
        self.old = {k: os.environ.get(k) for k in ("PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME")}
        os.environ.update(PATH=self.d, XDG_CONFIG_HOME=os.path.join(self.d, "cfg"), XDG_DATA_HOME=os.path.join(self.d, "data"))
        cw._TTS.clear()

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cw._TTS.clear()

    def stub(self, name, body):
        return _stub(self.d, name, f'echo "{name} $*" >> "{self.log}"\n' + body)

    def calls(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def test_every_spoken_line_has_a_clip(self):
        repo_voice = os.path.join(os.path.dirname(HERE), "voice")
        import hashlib, re
        listed = {}
        with open(os.path.join(repo_voice, "SOURCES")) as f:
            for line in f:
                m = re.match(r"^([0-9a-f]{64})  (\S+)\.wav  synthetic: .*, text ([0-9a-f]{12})$", line.strip())
                if m:
                    listed[m.group(2)] = (m.group(1), m.group(3))
        self.assertEqual(sorted(listed), sorted(cw.SPOKEN))
        self.assertEqual(sorted(n[:-4] for n in os.listdir(repo_voice) if n.endswith(".wav")), sorted(cw.SPOKEN))
        for kind, (audio, text) in listed.items():
            with open(os.path.join(repo_voice, kind + ".wav"), "rb") as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), audio, f"{kind}.wav changed: run tools/make-voice.py")
            self.assertEqual(hashlib.sha256(cw.SPOKEN[kind].encode()).hexdigest()[:12], text,
                             f"the {kind} line changed but its clip was not remade: run tools/make-voice.py")
        for kind in cw.SPOKEN:
            p = os.path.join(repo_voice, kind + ".wav")
            self.assertTrue(os.path.isfile(p), kind)
            with wave.open(p) as w:
                self.assertEqual((w.getframerate(), w.getnchannels()), (16000, 1), kind)
                self.assertGreater(w.getnframes(), 8000, kind)
                self.assertLessEqual(w.getnframes() / 16000, 15.0, kind)     # the publishing check's bound
        for kind in cw.MESSAGES:
            if kind not in cw.UNVOICED:
                self.assertIn(kind, cw.SPOKEN)
        self.assertFalse(set(cw.UNVOICED) & set(cw.SPOKEN))      # remade with a clip: take it off UNVOICED

    def test_dummy_only_spd_say_is_not_speech(self):
        self.stub("spd-say", 'case "$1" in -O) printf "OUTPUT MODULES\\ndummy\\n";; esac')
        self.assertIsNone(cw.working_tts())
        self.stub("pw-play", "")
        self.assertIsNone(cw.speak(["stuck"], "x", voice="tts"))       # no clips allowed, no engine: silent
        self.assertFalse([c for c in self.calls() if c.startswith("spd-say -w")])

    def test_issue_1_case_speaks_the_clips(self):
        self.stub("spd-say", 'case "$1" in -O) printf "OUTPUT MODULES\\ndummy\\n";; esac')
        self.stub("pw-play", "")
        mine = os.path.join(self.d, "cfg", "charge-watch", "voice")
        os.makedirs(mine)
        for k in ("test", "no-input"):
            cw.chime_wav(os.path.join(mine, k + ".wav"), "ok")
        self.assertEqual(cw.speak(["test", "no-input"], "x"), "clips")
        played = [c for c in self.calls() if c.startswith("pw-play")]
        self.assertEqual([os.path.basename(c.split()[-1]) for c in played], ["test.wav", "no-input.wav"])
        self.assertFalse([c for c in self.calls() if c.startswith("spd-say -w")])

    def test_spd_say_with_a_real_module_counts(self):
        self.stub("spd-say", 'case "$1" in -O) printf "OUTPUT MODULES\\nespeak-ng\\ndummy\\n";; esac')
        self.assertEqual(cw.working_tts(), ("spd-say",))

    def test_espeak_ng_counts_only_if_it_writes_audio(self):
        self.stub("espeak-ng", 'exit 1')
        self.assertIsNone(cw.working_tts())
        cw._TTS.clear()
        self.stub("espeak-ng", 'printf "RIFF"; /usr/bin/head -c 4000 /dev/zero')
        self.assertEqual(cw.working_tts(), ("file", "espeak-ng"))

    def test_your_own_recording_wins(self):
        mine = os.path.join(self.d, "cfg", "charge-watch", "voice")
        os.makedirs(mine)
        with open(os.path.join(mine, "stuck.wav"), "wb") as f:
            f.write(b"RIFF")
        self.assertEqual(cw.clip_for("stuck"), os.path.join(mine, "stuck.wav"))
        self.assertIsNone(cw.clip_for("no-such-line"))

    def test_voice_off(self):
        self.stub("pw-play", "")
        self.assertIsNone(cw.speak(["stuck"], "x", voice="off"))
        self.assertEqual(self.calls(), [])


class Report(unittest.TestCase):
    """charge-watch report: a scripted person answers the prompts and changes the fake headset as told."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="cw-report-")
        self.root = os.path.join(self.d, "root")
        bin_ = os.path.join(self.d, "bin"); os.makedirs(bin_)
        host = cw.socket.gethostname()
        lines = [json.dumps({"__REALTIME_TIMESTAMP": "1763500000000000", "MESSAGE": m}) for m in (
            f"tcpm-source-psy-0: {host} attached, from 203.0.113.20 aa:bb:cc:dd:ee:ff",
            "wifi: roamed", "pm8550b-charger: QPH2 entered")]
        with open(os.path.join(bin_, "journalctl"), "w") as f:
            f.write("#!/bin/sh\ncat <<'X'\n" + "\n".join(lines) + "\nX\n")
        os.chmod(os.path.join(bin_, "journalctl"), 0o755)
        self.env = unittest.mock.patch.dict(os.environ, {"PATH": bin_ + os.pathsep + os.environ["PATH"]})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def person(self, plugged, unplugged=None, asleep=None, answers=None):
        """ask(): answers prompts and rebuilds the tree: `unplugged` after 'Unplug', `plugged` after 'Plug it back',
        `asleep` (the state after waking) after the sleep prompt."""
        ans = dict({"Is a charger": "y", "Which charger": "Test 45 W, its cable", "Optional sleep": "n"}, **(answers or {}))
        self.clock = [0.0]; self.nap = [0.0]

        def ask(prompt):
            for k, v in ans.items():
                if prompt.startswith(k):
                    return v
            if prompt.startswith("Unplug"):
                fx.headset(self.root, **(unplugged or dict(online=0, partner=False, bat_ua=-420_000)))
            elif prompt.startswith("Plug it back"):
                fx.headset(self.root, **plugged)
            elif prompt.startswith("Keep the charger"):
                fx.headset(self.root, **asleep); self.nap[0] += 1800
            return ""
        return ask

    def run_report(self, ask, **kw):
        clock = lambda: self.clock.__setitem__(0, self.clock[0] + 10) or self.clock[0]   # noqa: E731
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            path = cw.run_report(root=self.root, ask=ask, out_dir=self.d, watch_s=30, sleep_wait_s=60, awake_s=0,
                                 poll=0, clock=clock, slept=lambda: self.nap[0], **kw)
        with open(path) as f:
            return f.read(), out.getvalue()

    def pattern(self, text):
        return json.loads(text.split("charge-watch-summary ", 1)[1].splitlines()[0])["pattern"]

    def test_tester_case_never_seen_awake_but_charges_asleep(self):
        """issue-reporter's Frame: plugged in, the OS sees nothing; asleep it gains charge."""
        dead = dict(online=0, partner=False, contract_v=None, bat_ua=-420_000, soc=54, charge_uah=2_100_000)
        fx.headset(self.root, **dead)
        ask = self.person(plugged=dead, asleep=dict(dead, soc=60, charge_uah=2_350_000),
                          answers={"Optional sleep": "y"})
        text, said = self.run_report(ask)
        self.assertEqual(self.pattern(text), "not-detected-but-charges-asleep")
        self.assertIn("+6 % (+250 mAh) in 30 min asleep", text)
        self.assertIn("does not detect the charger at all", text)          # the Valve paragraph
        self.assertIn("Test 45 W, its cable", text)
        self.assertIn("Result: The headset doesn't see the charger while it's on", said)

    def test_qph2_stuck(self):
        stuck = dict(detail={"Input OK": 0, "QPH2": 1}, bat_ua=-300_000)
        fx.headset(self.root, **stuck)
        text, _ = self.run_report(self.person(plugged=stuck))
        self.assertEqual(self.pattern(text), "qph2-stuck")
        self.assertIn("#2879", text)

    def test_pd_offered_but_5v_agreed(self):
        five = dict(contract_v=5.0, bat_ua=100_000)
        fx.headset(self.root, **five)
        text, _ = self.run_report(self.person(plugged=five))
        self.assertEqual(self.pattern(text), "pd-not-negotiated")
        self.assertIn("5 V 3 A, 9 V 3 A, 15 V 3 A", text)

    def test_charging_normally_and_what_changed(self):
        fx.headset(self.root)
        text, _ = self.run_report(self.person(plugged={}))
        self.assertEqual(self.pattern(text), "charging")
        self.assertIn("== Values: changed when unplugged ==", text)
        self.assertIn("tcpm-source-psy-0/online = 0", text)

    def test_full_battery_on_the_charger_is_fine(self):
        fx.headset(self.root, soc=100, bat_ua=0)
        with open(os.path.join(self.root, "sys/class/power_supply/max1720x_bat_0-00/status"), "w") as f:
            f.write("Not charging\n")
        text, _ = self.run_report(None, guided=False)
        self.assertEqual(self.pattern(text), "charging")

    def _hot(self, bat_ua, status="Not charging", temp_dc=450):
        fx.headset(self.root, bat_ua=bat_ua)
        bat = os.path.join(self.root, "sys/class/power_supply/max1720x_bat_0-00")
        for name, v in (("status", status), ("temp", temp_dc)):
            with open(os.path.join(bat, name), "w") as f:
                f.write(f"{v}\n")
        return self.pattern(self.run_report(None, guided=False)[0])

    def test_hot_battery_paused_is_battery_hot(self):
        self.assertEqual(self._hot(0), "battery-hot")
        self.assertIn("not the QPH2 bug", cw.FINDINGS["battery-hot"][1])
        self.assertNotEqual(self._hot(-600_000, "Discharging"), "battery-hot")     # going down: not just heat
        self.assertNotEqual(self._hot(0, temp_dc=350), "battery-hot")               # cool: not heat

    def test_quick_unplugged(self):
        fx.headset(self.root, online=0, partner=False, contract_v=None, bat_ua=-400_000)
        text, said = self.run_report(lambda p: self.fail("--quick asked: " + p), guided=False)
        self.assertEqual(self.pattern(text), "unplugged")

    def test_nothing_identifying_in_the_file(self):
        fx.headset(self.root)
        text, _ = self.run_report(self.person(plugged={}))
        host = cw.socket.gethostname()
        for bad in ("ABC123SERIAL", "203.0.113.20", "aa:bb:cc:dd:ee:ff", os.path.expanduser("~") + "/"):
            self.assertNotIn(bad, text)
        if len(host) > 2:
            self.assertNotIn(host, text)
        self.assertIn("<host> attached, from <ip> <mac>", text)       # kept, scrubbed
        kernel = text.split("== Kernel log", 1)[1].split("== charge-watch's own events", 1)[0]
        self.assertIn("QPH2 entered", kernel); self.assertNotIn("wifi: roamed", kernel)   # charging lines only
        self.assertIn("BUILD_ID", "".join(open(os.path.join(self.root, "etc/os-release"))))
        self.assertIn("build 20261106.1", text)

    def test_peripheral_batteries_are_left_out(self):
        fx.headset(self.root)
        hid = os.path.join(self.root, "sys/class/power_supply/hid-aa:bb:cc:dd:ee:ff-battery")
        os.makedirs(hid)
        for k, v in (("scope", "Device"), ("type", "Battery"), ("model_name", "Sam's Controller"), ("capacity", 80)):
            with open(os.path.join(hid, k), "w") as f:
                f.write(f"{v}\n")
        text, _ = self.run_report(None, guided=False)
        self.assertNotIn("Sam's Controller", text); self.assertNotIn("aa:bb:cc:dd:ee:ff", text)
        self.assertEqual(self.pattern(text), "charging")      # the headset's gauge, not the controller's

    def test_no_charger_at_first_asks_to_plug_in(self):
        fx.headset(self.root, online=0, partner=False, contract_v=None, bat_ua=-400_000)
        asked = []
        base = self.person(plugged={}, answers={"Is a charger": "n"})
        text, _ = self.run_report(lambda p: asked.append(p) or base(p if not p.startswith("Plug the") else
                                                                     "Plug it back"))
        self.assertFalse(any(p.startswith("Unplug") for p in asked))
        self.assertTrue(any(p.startswith("Plug the charger into") for p in asked))
        self.assertEqual(self.pattern(text), "charging")

    def test_usb_c_negotiation_lines_sit_with_the_daemon_lines(self):
        """brandond's #2879 log: typec-logger-wrapper.sh's PD negotiation lines go in the report, in journal order
        with the daemon's, each tagged with its sender; other senders stay out. Capture only: no rule reads them."""
        t0 = 1795543317      # 2026-11-24 18:01:57 UTC, the excerpt's first second
        base = {"18:01:57": 0, "18:01:58": 1, "18:02:18": 21}
        entries = [{"__REALTIME_TIMESTAMP": str((t0 + base[t]) * 1_000_000 + i), "SYSLOG_IDENTIFIER": who,
                    "MESSAGE": msg} for i, (t, who, msg) in enumerate(rl.TYPEC_NEGOTIATION_JOURNAL)]
        entries.insert(3, {"__REALTIME_TIMESTAMP": str(t0 * 1_000_000 + 3), "SYSLOG_IDENTIFIER": "NetworkManager",
                           "MESSAGE": "wifi: roamed"})
        data = os.path.join(self.d, "journal.json")
        with open(data, "w") as f:
            f.write("\n".join(json.dumps(e) for e in entries) + "\n")
        argv_log = os.path.join(self.d, "argv")
        stub = os.path.join(self.d, "bin", "journalctl")
        with open(stub, "w") as f:      # a journalctl that honours -t (OR of senders) and logs its arguments
            f.write(f"#!{sys.executable}\nimport json, sys\nopen({argv_log!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                    f"a = sys.argv[1:]; want = {{a[i + 1] for i, x in enumerate(a) if x == '-t'}}\n"
                    f"for l in open({data!r}):\n"
                    f"    if want and json.loads(l)['SYSLOG_IDENTIFIER'] not in want: continue\n"
                    f"    if not want and '-k' not in a: continue\n"
                    f"    sys.stdout.write(l)\n")
        os.chmod(stub, 0o755)
        fx.headset(self.root)
        text, _ = self.run_report(None, guided=False)
        self.assertIn("-b -t deckard_charge_daemon -t typec-logger-wrapper.sh", open(argv_log).read())
        sec = text.split("== Charge daemon and USB-C negotiation (typec-logger-wrapper.sh) log", 1)[1] \
            .split("== Kernel log", 1)[0].strip().splitlines()[1:]
        self.assertEqual(len(sec), len(rl.TYPEC_NEGOTIATION_JOURNAL))
        self.assertNotIn("roamed", "\n".join(sec))
        self.assertTrue(sec[0].endswith("Z deckard_charge_daemon: Entering QPH2 Directly"), sec[0])
        self.assertTrue(sec[1].endswith("Z typec-logger-wrapper.sh: [ 5456.986661] CC1: 0 -> 0, CC2: 0 -> 3 "
                                        "[state TOGGLING, polarity 0, connected]"), sec[1])
        want = [f"{who}: {msg}" for _, who, msg in rl.TYPEC_NEGOTIATION_JOURNAL]
        self.assertEqual([l.split("Z ", 1)[1] for l in sec], want)           # same order as the journal
        self.assertTrue(any("Requesting PDO 3: 15000 mV, 3000 mA" in l for l in sec))
        self.assertTrue(sec[0].startswith("11-24 18:01:57Z"))

    def test_summary_line_reads_back(self):
        fx.headset(self.root)
        path = cw.run_report(root=self.root, ask=self.person(plugged={}), say=lambda *_: None, out_dir=self.d,
                             watch_s=0, poll=0, clock=lambda: 0, slept=lambda: 0)
        self.assertEqual(cw.summary_line(path)["pattern"], "charging")


class SleepNoteTest(unittest.TestCase):
    def test_notes_a_nap_and_the_battery_across_it(self):
        t = [0.0]
        n = cw.SleepNote(slept=lambda: t[0])
        self.assertIsNone(n.step({"soc": 40, "usb_online": True}))
        t[0] = 1500
        ev = n.step({"soc": 47, "usb_online": True})
        self.assertEqual((ev["event"], ev["minutes"], ev["soc_before"], ev["soc_after"]), ("slept", 25, 40, 47))
        self.assertIsNone(n.step({"soc": 47}))


class ReportsTable(unittest.TestCase):
    def test_add_renders_a_row_and_check_catches_drift(self):
        import importlib.util, shutil
        d = tempfile.mkdtemp(prefix="cw-table-")
        os.makedirs(os.path.join(d, "data")); os.makedirs(os.path.join(d, "tools"))
        here = os.path.dirname(HERE)
        for f in ("charge_watch.py", "tools/reports-table.py"):
            shutil.copy(os.path.join(here, f), os.path.join(d, f))
        with open(os.path.join(d, "data/reports.json"), "w") as f:
            f.write("[]")
        rep = os.path.join(d, "r.txt")
        with open(rep, "w") as f:
            f.write("x\ncharge-watch-summary " + json.dumps({"v": 1, "pattern": "not-detected-but-charges-asleep",
                    "build": "20261106.1", "charger": "Valve 45 W | own cable", "pdos": [[5, 3], [15, 3]],
                    "sleep": {"minutes": 30, "soc_delta": 6}}) + "\n")
        spec = importlib.util.spec_from_file_location("rt", os.path.join(d, "tools/reports-table.py"))
        rt = importlib.util.module_from_spec(spec)
        with contextlib.redirect_stdout(io.StringIO()):
            spec.loader.exec_module(rt)
            self.assertEqual(rt.main(["add", rep, "--issue", "7"]), 0)
            self.assertEqual(rt.main(["check"]), 0)
        with open(os.path.join(d, "REPORTS.md")) as f:
            md = f.read()
        self.assertIn("| [#7](https://github.com/frame-commons/charge-watch/issues/7) |", md)
        self.assertIn("Valve 45 W \\| own cable", md)                 # a | in free text can't break the table
        self.assertIn("+6 % in 30 min", md)
        self.assertIn("| **The headset doesn't see the charger while it's on, but it charges while asleep** | 1 |", md)
        with open(os.path.join(d, "REPORTS.md"), "a") as f:
            f.write("hand edit\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rt.main(["check"]), 1)


class BootLatches(unittest.TestCase):
    """Charger faults the kernel logs as latched at start-up (HunterWare, #2879): shown, counted, never judged."""
    DEV = "qcom,pm8550b-charger c400000.spmi:pmic@7:charger@2600: "
    # The failing unit's lines as quoted on #2879, and two boots of a unit that charges normally in QPH2 (same build).
    FAILING = ("PON  CHG  LT 0x8d (RT 0x04): buck not OK", "PON  USB  LT 0x0a (RT 0x01): USB OV, input missing poller",
               "PON  BUCK LT 0x03 (RT 0x01): soft start not done, CFLY hard fault")
    WORKING_1 = ("PON  CHG  LT 0x8f (RT 0x04): none", "PON  USB  LT 0x09 (RT 0x01): USB UV, input missing poller",
                 "PON  BUCK LT 0x01 (RT 0x01): soft start not done", "PON  TEMP LT 0x00 (RT 0x00): none")
    WORKING_2 = ("PON  CHG  LT 0x8d (RT 0x04): buck not OK", "PON  USB  LT 0x02 (RT 0x01): USB OV",
                 "PON  BUCK LT 0x03 (RT 0x01): soft start not done, CFLY hard fault")

    def latches(self, *boots, rc=0, err="", **kw):
        rows = [{"__REALTIME_TIMESTAMP": str(1_800_000_000_000_000 + i), "_BOOT_ID": f"b00t{i}", "MESSAGE": m}
                for i, b in enumerate(boots) for m in b]
        got = unittest.mock.Mock(stdout="".join(json.dumps(r) + "\n" for r in rows), stderr=err, returncode=rc)
        with unittest.mock.patch.object(cw.subprocess, "run", return_value=got):
            return cw.boot_latches(cw.scrubber(), **kw)

    def full(self, lines):
        return [self.DEV + x for x in lines]

    def test_failing_units_lines_are_kept_whole(self):
        out = self.latches(self.full(self.FAILING))
        self.assertEqual(out[:4], ["boot 1 of 1:"] + ["  " + x for x in self.FAILING])
        self.assertIn("  CFLY hard fault: 1", out)

    def test_working_units_faults_are_counted_per_boot_and_not_judged(self):
        out = self.latches(self.full(self.WORKING_1), self.full(self.WORKING_2))
        self.assertIn("  soft start not done: 2", out)
        self.assertIn("  input missing poller: 1", out)
        self.assertIn("  CFLY hard fault: 1", out)
        self.assertFalse([x for x in out if x.strip().startswith("none:")])
        self.assertEqual(out[-1], cw.BOOT_LATCH_NOTE)

    def test_no_date_time_or_boot_id(self):
        text = "\n".join(self.latches(self.full(self.WORKING_1), self.full(self.WORKING_2)))
        self.assertNotIn("b00t", text)
        self.assertNotRegex(text, r"\d\d:\d\d|\d\d-\d\d")

    def test_only_the_last_boots(self):
        out = self.latches(*[self.full(self.WORKING_1)] * 5, boots=2)
        self.assertEqual([x for x in out if x.startswith("boot ")], ["boot 1 of 2:", "boot 2 of 2:"])

    def test_a_kernel_that_does_not_log_them(self):
        for lines in ((), (self.DEV + "QPH2 entered",)):
            out = self.latches(lines, rc=1)
            self.assertEqual(len(out), 1)
            self.assertIn("none found", out[0])

    def test_a_journalctl_that_fails_says_so(self):
        self.assertIn("journalctl failed", self.latches((), rc=1, err="Compiled without pattern matching support")[0])


class Collect(unittest.TestCase):
    """charge-watch collect: a stub journalctl that honours -t, _TRANSPORT=kernel and records its arguments."""

    def setUp(self):
        import shutil
        self.d = tempfile.mkdtemp(prefix="cw-collect-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.root = fx.headset(os.path.join(self.d, "root"), pdos=((5, 3), (9, 3), (15, 3), (20, 5)))
        pps = "sys/class/usb_power_delivery/pd0/source-capabilities/5:programmable_supply/"
        for f, v in (("minimum_voltage", "3300mV"), ("maximum_voltage", "21000mV"), ("maximum_current", "5000mA"),
                     ("pps_power_limited", "0")):
            p = os.path.join(self.root, pps + f)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(v + "\n")
        host = cw.socket.gethostname()
        ts = lambda t: str(int(t * 1e6))  # noqa: E731
        ev = [{"__REALTIME_TIMESTAMP": ts(1763500000), "SYSLOG_IDENTIFIER": "deckard_charge_daemon",
               "MESSAGE": "USB(1) - V: 15.1, Neg: 15.0;  Cur: -0.02, Neg:  3.0;  Type: [PD_PPS]"},
              {"__REALTIME_TIMESTAMP": ts(1763500001), "SYSLOG_IDENTIFIER": "typec-logger-wrapper.sh",
               "_HOSTNAME": host, "MESSAGE": f"[ 5457.18] state change SNK_DEBOUNCED -> SNK_ATTACHED on {host}"},
              {"__REALTIME_TIMESTAMP": ts(1763500002), "SYSLOG_IDENTIFIER": "typec-logger-wrapper.sh",
               "MESSAGE": "[ 5457.30] PDO 5: type 3, 3300-21000 mV, 5000 mA [PPS] from aa:bb:cc:dd:ee:ff"}]
        kern = [{"__REALTIME_TIMESTAMP": ts(1763500001), "MESSAGE": "tcpm: VBUS on"},
                {"__REALTIME_TIMESTAMP": ts(1763500001), "MESSAGE": "wifi: roamed to 203.0.113.9"}]
        bin_ = os.path.join(self.d, "bin"); os.makedirs(bin_)
        self.argsf = os.path.join(self.d, "args")
        with open(os.path.join(self.d, "daemon.json"), "w") as f:
            f.write("\n".join(json.dumps(e) for e in ev) + "\n")
        with open(os.path.join(self.d, "kernel.json"), "w") as f:
            f.write("\n".join(json.dumps(e) for e in kern) + "\n")
        with open(os.path.join(bin_, "journalctl"), "w") as f:
            f.write(f"""#!/bin/sh
echo "$*" >> {self.argsf}
case "$*" in *_TRANSPORT=kernel*) cat {self.d}/kernel.json;; *-t\\ deckard_charge_daemon*) cat {self.d}/daemon.json;; esac
""")
        os.chmod(os.path.join(bin_, "journalctl"), 0o755)
        env = unittest.mock.patch.dict(os.environ, {"PATH": bin_ + os.pathsep + os.environ["PATH"]})
        env.start(); self.addCleanup(env.stop)
        self.state = os.path.join(self.d, "state"); os.makedirs(self.state)
        st = unittest.mock.patch.object(cw, "STATE_DIR", self.state)
        st.start(); self.addCleanup(st.stop)

    def bundle(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cw.main(["collect", "--root", self.root, "--out", self.d] + list(argv)), 0)
        path = out.getvalue().strip()
        self.assertTrue(path.startswith(self.d) and path.endswith(".tar.gz"), path)
        import tarfile
        with tarfile.open(path) as tar:
            members = tar.getmembers()
            files = {m.name.split("/", 1)[1]: tar.extractfile(m).read().decode() for m in members}
        return path, members, files, err.getvalue()

    def test_bundle_holds_both_logs_pd_caps_and_sysfs_scrubbed(self):
        path, members, files, _ = self.bundle()
        self.assertEqual(sorted(files), ["README.txt", "boot-faults.txt", "events.txt", "journal.txt", "kernel.txt", "pd.txt",
                                         "sysfs.txt", "system.txt"])
        top = {m.name.split("/")[0] for m in members}
        self.assertEqual(top, {os.path.basename(path)[:-len(".tar.gz")]})
        for m in members:                                    # no user or group names in the archive
            self.assertEqual((m.uid, m.gid, m.uname, m.gname), (0, 0, "", ""))
        j = files["journal.txt"]
        self.assertIn("deckard_charge_daemon: USB(1) - V: 15.1", j)
        self.assertIn("typec-logger-wrapper.sh: [ 5457.18] state change SNK_DEBOUNCED -> SNK_ATTACHED", j)
        self.assertLess(j.index("deckard_charge_daemon"), j.index("SNK_ATTACHED"))   # in time order
        blob = "\n".join(files.values())
        host = cw.socket.gethostname()
        if len(host) > 2:
            self.assertNotRegex(blob, r"\b%s\b" % host)
        self.assertNotIn("aa:bb:cc:dd:ee:ff", blob)
        self.assertNotIn("203.0.113.9", blob)
        self.assertNotIn("ABC123SERIAL", blob)
        self.assertIn("tcpm: VBUS on", files["kernel.txt"])
        self.assertNotIn("wifi", files["kernel.txt"])
        self.assertIn("none found", files["boot-faults.txt"])
        pd = files["pd.txt"]
        self.assertIn("PPS offered: yes, 3.3-21 V, up to 5 A (PPS)", pd)
        self.assertIn("pd0 source 4:fixed_supply: 20 V, up to 5 A", pd)
        self.assertIn("Agreed contract: 15 V", pd)
        self.assertIn("sys/class/power_supply/max1720x_bat_0-00/capacity = 50", files["sysfs.txt"])
        self.assertIn("build: 20261106.1", files["system.txt"])
        with open(self.argsf) as f:
            calls = f.read().splitlines()
        logs = [c for c in calls if "deckard_charge_daemon" in c]
        self.assertEqual(len(logs), 2)                       # one to find the plug-in, one for the window
        self.assertIn("-t typec-logger-wrapper.sh", logs[1])
        self.assertNotIn(" -b", logs[1])                     # the window may be in an earlier boot
        since = int(logs[1].split("--since @")[1].split()[0]); until = int(logs[1].split("--until @")[1].split()[0])
        self.assertAlmostEqual(until - since, 300, delta=2)

    def test_last_centres_the_window_on_the_last_not_charging_warning(self):
        import time as _t
        t = _t.time() - 3600
        with open(os.path.join(self.state, "events.jsonl"), "w") as f:
            for e in ({"t": t - 50, "event": "alert", "alert": "stuck"},
                      {"t": t, "event": "alert", "alert": "no-input"},
                      {"t": t + 100, "event": "alert", "alert": "slow"},       # not a not-charging warning
                      {"t": t - 9000, "event": "start"}):
                f.write(json.dumps(e) + "\n")
        _, _, files, _ = self.bundle("--last", "--minutes", "2")
        with open(self.argsf) as f:
            call = [c for c in f.read().splitlines() if "deckard_charge_daemon" in c][0]
        self.assertAlmostEqual(int(call.split("--since @")[1].split()[0]), t - 120, delta=1)
        self.assertAlmostEqual(int(call.split("--until @")[1].split()[0]), t + 120, delta=1)
        self.assertIn("either side of the last not-charging warning", files["README.txt"])
        self.assertIn('"no-input"', files["events.txt"])
        self.assertNotIn('"start"', files["events.txt"])           # outside the window

    def test_last_with_no_warning_falls_back_to_now(self):
        _, _, files, err = self.bundle("--last")
        self.assertIn("no not-charging warning", err)
        self.assertIn("(the last 5 min;", files["README.txt"])

    def test_no_charger_says_pps_unknown(self):
        fx.headset(self.root, online=0, partner=False)
        _, _, files, _ = self.bundle()
        self.assertIn("PPS offered: unknown", files["pd.txt"])

    def test_brandonds_posted_negotiation_log_comes_through_whole_and_in_order(self):
        base = 1764007317  # 2025-11-24 18:01:57 UTC; only the order and the text matter
        with open(os.path.join(self.d, "daemon.json"), "w") as f:
            for i, (_, tag, msg) in enumerate(rl.TYPEC_NEGOTIATION_JOURNAL):
                f.write(json.dumps({"__REALTIME_TIMESTAMP": str((base + i) * 1_000_000), "SYSLOG_IDENTIFIER": tag,
                                    "MESSAGE": msg}) + "\n")
        _, _, files, _ = self.bundle()
        got = [ln.split("Z ", 1)[1] for ln in files["journal.txt"].splitlines()]
        self.assertEqual(got, [f"{tag}: {msg}" for _, tag, msg in rl.TYPEC_NEGOTIATION_JOURNAL])

    def test_auto_collect_is_off_by_default_and_rate_limited(self):
        made = []
        clock = [0.0]
        off = cw.AutoCollect(False, bundle=lambda: made.append(1) or "x")
        self.assertIsNone(off.step("stuck"))
        on = cw.AutoCollect(True, every=3600, clock=lambda: clock[0], bundle=lambda: made.append(1) or "x")
        self.assertIsNone(on.step("slow"))                    # not a not-charging warning
        on.step("stuck").join(5)
        self.assertIsNone(on.step("no-input"))                # within the hour
        clock[0] = 3601
        on.step("no-input").join(5)
        self.assertEqual(len(made), 2)
        with open(os.path.join(self.state, "events.jsonl")) as f:
            ev = [json.loads(x) for x in f]
        self.assertEqual([(e["event"], e["alert"]) for e in ev], [("collected", "stuck"), ("collected", "no-input")])

    def test_auto_collect_failure_never_raises(self):
        def boom():
            raise OSError("disk full")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            cw.AutoCollect(True, bundle=boom).step("stuck").join(5)
        self.assertIn("collect failed: disk full", err.getvalue())


if __name__ == "__main__":
    unittest.main()
