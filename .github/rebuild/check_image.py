#!/usr/bin/env python3
"""Checks for the one-off clean release-image rebuild (enhancedchannelmanager-ti8zp).

Stdlib only, so it runs on a bare GitHub runner and on a developer machine.

Subcommands:

  oci-digest ARCHIVE
      Print the manifest digest recorded in an OCI image archive's index.json.

  scan ROOTFS [--app-dir /app]
      Scan an exported image filesystem. Exits 1 on any finding:
        * test files under the app directory (a ``tests`` directory, any
          ``conftest.py``, or a ``test_*.py`` / ``*_test.py`` other than the
          operator script ``test_dispatcharr_api.py``, which every release
          image, including the current dev one, ships on purpose);
        * the leaked provider hostname (bead 9w61z) anywhere in the
          filesystem, written in a URL or bare;
        * a numeric Xtream Codes style password (``/live/<user>/<digits>/``,
          ``password=<digits>`` or ``"password": "<digits>"``) other than the
          fake ``00000000``;
        * a scrubbed shipped file that no longer carries its fake replacement.

  scan-tree ROOT
      Run the hostname and numeric-password rules over a source checkout
      (skipping .git and node_modules). Exits 1 on any finding.

  self-test
      Prove each scan rule finds a planted finding and passes a clean tree.

The hostname is compared by SHA-256, the same digest the dev guard test
``backend/tests/security/test_9naez_leaked_test_credential_absent.py`` stores.
A provider's public domain is not a secret. No password is encoded here in any
form, hashed or not: a hash of a short numeric secret is reversible by trying
every candidate. The password rule is structural instead.

Findings are reported by path and rule only; matched text is never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

# bead 9w61z: the provider hostname from the leaked stream URL, lowercased.
# Same value as LEAKED_HOSTNAME_SHA256S in the dev guard test.
LEAKED_HOSTNAME_SHA256S = frozenset(
    {"3f8e11a0293888fefdbfa0f9c471f9a2f5d4173deed4d3e6bded81a2e54b2cca"}
)

FAKE_PASSWORD = b"00000000"
FAKE_HOST = b"provider.example.invalid"

# Shipped (non-test) files whose comments carried the leaked hostname and now
# carry the fake host instead, with the minimum number of occurrences. Paths
# are relative to the app directory. A file that disappeared or lost its fake
# value means the image was not built from the scrubbed tree.
SCRUBBED_SHIPPED_FILES = {
    "bandwidth_tracker.py": 5,
    "routers/stats.py": 1,
}

ALLOWED_TEST_NAMED_FILES = frozenset({"test_dispatcharr_api.py"})

# A dotted, domain-shaped token. Every contiguous run of two or more of its
# labels is hashed, so the hostname is found inside a longer name too.
DOMAIN_TOKEN = re.compile(rb"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")

NUMERIC_PASSWORD_RULES = (
    ("xtream-url-password", re.compile(rb"/live/[^/\s'\"`<>]{1,64}/(\d{6,12})/")),
    ("query-password", re.compile(rb"[?&]password=(\d{6,12})(?![0-9])")),
    ("json-password", re.compile(rb"[\"']password[\"']\s*:\s*[\"'](\d{6,12})[\"']")),
)

GZIP_MAGIC = b"\x1f\x8b"


class Scanner:
    def __init__(self, host_digests: frozenset[str] = LEAKED_HOSTNAME_SHA256S):
        self.host_digests = host_digests
        self._token_cache: dict[bytes, bool] = {}

    def _token_matches(self, token: bytes) -> bool:
        cached = self._token_cache.get(token)
        if cached is not None:
            return cached
        labels = token.split(b".")
        hit = False
        for start in range(len(labels)):
            for end in range(start + 2, len(labels) + 1):
                candidate = b".".join(labels[start:end])
                if hashlib.sha256(candidate).hexdigest() in self.host_digests:
                    hit = True
                    break
            if hit:
                break
        if len(self._token_cache) < 2_000_000:
            self._token_cache[token] = hit
        return hit

    def has_leaked_host(self, data: bytes) -> bool:
        lowered = data.lower()
        return any(self._token_matches(m) for m in set(DOMAIN_TOKEN.findall(lowered)))

    @staticmethod
    def numeric_password_rules(data: bytes) -> list[str]:
        found = []
        for name, rule in NUMERIC_PASSWORD_RULES:
            if any(value != FAKE_PASSWORD for value in rule.findall(data)):
                found.append(name)
        return found


def _contents(path: Path, data: bytes):
    """The file's bytes, plus its decompressed bytes when it is gzip."""
    yield data
    if data[:2] == GZIP_MAGIC:
        import gzip

        try:
            yield gzip.decompress(data)
        except (OSError, EOFError):
            pass


def test_file_findings(root: Path, app_dir: str) -> list[str]:
    app = root / app_dir.lstrip("/")
    if not app.is_dir():
        return [f"app directory {app_dir} missing"]
    findings = []
    for directory, subdirectories, filenames in os.walk(app):
        rel_dir = Path(directory).relative_to(root)
        for name in subdirectories:
            if name in ("tests", "test"):
                findings.append(f"/{rel_dir / name}: test directory")
        for name in filenames:
            if name == "conftest.py":
                findings.append(f"/{rel_dir / name}: conftest.py")
            elif (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py"):
                if name not in ALLOWED_TEST_NAMED_FILES or rel_dir != Path(app_dir.lstrip("/")):
                    findings.append(f"/{rel_dir / name}: test module")
    return findings


SKIPPED_SOURCE_DIRECTORIES = frozenset({".git", "node_modules"})


def content_findings(root: Path, scanner: Scanner, skip_dirs: frozenset[str] = frozenset()) -> tuple[list[str], int]:
    findings = []
    scanned = 0
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in skip_dirs]
        for name in filenames:
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            try:
                data = path.read_bytes()
            except OSError as error:
                findings.append(f"/{path.relative_to(root)}: unreadable ({error.strerror})")
                continue
            scanned += 1
            rules = set()
            for content in _contents(path, data):
                if scanner.has_leaked_host(content):
                    rules.add("leaked-hostname")
                rules.update(scanner.numeric_password_rules(content))
            for rule in sorted(rules):
                findings.append(f"/{path.relative_to(root)}: {rule}")
    return findings, scanned


def scrubbed_file_findings(root: Path, app_dir: str) -> list[str]:
    findings = []
    app = root / app_dir.lstrip("/")
    for rel, minimum in SCRUBBED_SHIPPED_FILES.items():
        path = app / rel
        if not path.is_file():
            findings.append(f"{app_dir}/{rel}: scrubbed file missing")
            continue
        count = path.read_bytes().count(FAKE_HOST)
        if count < minimum:
            findings.append(f"{app_dir}/{rel}: fake host appears {count} times, expected at least {minimum}")
    return findings


def scan(root: Path, app_dir: str, scanner: Scanner | None = None) -> tuple[list[str], int]:
    scanner = scanner or Scanner()
    findings = test_file_findings(root, app_dir)
    content, scanned = content_findings(root, scanner)
    findings += content
    findings += scrubbed_file_findings(root, app_dir)
    return findings, scanned


IMAGE_MANIFEST_TYPES = frozenset(
    {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }
)


def oci_digest(archive: str, platform: str | None = None) -> str:
    """The digest of the one image manifest in a single-platform OCI archive.

    The value is not trusted from index.json alone: the manifest blob it names
    is read back and re-hashed, and must be an image manifest (not an index)
    for the expected platform. Any doubt is an error, never an empty answer.
    """

    def member_bytes(tar: tarfile.TarFile, name: str) -> bytes:
        try:
            member = tar.extractfile(name)
        except KeyError:
            member = None
        if member is None:
            raise SystemExit(f"{archive}: no {name}")
        return member.read()

    with tarfile.open(archive) as tar:
        index = json.loads(member_bytes(tar, "index.json"))
        manifests = index.get("manifests") or []
        if len(manifests) != 1:
            raise SystemExit(f"{archive}: expected exactly one manifest, found {len(manifests)}")
        descriptor = manifests[0]
        digest = descriptor.get("digest", "")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise SystemExit(f"{archive}: malformed digest")
        if descriptor.get("mediaType") not in IMAGE_MANIFEST_TYPES:
            raise SystemExit(f"{archive}: the manifest is {descriptor.get('mediaType')!r}, not an image manifest")
        blob = member_bytes(tar, "blobs/sha256/" + digest.split(":", 1)[1])
    if "sha256:" + hashlib.sha256(blob).hexdigest() != digest:
        raise SystemExit(f"{archive}: manifest blob does not hash to {digest}")
    if descriptor.get("size") != len(blob):
        raise SystemExit(f"{archive}: manifest size does not match its descriptor")
    if platform is not None:
        found = descriptor.get("platform") or {}
        actual = f"{found.get('os')}/{found.get('architecture')}"
        if actual != platform:
            raise SystemExit(f"{archive}: manifest is for {actual}, expected {platform}")
    return digest


def self_test() -> int:
    fake_digest = frozenset({hashlib.sha256(FAKE_HOST).hexdigest()})
    failures = []

    def expect(label, condition):
        print(f"{'PASS' if condition else 'FAIL'} {label}")
        if not condition:
            failures.append(label)

    s = Scanner(fake_digest)
    expect("host in a URL", s.has_leaked_host(b'u = "https://provider.example.invalid/live/x/y.ts"'))
    expect("host bare, mixed case", s.has_leaked_host(b"renders ``Provider.Example.INVALID`` instead"))
    expect("host inside a longer name", s.has_leaked_host(b"cdn.provider.example.invalid.evil"))
    expect("other host not matched", not s.has_leaked_host(b"https://example.com/x provider.example"))
    expect("real digest does not match the fake host", not Scanner().has_leaked_host(FAKE_HOST))
    # Built at run time so this file never itself carries a password-shaped
    # literal, and the source-tree scan of the branch passes clean.
    sample = bytes(str(10**7 + 2345678), "ascii")
    expect("numeric password in an XC URL", Scanner.numeric_password_rules(b"http://h/live/u/" + sample + b"/1.ts") == ["xtream-url-password"])
    expect("numeric password in a query", Scanner.numeric_password_rules(b"get.php?username=u&password=" + sample + b"&type=m3u") == ["query-password"])
    expect("numeric password in JSON", Scanner.numeric_password_rules(b'{"password": "' + sample + b'"}') == ["json-password"])
    expect("fake password allowed", Scanner.numeric_password_rules(b"http://h/live/example-user/00000000/1.ts") == [])

    with tempfile.TemporaryDirectory(prefix="zz-throwaway-rebuild-selftest-") as tmp:
        root = Path(tmp)
        app = root / "app"
        (app / "routers").mkdir(parents=True)
        (app / "bandwidth_tracker.py").write_bytes(b"# " + FAKE_HOST + b"\n" * 1 + (b"# " + FAKE_HOST + b"\n") * 4)
        (app / "routers" / "stats.py").write_bytes(b"# " + FAKE_HOST + b"\n")
        (app / "test_dispatcharr_api.py").write_text("# operator script\n")
        findings, _ = scan(root, "/app", Scanner(frozenset({"0" * 64})))
        expect("clean tree passes", findings == [])

        (app / "tests").mkdir()
        (app / "tests" / "test_x.py").write_text("x = 1\n")
        (app / "routers" / "conftest.py").write_text("")
        findings, _ = scan(root, "/app", Scanner(frozenset({"0" * 64})))
        expect("tests directory found", any("/app/tests: test directory" == f for f in findings))
        expect("nested test module found", any(f.endswith("test_x.py: test module") for f in findings))
        expect("conftest found", any(f.endswith("conftest.py: conftest.py") for f in findings))

        import gzip

        (root / "usr").mkdir()
        (root / "usr" / "planted.gz").write_bytes(gzip.compress(b"see https://provider.example.invalid/live/u/" + sample + b"/1.ts"))
        findings, _ = scan(root, "/app", Scanner(fake_digest))
        expect("planted host found inside gzip", "/usr/planted.gz: leaked-hostname" in findings)
        expect("planted password found inside gzip", "/usr/planted.gz: xtream-url-password" in findings)

        (app / "routers" / "stats.py").write_text("# scrub reverted\n")
        findings, _ = scan(root, "/app", Scanner(frozenset({"0" * 64})))
        expect("reverted scrub found", any("routers/stats.py: fake host appears 0 times" in f for f in findings))

        # oci-digest: a well-formed archive, then the ways it must refuse.
        def archive(name, index, blobs):
            path = root / name
            with tarfile.open(path, "w") as tar:
                for member, data in [("index.json", json.dumps(index).encode())] + list(blobs.items()):
                    info = tarfile.TarInfo(member)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            return str(path)

        manifest = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
        hexdigest = hashlib.sha256(manifest).hexdigest()
        good = {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": "sha256:" + hexdigest,
            "size": len(manifest),
            "platform": {"os": "linux", "architecture": "amd64"},
        }

        def refuses(path, platform="linux/amd64"):
            try:
                oci_digest(path, platform)
            except SystemExit:
                return True
            return False

        ok = archive("ok.tar", {"manifests": [good]}, {f"blobs/sha256/{hexdigest}": manifest})
        expect("oci-digest reads a verified digest", oci_digest(ok, "linux/amd64") == "sha256:" + hexdigest)
        expect("oci-digest refuses the wrong platform", refuses(ok, "linux/arm64"))
        tampered = archive("tampered.tar", {"manifests": [good]}, {f"blobs/sha256/{hexdigest}": manifest.replace(b"2", b"3")})
        expect("oci-digest refuses a same-size blob that does not hash to its name", refuses(tampered))
        resized = archive("resized.tar", {"manifests": [dict(good, size=len(manifest) + 1)]}, {f"blobs/sha256/{hexdigest}": manifest})
        expect("oci-digest refuses a size that does not match", refuses(resized))
        expect("oci-digest refuses a missing blob", refuses(archive("noblob.tar", {"manifests": [good]}, {})))
        expect("oci-digest refuses two manifests", refuses(archive("two.tar", {"manifests": [good, good]}, {f"blobs/sha256/{hexdigest}": manifest})))
        expect("oci-digest refuses an empty digest", refuses(archive("empty.tar", {"manifests": [dict(good, digest="")]}, {})))
        expect("oci-digest refuses an index", refuses(archive("index.tar", {"manifests": [dict(good, mediaType="application/vnd.oci.image.index.v1+json")]}, {f"blobs/sha256/{hexdigest}": manifest})))

    print(f"self-test: {len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("oci-digest")
    p.add_argument("archive")
    p.add_argument("--platform", help="require the manifest to be for this os/architecture")
    p = sub.add_parser("scan")
    p.add_argument("rootfs")
    p.add_argument("--app-dir", default="/app")
    p = sub.add_parser("scan-tree")
    p.add_argument("root")
    sub.add_parser("self-test")
    args = parser.parse_args(argv)

    if args.command == "oci-digest":
        print(oci_digest(args.archive, args.platform))
        return 0
    if args.command == "self-test":
        return self_test()

    if args.command == "scan-tree":
        findings, scanned = content_findings(Path(args.root), Scanner(), SKIPPED_SOURCE_DIRECTORIES)
        for finding in findings:
            print(f"FINDING {finding}")
        print(f"scan-tree: {scanned} files scanned, {len(findings)} finding(s)")
        if scanned < 100:
            print("scan-tree: fewer than 100 files scanned; wrong root?", file=sys.stderr)
            return 2
        return 1 if findings else 0

    root = Path(args.rootfs)
    if not root.is_dir():
        print(f"rootfs {root} is not a directory", file=sys.stderr)
        return 2
    findings, scanned = scan(root, args.app_dir)
    for finding in findings:
        print(f"FINDING {finding}")
    print(f"scan: {scanned} files scanned, {len(findings)} finding(s)")
    if scanned < 1000:
        print("scan: fewer than 1000 files scanned; this is not a full image filesystem", file=sys.stderr)
        return 2
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
