# Release recipe: a release anyone can check

The steps any frame-commons repo copies so that a stranger can answer three questions about a release without
trusting us: *is this the code in the repo?* (rebuild it, same bytes), *what is in it?* (the SBOM), *did the
maintainer publish it?* (the signature). charge-watch is the first repo to follow it.

## What a user runs today, and what it fetches

The install line (README, `steam-frame.yml`) is:

```sh
git clone https://github.com/frame-commons/charge-watch && cd charge-watch && ./install.sh
```

| # | What | Network | Pinned? |
|---|---|---|---|
| 1 | `git clone` of the default branch | GitHub, over HTTPS | **No.** Whatever `main` is at that moment; no tag, no commit, no signature check |
| 2 | Update: `git pull && ./install.sh` | GitHub | **No.** Same moving `main` |
| 3 | `install.sh` | **none** | Copies files from the checkout only: `charge_watch.py` to `~/.local/bin`, the systemd user unit, `voice/*.wav`, and `config.example.json` (mode 600, only if no settings exist yet). Then `systemctl --user` enables and restarts the service |
| 4 | The service at run time | only the phone pushes you turn on: ntfy, Pushover, Discord or your webhook (all empty in `config.example.json`) | The endpoint is yours. Python's standard library only, no packages |
| 5 | Host programs it runs | none | **No, by design.** `python3` via `#!/usr/bin/env python3`, and `journalctl`, `systemctl`, `wpctl`, `pw-play`/`paplay`/`aplay`, `espeak-ng`/`spd-say`, `notify-send` are found on `PATH`, at whatever version the OS ships. The SteamOS power-off helper is an absolute path |
| 6 | `tools/make-voice.py` (maintainers only, to remake the clips on a PC) | `pip install kokoro`; Kokoro downloads its model from Hugging Face on first use. Also needs `ffmpeg` on the PC | **No.** Neither the package nor the model revision is pinned. The clips it made are pinned instead: `voice/SOURCES` lists each one's sha256 |
| 7 | CI (`.github/workflows/test.yml`) | GitHub Actions | Actions pinned by commit SHA (good). `python-version: "3.12"` takes the newest 3.12.x and `ubuntu-latest` moves; both only affect tests, not what ships |

So the one thing to fix is rows 1 and 2: a user installs an unpinned, unsigned branch head. Note also that
`install.sh` does not check the clips against `voice/SOURCES` (a cheap addition, not made here).

## The recipe

### 1. Copy the builder

Copy `tools/release.sh` and `tests/test_release.py` from charge-watch. Change the two lines at the top of the
script (`NAME`, `REPO_URL`) and the host-program and service lists in its SBOM section to what your repo runs.
Add `dist/` to `.gitignore`.

`release.sh` builds the committed tree at a ref, never your working tree:

- `git archive` of the commit: entries in git's own tree order, every mtime the commit time (exported as
  `SOURCE_DATE_EPOCH`; the clock and any `SOURCE_DATE_EPOCH` already in your environment are ignored), owner
  root/0, modes 644/755 with `tar.umask` and eol conversion forced, so your git config cannot change the bytes;
- `gzip -n -9`: no file name or time in the gzip header;
- a CycloneDX 1.6 SBOM (`NAME-VERSION.cdx.json`): the release with its tarball hash, every file in the tarball
  with its sha256 and mode, the host programs it needs (required or optional, provided by the host), the network
  services it can talk to, and maintainer-only tools marked `excluded`. It is written by the script (a stdlib-only
  tool has no package tree to scan), so keep its lists honest when the code changes;
- `SHA256SUMS` over the tarball and the SBOM.

Paths that must never ship go in `.git/info/release-exclude` (one per line, local to your clone, never committed)
or `--exclude`. The build refuses a tarball that still holds a directory named `private`.

### 2. Prove it reproduces

```sh
tools/release.sh --repro-check
```

builds twice in two temp dirs, the second with a different time zone, umask and locale and a hostile git config
(`tar.umask=0077`, `core.autocrlf=true`, a stray `SOURCE_DATE_EPOCH`), and compares every file byte for byte.
Exit 0 means identical.

Proposed CI step (add to the test job after the unit tests; not yet in the workflow):

```yaml
      - run: tools/release.sh --repro-check
```

It needs nothing beyond the runner's git, gzip and Python, and works on the shallow checkout
`actions/checkout` makes.

### 3. Audit what it depends on

For a stdlib-only tool there is no Python package to audit. What is left:

- GitHub Actions used in CI: pin by commit SHA, then check each action's advisories. Note that a
  `name==version` batch query to osv.dev returns nothing for the GitHub Actions ecosystem even for a version
  with a known advisory (OSV does not match versions in that ecosystem), so list all of an action's advisories
  and compare the ranges by hand:
  `curl -s -X POST https://api.osv.dev/v1/query -d '{"package":{"name":"actions/checkout","ecosystem":"GitHub Actions"}}'`
- Any `pip install` a maintainer tool needs: pin it when it matters for what ships.

### 4. Tag, build, sign

1. Tag the exact commit that is on GitHub `main` (`vMAJOR.MINOR.PATCH`), signed (see the open question below).
2. `tools/release.sh --ref vX.Y.Z` builds `NAME-X.Y.Z.tar.gz`, `NAME-X.Y.Z.cdx.json`, `SHA256SUMS`.
3. Sign `SHA256SUMS` (one signature covers both files).
4. Attach all four files to the GitHub release for the tag.

### 5. How a user checks a release

```sh
sha256sum -c SHA256SUMS                     # the files are the ones listed
# check the signature on SHA256SUMS (the command depends on the signing choice)
git clone https://github.com/frame-commons/charge-watch && cd charge-watch
git checkout vX.Y.Z && tools/release.sh --out /tmp/rebuild
diff /tmp/rebuild/SHA256SUMS ../SHA256SUMS  # same bytes: the release is this tag's code
```

If their gzip makes different bytes (another implementation), they compare the tar inside instead:
`gzip -dc NAME-X.Y.Z.tar.gz | sha256sum` against the `release:tar-sha256` property in the SBOM.
Installing from the tarball is the same `./install.sh`; it needs no git.

The README install line then becomes `git clone --branch vX.Y.Z ...` (with `git verify-tag vX.Y.Z` once tags
are signed), so a user installs a known release, not whatever `main` is.

## Open question for the maintainer: how releases are signed

The signing key belongs to the maintainer: nothing here creates or holds one. Three choices:

| | Sigstore keyless (gitsign for the tag, `cosign sign-blob` for `SHA256SUMS`) | SSH key held by the maintainer (`gpg.format=ssh`, `ssh-keygen -Y sign`) | GPG key held by the maintainer |
|---|---|---|---|
| Key to guard | none: a short-lived certificate per signature, from an OIDC login | one private key (best on a hardware token: `ed25519-sk`) | one private key plus subkeys, expiry, revocation |
| What it publishes | the signer's login identity (the account e-mail for a personal login) goes into the public Rekor log for good. Signing from a GitHub Actions workflow instead records the workflow, not a person, but then anyone who can push a tag can sign | only the public key; the principal name is free text | the key's user ID, usually a name and e-mail |
| What a verifier needs | `cosign` / `gitsign` and network access to the log | `ssh-keygen` (already installed) and an `allowed_signers` file in the repo; GitHub shows tags as Verified when the key is added as a signing key | `gpg` and the public key from somewhere they trust |
| Offline | no | yes | yes |

**Recommendation: an SSH signing key on a hardware token, held by the maintainer.** It is the least to set up and
to verify, works offline, exposes no e-mail, and GitHub already understands it. Sigstore is worth revisiting for
signing from CI, once the release step itself runs there.
