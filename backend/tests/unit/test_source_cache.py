"""The CI source-input cache can only ever serve bytes the pinned manifests name.

Bead enhancedchannelmanager-bt3p3. Build AMD64 and Build ARM64 each fetched the
pinned pre-build inputs (resdet, the 77 musllinux wheels and the GNU source
closure) from upstream on every run. scripts/source_cache.py keeps a verified
copy between runs. These tests pin the guarantees that make that safe:

* the cache key is derived from the pinned identities, so a pin change misses;
* every entry is rehashed on every use, on the runner and again in the build;
* a poisoned entry is never used: the runner discards and refetches it, and
  the in-build consumers fail closed on it;
* a cache primed for different pins is refused inside the build, never used.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cache_module(monkeypatch):
    return _load("source_cache", monkeypatch)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Three tiny "upstream" artifacts, one per component, plus a repository-local
# GNU asset. Fetches are served from this table so no test touches a network.
UPSTREAM = {
    "native": b"resdet source archive",
    "wheel": b"sample wheel bytes",
    "gnu": b"gnu tarball bytes",
    "gnu-local": b"retained gnu notice",
}


@pytest.fixture
def fake_pins(cache_module, monkeypatch, tmp_path):
    """Replace the three manifest readers with a small, mutable pin set."""
    local = tmp_path / "repo-local-asset"
    local.write_bytes(UPSTREAM["gnu-local"])
    pins = {
        "native": [
            {
                "url": "https://codeload.github.com/0x09/resdet/tar.gz/x",
                "sha256": _digest(UPSTREAM["native"]),
            }
        ],
        "wheels": [
            {
                "filename": "sample-1.0-py3-none-any.whl",
                "sha256": _digest(UPSTREAM["wheel"]),
                "pypi_artifact": {"url": "https://files.pythonhosted.org/sample.whl"},
            }
        ],
        "gnu": [
            {
                "sha256": _digest(UPSTREAM["gnu"]),
                "size": len(UPSTREAM["gnu"]),
                "urls": ["https://ftp.gnu.org/gnu/sample.tar.xz"],
            },
            {
                "sha256": _digest(UPSTREAM["gnu-local"]),
                "size": len(UPSTREAM["gnu-local"]),
                "local": "repo-local-asset",
            },
        ],
    }
    monkeypatch.setattr(cache_module, "ROOT", tmp_path)
    monkeypatch.setattr(cache_module, "_native_inputs", lambda: pins["native"])
    monkeypatch.setattr(cache_module, "_wheel_rows", lambda arch: pins["wheels"])
    monkeypatch.setattr(cache_module, "_gnu_inputs", lambda: pins["gnu"])
    return pins


@pytest.fixture
def network(cache_module, monkeypatch):
    """Record every upstream fetch; serve the pinned bytes unless overridden."""
    calls = []
    served = {
        _digest(UPSTREAM["native"]): UPSTREAM["native"],
        _digest(UPSTREAM["wheel"]): UPSTREAM["wheel"],
        _digest(UPSTREAM["gnu"]): UPSTREAM["gnu"],
    }

    def fetch(component, item, target):
        calls.append((component, item["sha256"]))
        target.write_bytes(served[item["sha256"]])

    monkeypatch.setattr(cache_module, "_fetch_upstream", fetch)
    return calls


def _entries(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# ── Cache key ───────────────────────────────────────────────────────────────


def test_real_plan_covers_exactly_the_pinned_pre_build_inputs(cache_module):
    for arch in ("amd64", "arm64"):
        plan = cache_module.plan(arch)
        assert plan["arch"] == arch
        assert len(plan["native"]) == 1
        assert len(plan["wheels"]) == 77
        assert len(plan["gnu"]) == 21
    # The wheel selection differs per architecture, so the keys must too.
    assert cache_module.key("amd64") != cache_module.key("arm64")
    assert cache_module.key("amd64") == cache_module.key("amd64")
    assert cache_module.key("amd64").startswith("ecm-source-inputs-v1-amd64-")


def test_any_pin_change_changes_the_key(cache_module, fake_pins):
    before = cache_module.key("amd64")
    fake_pins["wheels"][0]["sha256"] = _digest(b"a different pinned wheel")
    assert cache_module.key("amd64") != before
    changed = cache_module.key("amd64")
    fake_pins["gnu"][0]["urls"] = ["https://mirrors.kernel.org/gnu/sample.tar.xz"]
    assert cache_module.key("amd64") != changed


# ── Runner-side priming ─────────────────────────────────────────────────────


def test_cold_prime_fetches_every_input_once_and_marks_the_plan(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    report = cache_module.prime("amd64", root)
    assert sorted(network) == sorted(
        [
            ("native", _digest(UPSTREAM["native"])),
            ("wheels", _digest(UPSTREAM["wheel"])),
            ("gnu", _digest(UPSTREAM["gnu"])),
        ]
    )
    assert report["fetched"] == 3 and report["reused"] == 0
    assert report["rejected"] == []
    entries = _entries(root)
    assert entries[f"native/{_digest(UPSTREAM['native'])}"] == UPSTREAM["native"]
    assert entries["wheels/sample-1.0-py3-none-any.whl"] == UPSTREAM["wheel"]
    assert entries[f"gnu/{_digest(UPSTREAM['gnu'])}"] == UPSTREAM["gnu"]
    # The repository-local GNU asset is copied, never fetched.
    assert entries[f"gnu/{_digest(UPSTREAM['gnu-local'])}"] == UPSTREAM["gnu-local"]
    assert json.loads(entries["source-cache.json"]) == {
        "key": cache_module.key("amd64"),
        "plan": cache_module.plan("amd64"),
    }


def test_valid_hit_is_used_without_any_upstream_fetch(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    network.clear()
    report = cache_module.prime("amd64", root)
    assert network == []
    assert report["fetched"] == 0 and report["reused"] == 4
    # And the build-side resolver hands each consumer its component directory.
    for component in ("native", "wheels", "gnu"):
        assert cache_module.resolve(root, component, "amd64") == root / component


def test_poisoned_entry_is_discarded_and_refetched_never_reused(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    wheel = root / "wheels/sample-1.0-py3-none-any.whl"
    wheel.write_bytes(b"attacker bytes")
    network.clear()
    report = cache_module.prime("amd64", root)
    assert network == [("wheels", _digest(UPSTREAM["wheel"]))]
    assert report["rejected"] == ["wheels/sample-1.0-py3-none-any.whl"]
    assert wheel.read_bytes() == UPSTREAM["wheel"]


def test_poisoned_entry_fails_closed_when_refetch_is_not_allowed(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    (root / "gnu" / _digest(UPSTREAM["gnu"])).write_bytes(b"attacker bytes")
    network.clear()
    with pytest.raises(cache_module.SourceCacheError, match="gnu/"):
        cache_module.prime("amd64", root, fetch=False)
    assert network == []
    # A failed prime leaves no plan marker, so the build cannot consume it.
    assert not (root / "source-cache.json").exists()


def test_upstream_bytes_that_miss_the_pin_fail_closed(
    cache_module, fake_pins, monkeypatch, tmp_path
):
    def wrong_bytes(component, item, target):
        target.write_bytes(b"not the pinned artifact")

    monkeypatch.setattr(cache_module, "_fetch_upstream", wrong_bytes)
    root = tmp_path / "cache"
    with pytest.raises(cache_module.SourceCacheError, match="identity"):
        cache_module.prime("amd64", root)
    assert not (root / "source-cache.json").exists()


def test_symlinked_entry_is_rejected_not_followed(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    outside = tmp_path / "outside.whl"
    outside.write_bytes(UPSTREAM["wheel"])
    wheel = root / "wheels/sample-1.0-py3-none-any.whl"
    wheel.unlink()
    wheel.symlink_to(outside)
    network.clear()
    report = cache_module.prime("amd64", root)
    assert report["rejected"] == ["wheels/sample-1.0-py3-none-any.whl"]
    assert not wheel.is_symlink() and wheel.read_bytes() == UPSTREAM["wheel"]
    assert outside.read_bytes() == UPSTREAM["wheel"]


def test_entries_outside_the_plan_are_pruned(cache_module, fake_pins, network, tmp_path):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    (root / "wheels/stale-0.9-py3-none-any.whl").write_bytes(b"old pin")
    (root / "stray").mkdir()
    (root / "stray/file").write_bytes(b"x")
    report = cache_module.prime("amd64", root)
    assert sorted(report["pruned"]) == ["stray", "wheels/stale-0.9-py3-none-any.whl"]
    assert not (root / "stray").exists()
    assert not (root / "wheels/stale-0.9-py3-none-any.whl").exists()


def test_manifest_change_misses_and_replaces_the_old_inputs(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    old_key = cache_module.key("amd64")
    new_wheel = b"new pinned wheel"
    fake_pins["wheels"][0] = {
        "filename": "sample-2.0-py3-none-any.whl",
        "sha256": _digest(new_wheel),
        "pypi_artifact": {"url": "https://files.pythonhosted.org/sample2.whl"},
    }
    assert cache_module.key("amd64") != old_key

    # Inside the build, a cache primed for the old pins is refused outright.
    with pytest.raises(cache_module.SourceCacheError, match="pinned manifests"):
        cache_module.resolve(root, "wheels", "amd64")

    def fetch(component, item, target):
        network.append((component, item["sha256"]))
        target.write_bytes(new_wheel)

    cache_module._fetch_upstream = fetch
    network.clear()
    report = cache_module.prime("amd64", root)
    assert network == [("wheels", _digest(new_wheel))]
    assert report["pruned"] == ["wheels/sample-1.0-py3-none-any.whl"]
    assert cache_module.resolve(root, "wheels", "amd64") == root / "wheels"


# ── Build-side resolution ───────────────────────────────────────────────────


def test_empty_build_context_means_fetch_as_before(cache_module, fake_pins, tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    assert cache_module.resolve(root, "gnu", "amd64") is None


def test_unmarked_nonempty_cache_fails_closed(cache_module, fake_pins, tmp_path):
    root = tmp_path / "cache"
    (root / "wheels").mkdir(parents=True)
    (root / "wheels/sample-1.0-py3-none-any.whl").write_bytes(UPSTREAM["wheel"])
    with pytest.raises(cache_module.SourceCacheError, match="plan marker"):
        cache_module.resolve(root, "wheels", "amd64")


def test_cache_primed_for_the_other_architecture_is_refused(
    cache_module, fake_pins, network, tmp_path
):
    root = tmp_path / "cache"
    cache_module.prime("arm64", root)
    with pytest.raises(cache_module.SourceCacheError, match="pinned manifests"):
        cache_module.resolve(root, "wheels", "amd64")


def test_unknown_component_is_refused(cache_module, fake_pins, network, tmp_path):
    root = tmp_path / "cache"
    cache_module.prime("amd64", root)
    with pytest.raises(cache_module.SourceCacheError, match="component"):
        cache_module.resolve(root, "../etc", "amd64")


# ── In-build consumers rehash and fail closed ───────────────────────────────


def test_wheel_consumer_rejects_bytes_poisoned_after_priming(monkeypatch, tmp_path):
    wheels = _load("prepare_musllinux_wheels", monkeypatch)
    cache = tmp_path / "wheels"
    cache.mkdir()
    (cache / "sample.whl").write_bytes(b"attacker bytes")
    monkeypatch.setattr(
        wheels, "urlopen", lambda *a, **k: pytest.fail("poisoned cache must not fetch")
    )
    with pytest.raises(wheels.AttributionError, match="cache identity"):
        wheels.acquire(
            {"filename": "sample.whl", "sha256": _digest(UPSTREAM["wheel"])},
            tmp_path / "out.whl",
            cache,
        )


def test_native_consumer_rejects_poisoned_and_missing_entries(monkeypatch, tmp_path):
    native = _load("prepare_alpine_native_cache", monkeypatch)
    item = {"url": "https://example.invalid/resdet", "sha256": _digest(UPSTREAM["native"])}
    monkeypatch.setattr(native, "inputs", lambda: [item])
    monkeypatch.setattr(
        sys.modules["build_native_runtime"],
        "urlopen",
        lambda *a, **k: pytest.fail("explicit cache must not fetch"),
    )
    cache = tmp_path / "native"
    cache.mkdir()
    with pytest.raises(native.BuildError, match="cached input"):
        native.prepare(tmp_path / "missing-out", cache)
    (cache / item["sha256"]).write_bytes(b"attacker bytes")
    with pytest.raises(native.BuildError, match="checksum mismatch"):
        native.prepare(tmp_path / "poisoned-out", cache)
    (cache / item["sha256"]).write_bytes(UPSTREAM["native"])
    native.prepare(tmp_path / "good-out", cache)
    assert (tmp_path / "good-out" / item["sha256"]).read_bytes() == UPSTREAM["native"]


def test_gnu_consumer_rejects_a_poisoned_complete_cache(monkeypatch, tmp_path):
    gnu = _load("prepare_musllinux_gnu_sources", monkeypatch)
    _, inputs = gnu.source_inputs()
    cache = tmp_path / "gnu"
    cache.mkdir()
    for row in inputs:
        (cache / row["sha256"]).write_bytes(b"attacker bytes")
    (cache / "input-plan.json").write_text(
        json.dumps(inputs, sort_keys=True, indent=2) + "\n"
    )
    monkeypatch.setattr(
        gnu, "fetch_input", lambda *a, **k: pytest.fail("explicit cache must not fetch")
    )
    with pytest.raises(gnu.AttributionError, match="identity mismatch"):
        gnu.prepare(tmp_path / "work", tmp_path / "sources", cache=cache)


@pytest.mark.parametrize(
    "script,component",
    [
        ("prepare_alpine_native_cache", "native"),
        ("prepare_musllinux_wheels", "wheels"),
        ("prepare_musllinux_gnu_sources", "gnu"),
    ],
)
def test_each_preparer_resolves_its_component_through_the_marker(
    monkeypatch, script, component
):
    """The Dockerfile passes the build-context root; the script must resolve it."""
    text = (ROOT / f"scripts/{script}.py").read_text()
    assert "--source-cache" in text
    assert f'resolve(args.source_cache, "{component}"' in text


def test_dockerfile_mounts_the_overridable_empty_source_cache_stage():
    text = (ROOT / "Dockerfile").read_text()
    # Default: an empty in-graph stage, so a plain checkout build still works
    # with no named context and simply fetches.
    assert "\nFROM scratch AS source-cache\n" in text
    mount = "--mount=type=bind,from=source-cache,target=/proof/source-cache"
    for script in (
        "prepare_alpine_native_cache.py",
        "prepare_musllinux_wheels.py",
        "prepare_musllinux_gnu_sources.py",
    ):
        line_start = text.index(script)
        run = text.rfind("RUN ", 0, line_start)
        assert mount in text[run:line_start], script
        tail = text[line_start : text.index("\n\n", line_start)]
        assert "--source-cache /proof/source-cache" in tail, script
    # Only these acquisition stages see the cache; compilation never does.
    assert text.count("from=source-cache") == 3
