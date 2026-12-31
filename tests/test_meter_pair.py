# SPDX-License-Identifier: MIT
"""tools/meter-pair.sh and tools/meter-join.py on synthetic data only: a fake meter writing the CSV, a stub
journalctl printing charge-watch's synthetic daemon blocks, the headset side run locally (--host local)."""
import csv, importlib.util, json, os, shutil, subprocess, sys, tempfile, textwrap, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PAIR = os.path.join(ROOT, "tools", "meter-pair.sh")
spec = importlib.util.spec_from_file_location("meter_join", os.path.join(ROOT, "tools", "meter-join.py"))
mj = importlib.util.module_from_spec(spec); spec.loader.exec_module(mj)


def meter_csv(path, spans, hz=10):
    """spans: [(t_start, t_end, watts)] on the recording clock."""
    with open(path, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["t", "volts", "amps", "watts", "dplus", "dminus", "temp_c"])
        for t0, t1, watts in spans:
            t = t0
            while t < t1:
                w.writerow([round(t, 3), 15.0, watts / 15.0, watts, 0.6, 0.6, 27.0]); t += 1 / hz


def poll(t_host, sample, verdict=("ok",), plugged=True, frame_ahead=0.0, rc=0):
    """One watch.jsonl line; the sample's t is on the headset's clock (frame_ahead s ahead of the recorder)."""
    s = {**sample, "t": t_host + frame_ahead - sample.pop("age", 0)}
    return {"t0": t_host - 0.2, "t1": t_host + 0.2, "rc": rc, "frame_now": t_host + frame_ahead,
            "status": {"sample": s, "plugged": plugged, "verdict": list(verdict)}}


def read(path):
    with open(path) as f:
        return f.read()


CHARGING = {"src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_cur": 1.5, "fg_cur": 0.9, "soc": 40, "chg_stat": "Charging"}
STUCK = {"src": "daemon", "usb_online": 1, "usb_v": 15.0, "usb_cur": 0.0, "fg_cur": -0.6, "soc": 40, "qph": 2,
         "chg_stat": "Charging"}


class Join(unittest.TestCase):
    T = 1_800_000_000.0

    def test_flags_each_kind(self):
        T = self.T
        meter = meter_csv_rows([(T, T + 100, 22.0), (T + 100, T + 200, 0.1), (T + 200, T + 300, 22.0)])
        polls = [poll(T + 50, dict(CHARGING)),                                       # agree
                 poll(T + 150, dict(STUCK), verdict=("stuck",)),                     # chip says Charging, meter 0.1 W
                 poll(T + 250, dict(STUCK), verdict=("stuck",)),                     # warns, but 22 W flows
                 poll(T + 260, {"src": "sysfs", "usb_online": 0, "soc": 41}, verdict=("ok",), plugged=False),
                 poll(T + 100, dict(CHARGING)),                                      # window spans the drop
                 poll(T + 900, dict(CHARGING)),                                      # meter long stopped
                 {"t0": T + 280, "t1": T + 290, "rc": 255, "frame_now": None, "status": None, "error": "timed out"}]
        rows, failed = mj.join(meter, polls, low_w=2.0, window=20)
        self.assertEqual(failed, 1)
        self.assertEqual([r["flags"] for r in rows],
                         [[], ["says-charging-low-w"], ["warns-but-power-in"], ["unplugged-but-power"], ["mixed"],
                          ["no-meter"]])
        self.assertIn("charger chip Charging", rows[1]["claims"])
        self.assertNotIn("charge-watch", rows[1]["claims"])     # the gauge current is negative: charge-watch knows

    def test_headset_clock_offset_is_corrected(self):
        """The headset's clock runs 300 s ahead and the daemon block is 15 s old: the join still lands it in the
        stuck stretch of the meter, not 300 s later."""
        T = self.T
        meter = meter_csv_rows([(T, T + 100, 22.0), (T + 100, T + 200, 0.1), (T + 200, T + 600, 22.0)])
        rows, _ = mj.join(meter, [poll(T + 165, dict(STUCK, age=15), verdict=("stuck",), frame_ahead=300.0)],
                          window=20)
        self.assertEqual(rows[0]["flags"], ["says-charging-low-w"])
        self.assertAlmostEqual(rows[0]["t"], T + 150, delta=1)
        self.assertAlmostEqual(rows[0]["offset_s"], -300.0, delta=0.01)

    def test_summary_and_cli(self):
        T = self.T
        with tempfile.TemporaryDirectory() as d:
            meter_csv(os.path.join(d, "meter.csv"), [(T, T + 100, 22.0), (T + 100, T + 200, 0.1)])
            with open(os.path.join(d, "watch.jsonl"), "w") as f:
                for p in (poll(T + 50, dict(CHARGING)), poll(T + 150, dict(STUCK), verdict=("stuck",))):
                    f.write(json.dumps(p) + "\n")
            r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "meter-join.py"), d, "--json"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            s = json.loads(r.stdout)["summary"]
            self.assertEqual(s["flagged"]["says-charging-low-w"], 1)
            self.assertAlmostEqual(s["meter"]["wh"], (22.0 * 100 + 0.1 * 100) / 3600, delta=0.05)
            txt = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "meter-join.py"), d],
                                 capture_output=True, text=True).stdout
            self.assertIn("says-charging-low-w (charger chip Charging)", txt)


def meter_csv_rows(spans):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "m.csv"); meter_csv(p, spans)
        return mj.load_meter(p)


SCENARIO = textwrap.dedent("""\
    # Phase by time since START: charging, stuck in QPH2 (the charger chip still says Charging), charging again.
    import json, os, sys, time
    sys.path.insert(0, {tests!r}); import fixtures as fx
    el = time.time() - float(open({start!r}).read()); P = {phase}
    ph = 0 if el < P else 1 if el < 2 * P else 2
    if sys.argv[1:] == ["meter"]:
        print(ph); sys.exit()
    kw = [dict(cur=1.5, fg_cur=0.9, soc=40), dict(qph=2, cur=0.0, fg_cur=-0.6, soc=40), dict(cur=1.5, fg_cur=0.9, soc=41)][ph]
    txt = fx.journal([kw], t0=time.time() - 0.5)
    print(txt, end="") if "-o" in sys.argv else [print(json.loads(l)["MESSAGE"]) for l in txt.splitlines()]
    """)
FAKE_METER = textwrap.dedent("""\
    # The meter's CSV at 20 Hz: 22 W while the scenario charges, 0.1 W while stuck. STALL=1: header only.
    import csv, os, signal, subprocess, sys, time
    stop = []; signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    fh = open(os.environ["METER_CSV"], "w", newline=""); w = csv.writer(fh)
    w.writerow(["t", "volts", "amps", "watts", "dplus", "dminus", "temp_c"]); fh.flush()
    while not stop:
        if os.environ.get("STALL"):
            time.sleep(0.2); continue
        ph = int(subprocess.run([sys.executable, {scenario!r}, "meter"], capture_output=True, text=True).stdout)
        for _ in range(4):
            a = 0.007 if ph == 1 else 1.47
            w.writerow([round(time.time(), 3), 15.0, a, round(15.0 * a, 5), 0.6, 0.6, 27.0]); time.sleep(0.05)
        fh.flush()
    """)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class PairEndToEnd(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        bin_ = os.path.join(self.d, "bin"); os.makedirs(bin_); os.makedirs(os.path.join(self.d, "sysfs"))
        self.start = os.path.join(self.d, "START")
        with open(self.start, "w") as f:
            f.write(str(time.time()))
        self.scenario = os.path.join(self.d, "scenario.py")
        with open(self.scenario, "w") as f:
            f.write(SCENARIO.format(tests=HERE, start=self.start, phase=4))
        with open(os.path.join(self.d, "fake_meter.py"), "w") as f:
            f.write(FAKE_METER.format(scenario=self.scenario))
        with open(os.path.join(bin_, "journalctl"), "w") as f:
            f.write(f'#!/bin/sh\nexec {sys.executable} {self.scenario} "$@"\n')
        os.chmod(os.path.join(bin_, "journalctl"), 0o755)
        self.env = {**os.environ, "PATH": bin_ + os.pathsep + os.environ["PATH"]}
        self.remote = f"{sys.executable} {os.path.join(ROOT, 'charge_watch.py')} status --json --sysfs {self.d}/sysfs"
        self.meter = f"{sys.executable} {self.d}/fake_meter.py"

    def pair(self, *extra, env=None, dur="13"):
        out = os.path.join(self.d, "run")
        r = subprocess.run(["bash", PAIR, "--host", "local", "--every", "1", "--for", dur, "--check-every", "2",
                            "--window", "1", "--out", out, *extra], capture_output=True, text=True,
                           env={**self.env, **(env or {})}, timeout=60)
        return r, out

    def test_records_both_sides_and_flags_the_stuck_stretch(self):
        r, out = self.pair("--meter-cmd", self.meter, "--remote-cmd", self.remote)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(out, "VOID")))
        polls = [json.loads(l) for l in read(os.path.join(out, "watch.jsonl")).splitlines()]
        self.assertGreaterEqual(len(polls), 4)
        self.assertTrue(all(p["status"] and p["frame_now"] for p in polls))
        self.assertTrue(any("stuck" in p["status"]["verdict"] for p in polls))
        self.assertFalse(any("settings" in p["status"] for p in polls))           # no home path, no say_cmd
        self.assertIn("ok", read(os.path.join(out, "watch-ticks.txt")))   # the watcher passed dry ticks
        self.assertIn("says-charging-low-w (charger chip Charging)", r.stdout)       # the join ran at the end
        self.assertEqual(read(os.path.join(out, "join.txt")), r.stdout)

    def test_watcher_voids_a_stalled_meter_and_says_why(self):
        r, out = self.pair("--meter-cmd", self.meter, "--remote-cmd", self.remote,
                           "--on-void", 'echo "told: $VOID_REASON" > "$RUN_DIR/told"', env={"STALL": "1"}, dur="20")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("stopped growing", read(os.path.join(out, "VOID")))
        self.assertIn("told: the meter CSV stopped growing", read(os.path.join(out, "told")))

    def test_watcher_voids_when_the_headset_never_answers(self):
        r, out = self.pair("--no-meter", "--remote-cmd", "echo 'ssh: connect to host frame: No route to host' >&2; exit 255",
                           dur="20")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("first poll of local failed", read(os.path.join(out, "VOID")))

    def test_stall_0_keeps_recording_through_a_sleeping_headset(self):
        r, out = self.pair("--meter-cmd", self.meter, "--stall", "0", "--remote-cmd", "exit 255", dur="6")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(out, "VOID")))
        self.assertRegex(r.stdout, r"0 joined, [1-9]\d* failed")

    def test_meter_only(self):
        """The dry run on a phone or laptop: meter side only, no headset."""
        r, out = self.pair("--meter-cmd", self.meter, "--no-frame", dur="4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(out, "watch.jsonl")))
        self.assertIn("meter:", r.stdout)
        self.assertIn("0 polls", r.stdout)


if __name__ == "__main__":
    unittest.main()
