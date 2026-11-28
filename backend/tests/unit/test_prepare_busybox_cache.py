"""BusyBox source acquisition: pinned primary route plus pinned mirror fallback.

Transport stubs only; no real network. Bead enhancedchannelmanager-yfkqr.
"""

import hashlib
import importlib.util
import io
import json
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

ROOT = Path(__file__).resolve().parents[3]
PRIMARY_URL = "https://busybox.net/downloads/busybox-1.37.0.tar.bz2"
MIRROR_URL = (
    "https://distfiles.alpinelinux.org/distfiles/v3.24/busybox-1.37.0.tar.bz2"
)
DATA = b"exact reviewed busybox bytes\n" * 64


@pytest.fixture
def preparer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "prepare_busybox_cache", ROOT / "scripts/prepare_busybox_cache.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Response(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _source(data=DATA):
    return {
        "filename": "busybox-1.37.0.tar.bz2",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "url": PRIMARY_URL,
    }


@pytest.fixture
def network(preparer, monkeypatch):
    """Replace only the transport under the real shared fetch/verify code."""
    calls, waits, routes = [], [], {}

    def open_url(url, *, timeout):
        calls.append(url)
        outcome = routes[url]
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome, url)

    fetch_globals = preparer.fetch_input.__globals__
    monkeypatch.setitem(fetch_globals, "urlopen", open_url)
    monkeypatch.setattr(fetch_globals["time"], "sleep", waits.append)
    monkeypatch.setattr(fetch_globals["random"], "uniform", lambda _low, _high: 0.0)
    return calls, waits, routes


def test_manifest_primary_stays_first_and_mirror_is_the_same_file(preparer):
    source = json.loads((ROOT / "docker/alpine-busybox/manifest.json").read_text())[
        "source"
    ]
    urls = preparer.routes(source)
    assert urls[0] == source["url"] == PRIMARY_URL
    assert urls[1:] == [MIRROR_URL]
    assert all(url.startswith("https://") for url in urls)


@pytest.mark.parametrize(
    ("failure", "primary_attempts"),
    [
        (URLError(OSError(110, "Connection timed out")), 3),
        (TimeoutError("timed out"), 3),
        (HTTPError(PRIMARY_URL, 404, "Not Found", {}, None), 1),
    ],
    ids=["url-timeout", "socket-timeout", "http-404"],
)
def test_failed_primary_falls_back_to_the_pinned_mirror(
    preparer, network, tmp_path, capsys, failure, primary_attempts
):
    calls, waits, routes = network
    routes.update({PRIMARY_URL: failure, MIRROR_URL: DATA})
    target = tmp_path / "input"
    used = preparer.fetch_pinned(_source(), target)
    assert used == MIRROR_URL
    assert target.read_bytes() == DATA
    assert calls == [PRIMARY_URL] * primary_attempts + [MIRROR_URL]
    assert waits == [1, 2][: primary_attempts - 1]
    assert f"fetched {_source()['sha256']} from {MIRROR_URL}" in capsys.readouterr().out


def test_working_primary_never_touches_the_mirror(preparer, network, tmp_path):
    calls, _waits, routes = network
    routes.update({PRIMARY_URL: DATA, MIRROR_URL: AssertionError("mirror used")})
    used = preparer.fetch_pinned(_source(), tmp_path / "input")
    assert used == PRIMARY_URL and calls == [PRIMARY_URL]


def test_mirror_wrong_bytes_after_primary_outage_is_fatal(
    preparer, network, tmp_path
):
    calls, _waits, routes = network
    routes.update(
        {
            PRIMARY_URL: URLError(OSError(110, "Connection timed out")),
            MIRROR_URL: DATA[:-1] + b"?",
        }
    )
    with pytest.raises(preparer.BuildError, match="^source/RPM checksum mismatch: "):
        preparer.fetch_pinned(_source(), tmp_path / "input")
    assert calls == [PRIMARY_URL] * 3 + [MIRROR_URL]


@pytest.mark.parametrize("defect", ["sha256", "size"])
def test_primary_identity_mismatch_is_fatal_and_never_falls_back(
    preparer, network, tmp_path, defect
):
    calls, _waits, routes = network
    wrong = bytes([DATA[0] ^ 1]) + DATA[1:] if defect == "sha256" else DATA + b"x"
    source = _source()
    if defect == "size":
        source["sha256"] = hashlib.sha256(wrong).hexdigest()
    routes.update({PRIMARY_URL: wrong, MIRROR_URL: DATA})
    with pytest.raises(preparer.BuildError, match="mismatch: "):
        preparer.fetch_pinned(source, tmp_path / "input")
    assert calls == [PRIMARY_URL]


def test_every_route_failing_reports_each_route(preparer, network, tmp_path):
    calls, _waits, routes = network
    routes.update(
        {
            PRIMARY_URL: URLError(OSError(110, "Connection timed out")),
            MIRROR_URL: HTTPError(MIRROR_URL, 404, "Not Found", {}, None),
        }
    )
    target = tmp_path / "input"
    with pytest.raises(preparer.BuildError) as failure:
        preparer.fetch_pinned(_source(), target)
    message = str(failure.value)
    assert message.startswith("fetch failed on all 2 pinned routes")
    assert PRIMARY_URL in message and MIRROR_URL in message
    assert not target.exists()


def test_prepare_fetches_through_the_routes_and_keeps_the_plan(
    preparer, monkeypatch, tmp_path
):
    recipe = {"source": _source()}
    monkeypatch.setattr(preparer, "load_manifest", lambda _path: recipe)
    seen = []
    monkeypatch.setattr(
        preparer, "fetch_pinned", lambda source, target: seen.append((source, target))
    )
    output = tmp_path / "cache"
    preparer.prepare(output)
    assert seen == [(recipe["source"], output / recipe["source"]["sha256"])]
    assert json.loads((output / "input-plan.json").read_text()) == recipe["source"]
