#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# release.sh: build a release of one commit that anyone can rebuild byte for byte and compare.
#
#   tools/release.sh [--ref REF] [--out DIR] [--exclude PATH]...     build into DIR (default dist/)
#   tools/release.sh --repro-check [--ref REF] [--exclude PATH]...   build twice, in two temp dirs, with different
#                                                                    TZ, umask, locale and git config; compare
#
# Output, in DIR:
#   NAME-VERSION.tar.gz      `git archive` of REF: entries in git's tree order, every mtime the commit time
#                            (SOURCE_DATE_EPOCH), owner root/0, modes 644/755 whatever your tar.umask says,
#                            then `gzip -n -9` (no file name or time in the gzip header)
#   NAME-VERSION.cdx.json    CycloneDX 1.6 SBOM: the release, every file in the tarball with its sha256, the host
#                            programs it runs (it has no third-party Python packages: stdlib only)
#   SHA256SUMS               `sha256sum -c SHA256SUMS` checks both files above
#
# It builds what is COMMITTED at REF, never the working tree, so local edits cannot slip in. VERSION is REF's tag
# without a leading v when REF is tagged exactly, else untagged-<12-hex commit>. The time comes from the commit, never
# from the clock or from a SOURCE_DATE_EPOCH already in your environment, so every builder gets the same bytes.
#
# Paths that must never ship: list them, one per line, in .git/info/release-exclude (local to your clone, never
# committed) or pass --exclude. As a guard the build stops if the tarball still holds a directory named `private`.
#
# To check a published release: clone the repo, check out the tag, run this, compare your SHA256SUMS with the
# published one. If your gzip differs, compare the tar inside instead: `gzip -dc NAME-VERSION.tar.gz | sha256sum`
# against the `release:tar-sha256` property in the SBOM.
#
# Needs git, gzip and python3. Reads only the repo; writes only DIR (and temp dirs it removes). No network.
set -euo pipefail

NAME=charge-watch                                       # copying this to another repo: change these two lines
REPO_URL=https://github.com/frame-commons/charge-watch

self="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
ref=HEAD out="" repro=0
excludes=()
usage() { sed -n '3,6p' "$self" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
    case "$1" in
        --ref) ref=$2; shift 2 ;;
        --out) out=$2; shift 2 ;;
        --exclude) excludes+=("$2"); shift 2 ;;
        --repro-check) repro=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "release.sh: unknown option $1 (try --help)" >&2; exit 2 ;;
    esac
done

top=$(git rev-parse --show-toplevel 2>/dev/null) || { echo "release.sh: not inside a git checkout" >&2; exit 2; }
cd "$top"
commit=$(git rev-parse --verify --quiet "$ref^{commit}") || { echo "release.sh: no commit $ref" >&2; exit 2; }

if [ "$repro" = 1 ]; then
    a=$(mktemp -d) b=$(mktemp -d) hostile=$(mktemp)
    trap 'rm -rf "$a" "$b" "$hostile"' EXIT
    printf '[tar]\n\tumask = 0077\n[core]\n\tautocrlf = true\n\teol = crlf\n' > "$hostile"
    args=(--ref "$commit")
    for x in ${excludes[@]+"${excludes[@]}"}; do args+=(--exclude "$x"); done
    (umask 022; TZ=UTC LC_ALL=C bash "$self" "${args[@]}" --out "$a/dist") >/dev/null
    (umask 077; TZ=Pacific/Kiritimati LC_ALL=C.UTF-8 GIT_CONFIG_GLOBAL="$hostile" SOURCE_DATE_EPOCH=1 bash "$self" "${args[@]}" --out "$b/dist") >/dev/null
    bad=0
    for f in "$a"/dist/*; do
        n=$(basename "$f")
        if cmp -s "$f" "$b/dist/$n"; then echo "same  $n"; else echo "DIFFERENT  $n"; bad=1; fi
    done
    [ "$(ls "$a/dist" | wc -l)" = "$(ls "$b/dist" | wc -l)" ] || { echo "DIFFERENT  file lists"; bad=1; }
    cat "$a/dist/SHA256SUMS"
    if [ "$bad" = 0 ]; then echo "reproducible: two builds of ${commit:0:12} are byte-identical"; exit 0; fi
    echo "NOT reproducible: the builds differ" >&2; exit 1
fi

tag=$(git describe --tags --exact-match "$commit" 2>/dev/null || true)
if [ -n "$tag" ]; then version=${tag#v}; else version="untagged-${commit:0:12}"; fi
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct "$commit")
export SOURCE_DATE_EPOCH
base="$NAME-$version"

xfile=$(git rev-parse --git-path info/release-exclude)
if [ -f "$xfile" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ""|"#"*) ;; *) excludes+=("$line") ;; esac
    done < "$xfile"
fi
spec=()
if [ ${#excludes[@]} -gt 0 ]; then
    spec=(-- .)
    for x in "${excludes[@]}"; do spec+=(":(exclude)$x"); done
fi

out=${out:-$top/dist}
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# -c settings beat anything in your git config that would change the bytes: tar.umask (modes) and eol conversion.
git -c tar.umask=0022 -c core.autocrlf=false -c core.eol=lf \
    archive --format=tar --prefix="$base/" "$commit" ${spec[@]+"${spec[@]}"} > "$work/$base.tar"
gzip -n -9 -c < "$work/$base.tar" > "$work/$base.tar.gz"

python3 -I - "$work" "$base" "$NAME" "$version" "$commit" "$REPO_URL" "$tag" <<'PY'
import hashlib, json, sys, tarfile, time, uuid, os
work, base, name, version, commit, repo, tag = sys.argv[1:]
epoch = int(os.environ["SOURCE_DATE_EPOCH"])
sha = lambda b: hashlib.sha256(b).hexdigest()
tar_path, tgz_path = f"{work}/{base}.tar", f"{work}/{base}.tar.gz"
files = []
with tarfile.open(tar_path) as t:
    for m in t.getmembers():
        parts = m.name.split("/")
        if "private" in parts[:-1] or (m.isdir() and parts[-1] == "private"):
            sys.exit(f"release.sh: refusing to ship {m.name}: it sits in a directory named private "
                     "(add it to .git/info/release-exclude or pass --exclude)")
        if m.isfile():
            rel = m.name.split("/", 1)[1]
            files.append((rel, sha(t.extractfile(m).read()), m.mode & 0o777))
if not files:
    sys.exit("release.sh: the archive is empty")
tgz = open(tgz_path, "rb").read()
purl = f"pkg:github/{'/'.join(repo.rstrip('/').split('/')[-2:])}@{version}"
host = [  # what the release runs on the user's machine; the host provides each, at whatever version it has
    ("python3", "required", "runs charge_watch.py (standard library only)"),
    ("systemd", "required", "systemctl --user runs the service; journalctl reads the charge daemon's log"),
    ("wpctl", "optional", "PipeWire: unmutes and raises the volume to speak a warning, then puts it back"),
    ("pw-play", "optional", "plays the voice clips (paplay or aplay when absent)"),
    ("espeak-ng", "optional", "speech when no clip fits (espeak or spd-say when absent)"),
    ("notify-send", "optional", "desktop notification"),
    ("pkexec", "optional", "SteamOS power-off for the opt-in low-battery shutdown (systemctl poweroff elsewhere)"),
    ("ffmpeg", "excluded", "maintainers only: tools/make-voice.py converts the voice clips with it"),
]
dev = [  # used only to remake the voice clips (tools/make-voice.py); not in the release's runtime, not pinned
    ("kokoro", "Kokoro-82M text-to-speech, pip package; downloads its model from Hugging Face on first use"),
    ("numpy", "used by tools/make-voice.py with kokoro"),
]
root = f"{name}@{version}"
bom = {
    "bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
    "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'{repo}@{commit}')}",
    "metadata": {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)),
        "tools": {"components": [{"type": "application", "name": "release.sh", "description": "tools/release.sh in this repo"}]},
        "component": {
            "type": "application", "bom-ref": root, "name": name, "version": version, "purl": purl,
            "licenses": [{"license": {"id": "MIT"}}],
            "hashes": [{"alg": "SHA-256", "content": sha(tgz)}],
            "externalReferences": [{"type": "vcs", "url": repo, "comment": f"commit {commit}" + (f", tag {tag}" if tag else "")}],
            "properties": [{"name": "release:tar-sha256", "value": sha(open(tar_path, "rb").read())},
                           {"name": "release:source-date-epoch", "value": str(epoch)},
                           {"name": "release:commit", "value": commit}],
        },
    },
    "components": (
        [{"type": "file", "bom-ref": f"file:{p}", "name": p, "hashes": [{"alg": "SHA-256", "content": h}],
          "properties": [{"name": "release:mode", "value": f"{mode:o}"}]} for p, h, mode in files]
        + [{"type": "application", "bom-ref": f"host:{n}", "name": n, "scope": s, "description": d,
            "properties": [{"name": "release:provided-by", "value": "host"}]} for n, s, d in host]
        + [{"type": "library", "bom-ref": f"dev:{n}", "name": n, "scope": "excluded", "description": d,
            "purl": f"pkg:pypi/{n}"} for n, d in dev]),
    "services": [  # where it sends anything over the network: only the phone pushes you turn on (off by default)
        {"bom-ref": f"svc:{n}", "name": n, "endpoints": [e], "authenticated": a, "x-trust-boundary": True,
         "data": [{"flow": "outbound", "classification": "the warning title and text (webhook also: kind, battery %, time)"}],
         "description": "opt-in phone push; config.json push." + k}
        for n, e, a, k in (("ntfy", "https://ntfy.sh/<your-topic>", False, "ntfy"),
                           ("pushover", "https://api.pushover.net/1/messages.json", True, "pushover_user + pushover_token"),
                           ("discord", "<your webhook url>", False, "discord"),
                           ("webhook", "<your url>", False, "webhook"))],
    "dependencies": [
        {"ref": root, "dependsOn": [f"host:{n}" for n, s, _ in host if s != "excluded"]},
    ],
}
with open(f"{work}/{base}.cdx.json", "w") as f:
    json.dump(bom, f, indent=1, sort_keys=True)
    f.write("\n")
with open(f"{work}/SHA256SUMS", "w") as f:
    for n in (f"{base}.tar.gz", f"{base}.cdx.json"):
        f.write(f"{sha(open(f'{work}/{n}', 'rb').read())}  {n}\n")
PY

rm -f "$work/$base.tar"
for f in "$base.tar.gz" "$base.cdx.json" SHA256SUMS; do mv -f "$work/$f" "$out/$f"; done
echo "built $base from ${commit:0:12} (SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH) in $out:"
sed 's/^/  /' "$out/SHA256SUMS"
