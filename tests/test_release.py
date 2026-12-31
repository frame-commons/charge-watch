# SPDX-License-Identifier: MIT
"""tools/release.sh on a throwaway git repo: two builds byte-identical, a hostile git config changes nothing, the
SBOM's file hashes match the tarball, excluded and `private` paths never ship."""
import gzip, hashlib, io, json, os, shutil, subprocess, tarfile, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RELEASE = os.path.join(os.path.dirname(HERE), "tools", "release.sh")
HAVE = all(shutil.which(x) for x in ("git", "gzip", "bash"))


def slurp(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def sh(*args, cwd, env=None, check=True):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=check)


@unittest.skipUnless(HAVE, "needs git, gzip and bash")
class Release(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "tools"))
        os.makedirs(os.path.join(self.repo, "tests", "private"))
        shutil.copy(RELEASE, os.path.join(self.repo, "tools", "release.sh"))
        for path, text in (("a.py", "print('a')\n"), ("b/c.txt", "c\r\n"), ("tests/private/x.log", "secret\n"),
                           ("tests/test_private_x.py", "pass\n")):
            p = os.path.join(self.repo, path); os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", newline="") as f:
                f.write(text)
        os.chmod(os.path.join(self.repo, "a.py"), 0o755)
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_AUTHOR_DATE": "@1700000000 +0000",
                    "GIT_COMMITTER_DATE": "@1700000000 +0000"}
        sh("git", "init", "-q", cwd=self.repo, env=self.env)
        sh("git", "add", "-A", cwd=self.repo, env=self.env)
        sh("git", "commit", "-qm", "x", cwd=self.repo, env=self.env)
        self.excl = ["--exclude", "tests/private", "--exclude", "tests/test_private_x.py"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, out, env=None, extra=()):
        return sh("bash", "tools/release.sh", "--out", out, *self.excl, *extra, cwd=self.repo, env=env or self.env)

    def test_two_builds_identical_even_with_hostile_config(self):
        hostile = os.path.join(self.tmp, "gitconfig")
        with open(hostile, "w") as f:
            f.write("[tar]\n\tumask = 0077\n[core]\n\tautocrlf = true\n")
        self.build(os.path.join(self.tmp, "one"))
        self.build(os.path.join(self.tmp, "two"), env={**self.env, "GIT_CONFIG_GLOBAL": hostile, "TZ": "Asia/Tokyo",
                                                       "SOURCE_DATE_EPOCH": "1"})
        names = sorted(os.listdir(os.path.join(self.tmp, "one")))
        self.assertEqual(names, sorted(os.listdir(os.path.join(self.tmp, "two"))))
        self.assertEqual(len(names), 3)
        for n in names:
            with open(os.path.join(self.tmp, "one", n), "rb") as a, open(os.path.join(self.tmp, "two", n), "rb") as b:
                self.assertEqual(a.read(), b.read(), n)

    def test_tarball_contents_sbom_and_sums(self):
        out = os.path.join(self.tmp, "dist")
        self.build(out)
        tgz = [n for n in os.listdir(out) if n.endswith(".tar.gz")][0]
        raw = slurp(os.path.join(out, tgz))
        self.assertEqual(raw[4:8], b"\0\0\0\0")             # gzip -n: no time in the header
        self.assertFalse(raw[3] & 0x08)                      # ... and no file name
        with tarfile.open(fileobj=io.BytesIO(raw)) as t:
            members = {m.name.split("/", 1)[1]: m for m in t.getmembers() if m.isfile()}
            data = {n: t.extractfile(m).read() for n, m in members.items()}
        self.assertEqual(set(members), {"a.py", "b/c.txt", "tools/release.sh"})
        self.assertEqual(data["b/c.txt"], b"c\r\n")          # bytes as committed
        self.assertEqual(members["a.py"].mode & 0o777, 0o755)
        self.assertEqual(members["b/c.txt"].mode & 0o777, 0o644)
        self.assertTrue(all(m.mtime == 1700000000 and m.uid == 0 for m in members.values()))
        bom = json.loads(slurp(os.path.join(out, tgz.replace(".tar.gz", ".cdx.json")), "r"))
        self.assertEqual(bom["bomFormat"], "CycloneDX")
        self.assertEqual(bom["metadata"]["timestamp"], "2023-11-14T22:13:20Z")
        files = {c["name"]: c["hashes"][0]["content"] for c in bom["components"] if c["type"] == "file"}
        self.assertEqual(files, {n: hashlib.sha256(b).hexdigest() for n, b in data.items()})
        props = {p["name"]: p["value"] for p in bom["metadata"]["component"]["properties"]}
        self.assertEqual(props["release:tar-sha256"], hashlib.sha256(gzip.decompress(raw)).hexdigest())
        self.assertEqual(bom["metadata"]["component"]["hashes"][0]["content"], hashlib.sha256(raw).hexdigest())
        self.assertTrue(bom["metadata"]["component"]["version"].startswith("untagged-"))
        sums = sh("sha256sum", "-c", "SHA256SUMS", cwd=out, check=False) if shutil.which("sha256sum") else None
        if sums:
            self.assertEqual(sums.returncode, 0, sums.stdout + sums.stderr)

    def test_tag_names_the_version(self):
        sh("git", "tag", "v1.2.3", cwd=self.repo, env=self.env)
        out = os.path.join(self.tmp, "dist")
        self.build(out)
        self.assertIn("charge-watch-1.2.3.tar.gz", os.listdir(out))

    def test_private_dir_refused_without_exclude(self):
        r = sh("bash", "tools/release.sh", "--out", os.path.join(self.tmp, "d"), cwd=self.repo, env=self.env,
               check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("private", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "d", "SHA256SUMS")))

    def test_local_exclude_file(self):
        with open(os.path.join(self.repo, ".git", "info", "release-exclude"), "w") as f:
            f.write("# never ship\ntests/private\ntests/test_private_x.py\n")
        r = sh("bash", "tools/release.sh", "--out", os.path.join(self.tmp, "d"), cwd=self.repo, env=self.env)
        self.assertIn("built charge-watch-untagged-", r.stdout)

    def test_repro_check(self):
        r = sh("bash", "tools/release.sh", "--repro-check", *self.excl, cwd=self.repo, env=self.env)
        self.assertIn("byte-identical", r.stdout)


if __name__ == "__main__":
    unittest.main()
