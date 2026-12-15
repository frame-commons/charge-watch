# SPDX-License-Identifier: MIT
"""A report and a collect archive share only what they say they share (docs/report-privacy.md).

Every fixture goes through `report` and `collect`: each real log in real_logs.py, the synthetic headsets in
fixtures.py, and a hostile headset with an invented identifier planted in every place the report reads. The test
fails if the output holds a planted value or anything shaped like an identifier. The patterns below are written
apart from the scrubber's own, so a gap in one is not hidden by the same gap in the other."""
import contextlib, io, json, os, re, shutil, sys, tarfile, tempfile, unittest, unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import charge_watch as cw  # noqa: E402
import fixtures as fx      # noqa: E402
import real_logs as rl     # noqa: E402

H = r"[0-9A-Fa-f]"
SHAPES = {
    "MAC address": re.compile(rf"(?<!{H})(?:{H}{{2}}[:-]){{5}}{H}{{2}}(?!{H})|(?<!{H})(?:{H}{{4}}\.){{2}}{H}{{4}}(?!{H})"),
    "IPv4 address": re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
    "IPv6 address": re.compile(rf"(?<![\w:])(?:{H}{{1,4}}:){{7}}{H}{{1,4}}(?![\w:])|{H}{{1,4}}::{H}{{1,4}}|(?<![\w:])::{H}{{1,4}}:"),
    "UUID": re.compile(rf"(?<!{H}){H}{{8}}-{H}{{4}}-{H}{{4}}-{H}{{4}}-{H}{{12}}(?!{H})"),
    "long hex id": re.compile(rf"(?<![0-9A-Za-z])(?=[0-9A-Fa-f]*[A-Fa-f])(?=[A-Fa-f]*[0-9]){H}{{12,}}(?![0-9A-Za-z])"),
    "home folder": re.compile(r"/(?:var/)?(?:home|Users)/(?!<user>)[^\s/<]+"),
    "removable volume": re.compile(r"/run/media/(?!<user>)[^\s/<]+"),
    "email address": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "serial number": re.compile(r"(?i)\b(?:serial(?:[ _-]?(?:number|num|no\.?|#))?|s/?n)\s*[:=#]\s*(?!<)\S+"),
    "network name": re.compile(r"(?i)(?<!<)\bssid\s*[:=]?\s*[\"']?(?!<)[^\s<\"']"),
    "journal field": re.compile(r"_HOSTNAME|_MACHINE_ID|_BOOT_ID"),
}


def identifiers(text, words=()):
    """[(what, the match)] for everything in `text` that could identify a person, device or network."""
    found = [(what, m.group(0)) for what, rx in SHAPES.items() for m in rx.finditer(text)]
    low = text.lower()
    found += [("planted or local name", w) for w in words if w and len(w) > 2 and w.lower() in low]
    return found


def entry(i, who, msg, t0=1_800_000_000):
    e = {"__REALTIME_TIMESTAMP": str((t0 + i) * 1_000_000), "MESSAGE": msg, "_HOSTNAME": fx.PLANTED["host"]}
    if who:
        e["SYSLOG_IDENTIFIER"] = who
    return e


def real_log_cases():
    """Every capitalised name in real_logs.py, as (name, journal entries, sysfs text or None). Lists of tuples are
    journal lines (time, [sender,] message); strings are both logged line by line and laid down as the charger
    chip's status_detailed and the daemon's typec_contract. A new fixture there is covered without a change here."""
    out = []
    for name in sorted(n for n in dir(rl) if n.isupper()):
        v = getattr(rl, name)
        if isinstance(v, str):
            lines = [("deckard_charge_daemon", l) for l in v.splitlines() if l.strip()]
            text = v
        elif isinstance(v, (list, tuple)):
            lines = [(x[1] if len(x) == 3 else "deckard_charge_daemon", x[-1]) if isinstance(x, tuple)
                     else ("deckard_charge_daemon", x) for x in v]
            text = None
        else:
            continue
        out.append((name, [entry(i, who, msg) for i, (who, msg) in enumerate(lines)], text))
    return out


HEADSETS = {      # the synthetic headsets the other tests use (fixtures.headset arguments)
    "charging": {},
    "unplugged": dict(online=0, partner=False, contract_v=None, bat_ua=-400_000),
    "never seen": dict(online=0, partner=False, contract_v=None, bat_ua=-420_000, soc=54, charge_uah=2_100_000),
    "qph2 stuck": dict(detail={"Input OK": 0, "QPH2": 1}, bat_ua=-300_000),
    "5 V only": dict(contract_v=5.0, bat_ua=100_000),
    "50 mA signature": dict(aicl=(66560, 0), bat_ua=-300_000),
    "full": dict(soc=100, bat_ua=0),
}


class ReportPrivacy(unittest.TestCase):
    def setUp(self):
        p = fx.PLANTED
        self.d = tempfile.mkdtemp(prefix="cw-privacy-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.root = os.path.join(self.d, "root")
        self.home = os.path.join(self.d, "home", p["user"])
        self.state = os.path.join(self.d, "state")
        self.out = os.path.join(self.d, "out")
        for x in (self.home, self.state, self.out, os.path.join(self.d, "bin")):
            os.makedirs(x)
        stub = os.path.join(self.d, "bin", "journalctl")
        with open(stub, "w") as f:     # honours -t (any of the senders), -k and _TRANSPORT=kernel
            f.write(f"#!{sys.executable}\nimport json, os, sys\na = sys.argv[1:]\n"
                    f"kernel = '-k' in a or '_TRANSPORT=kernel' in a\n"
                    f"want = {{a[i + 1] for i, x in enumerate(a) if x == '-t'}}\n"
                    f"path = os.path.join({self.d!r}, 'kernel.json' if kernel else 'daemon.json')\n"
                    f"for l in open(path) if os.path.exists(path) else ():\n"
                    f"    if kernel or json.loads(l).get('SYSLOG_IDENTIFIER') in want:\n"
                    f"        sys.stdout.write(l)\n")
        os.chmod(stub, 0o755)
        gecos = unittest.mock.Mock(pw_gecos=p["full_name"] + ",,,")
        for patch in (
                unittest.mock.patch.dict(os.environ, {"PATH": os.path.join(self.d, "bin") + os.pathsep +
                                                      os.environ["PATH"], "HOME": self.home}),
                unittest.mock.patch.object(cw, "STATE_DIR", self.state),
                unittest.mock.patch.object(cw.socket, "gethostname", lambda: p["host"]),
                unittest.mock.patch.object(cw.getpass, "getuser", lambda: p["user"]),
                unittest.mock.patch("pwd.getpwuid", lambda *_: gecos)):
            patch.start(); self.addCleanup(patch.stop)
        # the names that must never show: the planted ones, and this machine's real ones
        import getpass, socket
        self.words = sorted(set(fx.PLANTED.values()) | {self.home, self.d})
        self.local = [w for w in (socket.gethostname(), getpass.getuser()) if len(w) > 2]

    def journal(self, daemon=(), kernel=()):
        for name, rows in (("daemon.json", daemon), ("kernel.json", kernel)):
            with open(os.path.join(self.d, name), "w") as f:
                f.write("".join(json.dumps(e) + "\n" for e in rows))

    def events(self, rows):
        with open(os.path.join(self.state, "events.jsonl"), "w") as f:
            f.write("".join(json.dumps(e) + "\n" for e in rows))

    def report(self, guided=False, answers=None, replug=None):
        """The report's text. guided: a scripted person answers; `replug` is the headset after 'plug it back in'."""
        ans = dict({"Is a charger": "y", "Which charger": "Test 45 W, its cable", "Optional sleep": "n"}, **(answers or {}))
        tick = [0.0]

        def ask(prompt):
            for k, v in ans.items():
                if prompt.startswith(k):
                    return v
            if prompt.startswith("Plug") and replug:
                replug()
            return ""
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            path = cw.run_report(root=self.root, ask=ask, out_dir=self.out, guided=guided, watch_s=20, poll=0,
                                 clock=lambda: tick.__setitem__(0, tick[0] + 10) or tick[0], slept=lambda: 0.0)
        with open(path) as f:
            return f.read()

    def bundle(self):
        """{file name: text} of a collect archive made now."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            path = cw.collect_bundle(root=self.root, minutes=5, out_dir=self.out, now=1_800_000_200,
                                     state_dir=self.state)
        with tarfile.open(path) as tar:
            for m in tar.getmembers():
                self.assertEqual((m.uid, m.gid, m.uname, m.gname), (0, 0, "", ""), m.name)
            return {m.name: tar.extractfile(m).read().decode() for m in tar.getmembers()}

    def clean(self, text, where, words=None):
        bad = identifiers(text, self.words + self.local if words is None else words)
        self.assertEqual(bad, [], f"{where}: {len(bad)} identifier(s) in the output: {bad[:12]}")

    # ---- every fixture ----

    def test_real_logs_come_out_clean_and_whole(self):
        """Each real #2879 log goes through report and collect: nothing identifying comes out, and no line of
        the log is changed by the scrub (a real charging log must not be damaged by it)."""
        cases = real_log_cases()
        self.assertGreaterEqual(len(cases), 9, [c[0] for c in cases])
        for name, entries, text in cases:
            with self.subTest(fixture=name):
                shutil.rmtree(self.root, ignore_errors=True)
                fx.headset(self.root)
                if text is not None:
                    for rel in ("sys/class/power_supply/pm0000-charger/status_detailed",
                                "run/deckardcharger/typec_contract"):
                        with open(os.path.join(self.root, rel), "w") as f:
                            f.write(text)
                self.journal(daemon=entries, kernel=[entry(i, None, e["MESSAGE"]) for i, e in enumerate(entries)])
                rep = self.report()
                self.clean(rep, f"report, {name}")
                files = self.bundle()
                for fn, body in files.items():
                    self.clean(body, f"collect {fn}, {name}")
                for e in entries:
                    self.assertIn(e["MESSAGE"], rep, f"{name}: a real log line was changed or dropped")
                    self.assertIn(e["MESSAGE"], "".join(files.values()), name)
                self.assertNotRegex("".join(l for l in rep.splitlines() if "deckard_charge_daemon:" in l
                                            or "typec-logger-wrapper.sh:" in l), r"<[a-z]+>", name)

    def test_synthetic_headsets_come_out_clean(self):
        for name, kw in HEADSETS.items():
            with self.subTest(headset=name):
                shutil.rmtree(self.root, ignore_errors=True)
                fx.headset(self.root, **kw)
                blocks = [dict(qph=2, cur=0.0, stat="Not charging", fg_cur=-0.5), {}, dict(online=0, usb_v=0.0)]
                self.journal(daemon=[json.loads(l) for l in fx.journal(blocks).splitlines()])
                self.clean(self.report(), f"report --quick, {name}")
                self.clean(self.report(guided=True, replug=lambda: fx.headset(self.root, **kw)), f"report, {name}")
                for fn, body in self.bundle().items():
                    self.clean(body, f"collect {fn}, {name}")

    # ---- the hostile headset: an identifier in every place the report reads ----

    def hostile(self):
        p = fx.PLANTED
        fx.hostile_headset(self.root)
        self.journal(*fx.hostile_journal())
        self.events([
            {"t": 1_800_000_050, "event": "start", "source": "daemon", "shutdown_at": 0, "push": ["ntfy"]},
            {"t": 1_800_000_060, "event": "alert", "alert": "stuck", "sample": {"soc": 41, "usb_neg_v": 15.0}},
            {"t": 1_800_000_070, "event": "collected", "alert": "stuck",
             "path": f"{self.home}/charge-watch-logs-20270115T080110Z.tar.gz"},
            {"t": 1_800_000_080, "event": "note", "text": f"by {p['user']} on {p['host']} {p['mac']} {p['ipv6']}"}])
        return p

    def test_hostile_report(self):
        p = self.hostile()
        charger = f"Anker 65 W from {p['full_name']}'s desk, {p['ipv4']}, serial: {p['usb_serial']}"
        for guided in (False, True):
            with self.subTest(guided=guided):
                text = self.report(guided=guided, answers={"Which charger": charger},
                                   replug=lambda: fx.hostile_headset(self.root))
                self.clean(text, "report")
                # still a useful report: the charging facts are all there
                for keep in ("max1720x_bat_0-00/capacity = 50", "tcpm-source-psy-0/online = 1", "PDO 3: type 0, 15000 mV",
                             "USB(1) - V: 15.1, Neg: 15.0", "pm8550b-charger: QPH2 entered", "tcpm-source-psy-0: VBUS on",
                             "identity/id_header = 0x2b890000", "build 20261106.1", "typec_contract = Voltage=15000mV"):
                    self.assertIn(keep, text)
                # and it says what it took out
                for marker in ("<mac>", "<ip>", "<serial>", "<host>", "<user>", "<uuid>", "<id>", "<email>", "<name>"):
                    self.assertIn(marker, text, marker)
                self.assertIn("serial_number = <removed", text)
                self.assertIn("left out", text.split("== Kernel log", 1)[1].split("== charge-watch's own", 1)[0])
                if guided:
                    summary = cw.summary_line(os.path.join(self.out, sorted(os.listdir(self.out))[-1]))
                    self.clean(json.dumps(summary), "summary line (the public table row)")
                    self.assertTrue(summary["charger"].startswith("Anker 65 W"), summary)

    def test_hostile_collect(self):
        self.hostile()
        files = self.bundle()
        self.assertEqual(len(files), 7)
        for fn, body in files.items():
            self.clean(fn + "\n" + body, f"collect {fn}")
        text = "".join(files.values())
        for keep in ("max1720x_bat_0-00/capacity = 50", "PDO 3: type 0, 15000 mV", "USB(1) - V: 15.1, Neg: 15.0",
                     "pm8550b-charger: QPH2 entered"):
            self.assertIn(keep, text)

    def test_the_scrub_itself(self):
        """One line per kind of identifier: the marker it leaves, and what it must leave alone."""
        p = self.hostile()
        s = cw.scrubber(self.root)
        for raw, want in (
                (f"peer {p['mac']}", "peer <mac>"), (p["mac_dashes"], "<mac>"), (p["mac_dots"], "<mac>"),
                (f"bdaddr {p['mac_bare']}", "bdaddr <id>"),
                (f"sony_controller_battery_{p['mac'].replace(':', '_')}", "sony_controller_battery_<mac>"),
                (p["ipv4"], "<ip>"), (p["ipv6"], "<ip>"), (p["ipv6_link"] + "%wlan0", "<ip>%wlan0"),
                (p["uuid"], "<uuid>"), (p["machine_id"], "<id>"), (p["email"], "<email>"),
                (f"on {p['host']}, {p['host'].upper()}, {p['pretty_host']}", "on <host>, <host>, <host>"),
                (f"by {p['user']} ({p['full_name']})", "by <user> (<name>)"),
                (f"{self.home}/x.txt", "~/x.txt"), (f"/home/{p['other_user']}/x", "/home/<user>/x"),
                (f"/var/home/{p['other_user']}", "/var/home/<user>"),
                (f"/run/media/{p['other_user']}/{p['volume']}/a", "/run/media/<user>/<volume>/a"),
                (f"SerialNumber: {p['usb_serial']}", "SerialNumber: <serial>"),
                (f"serial no {p['usb_serial']}", "serial no <serial>"), (f"S/N: {p['usb_serial']}", "S/N: <serial>"),
                (f"charger serial {p['usb_serial']} ok", "charger serial <serial> ok"),
                (f"SSID \"{p['ssid']}\" joined", "SSID <ssid> joined"), (f"ssid={p['ssid']}", "ssid=<ssid>")):
            self.assertEqual(s(raw), want, raw)
        for same in ("11-24 18:01:57Z deckard_charge_daemon: QPH(1) - Sel: 1->2; Load: 0xE",
                     "BCL(1): l0=3600 l1=3600 [00000000 00000000 00000000]",
                     "[ 5457.383879]  PDO 5: type 3, PPS 3300-15000 mV, 3000 mA",
                     "QPH2 AICL Timeout (aicl_state 0x00010400), Trying anyway",
                     "CHG TEMP - 0x0101 OK: 1/1, CHG: 0/0, SMB: 0/0, WLS: 0/0, USB: 0/0, Cold: 0/0, Hot: 0/0, WarmCool: 0",
                     "sys/class/power_supply/max1720x_bat_0-00/charge_now", "serial console ttyMSM0 enabled",
                     "hid 0005:054C:0CE6.0005 registered", "kernel 6.11.11-valve12-1-neptune-611", "build 20261106.1"):
            self.assertEqual(s(same), same)

    def test_the_events_file_never_holds_the_user_name(self):
        """collect_on_alert logs where its archive went: as ~/…, since people attach events.jsonl by hand."""
        auto = cw.AutoCollect(True, bundle=lambda: os.path.join(self.home, "charge-watch-logs-X.tar.gz"))
        auto.step("stuck").join(5)
        with open(os.path.join(self.state, "events.jsonl")) as f:
            raw = f.read()
        self.assertIn('"path": "~/charge-watch-logs-X.tar.gz"', raw)
        self.clean(raw, "events.jsonl")

    def test_the_detector_sees_what_it_should(self):
        """The patterns this test relies on do fire on each planted value, and stay quiet on a clean report."""
        p = fx.PLANTED
        for key in ("mac", "mac_dashes", "mac_dots", "mac_bare", "ipv4", "ipv6", "ipv6_link", "uuid", "machine_id",
                    "email"):
            self.assertTrue(identifiers(f"x {p[key]} y"), key)
        for line in (f"/home/{p['user']}/a", f"/var/home/{p['user']}", f"/run/media/{p['user']}/{p['volume']}",
                     f"SerialNumber: {p['usb_serial']}", f"S/N: {p['usb_serial']}", f"SSID \"{p['ssid']}\"",
                     '{"_HOSTNAME": "x"}'):
            self.assertTrue(identifiers(line), line)
        for line in ("/home/<user>/x", "SerialNumber: <serial>", "SSID <ssid>", "peer <mac> at <ip>",
                     "/run/media/<user>/<volume>/a"):
            self.assertEqual(identifiers(line), [], line)


if __name__ == "__main__":
    unittest.main()
