"""Source acquisition cannot replace exact signed subjects or bypass bad bytes."""

import hashlib
import importlib.util
import json
import re
from pathlib import Path
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def producer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "prepare_alpine_external_sources",
        ROOT / "scripts/prepare_alpine_external_sources.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def plan(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from alpine_source_inventory import source_plan

    fixtures = ROOT / "backend/tests/fixtures/alpine"
    return source_plan(
        {
            "installed_database": (
                fixtures / "source-inventory-installed.txt"
            ).read_text(),
            "packages": json.loads(
                (fixtures / "source-inventory-query.json").read_text()
            ),
        },
        "x86_64",
    )


def test_complete_selection_uses_recorded_actual_identity_fields(producer, plan):
    rows = [p["fields"] for p in plan["packages"] if p["name"] != ".python-rundeps"]
    selected = producer.select_packages(plan, {"main": rows})
    assert set(selected) == {"musl", "musl-utils", "skalibs-libs", "utmps-libs"}
    assert all(repo == "main" and row in rows for repo, row in selected.values())


@pytest.mark.parametrize(
    "change", ["missing", "duplicate-repository", "changed-checksum", "changed-origin"]
)
def test_selection_cannot_fetch_a_different_package_under_same_name(
    producer, plan, change
):
    rows = [
        dict(p["fields"]) for p in plan["packages"] if p["name"] != ".python-rundeps"
    ]
    indexes = {"main": rows}
    if change == "missing":
        rows.pop()
    elif change == "duplicate-repository":
        indexes["community"] = rows
    else:
        rows[0]["C" if change == "changed-checksum" else "o"] = "other"
    with pytest.raises(producer.InputError):
        producer.select_packages(plan, indexes)


def test_upstream_routes_table_is_kept_and_empty(producer):
    # enhancedchannelmanager-zazmk.9: the eight hand pins (dbus 1.16.6, krb5
    # 1.22.3 and 1.22.4, libffi 3.8.3, libopenmpt 0.8.10, libseccomp 2.6.2,
    # openssl 3.5.10, xz 5.8.5) were removed after each one was shown, on
    # 2026-12-17, to resolve through the recipe fallback to the identical URL
    # and sha512, with a real download matching both. The table and the
    # pinned route stay, for a future source the recipe reader refuses; the
    # route itself is covered by the monkeypatched tests below.
    assert isinstance(producer.UPSTREAM_ROUTES, dict)
    assert producer.UPSTREAM_ROUTES == {}


def test_pinned_route_is_not_taken_for_a_different_recipe_digest(
    producer, tmp_path, monkeypatch
):
    # A pin is bound to the recipe's sha512sums row: a 404 for the same file
    # name under any other recorded digest never contacts the pinned URL.
    pinned = "https://official.example/source.tar.gz"
    monkeypatch.setattr(
        producer,
        "UPSTREAM_ROUTES",
        {("component", "source.tar.gz"): {"sha512": "a" * 128, "url": pinned}},
    )
    calls = []

    def download(url, path, **_options):
        calls.append(url)
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError):
        producer.fetch_source(
            "component", "source.tar.gz", "b" * 128, tmp_path / "source"
        )
    assert pinned not in calls
    assert calls == [
        producer.DISTFILES + "source.tar.gz",
        producer.EDGE_DISTFILES + "source.tar.gz",
    ]


def test_no_pinned_route_duplicates_the_edge_distfiles_fallback(producer):
    # enhancedchannelmanager-rxnn5: the apk-tools 3.0.12 and sqlite 3.54.1
    # pins pointed at distfiles/edge/<same filename> with the APKBUILD
    # digest, which is exactly what the general fallback fetches and checks.
    # Pins are now only for upstream-project hosts.
    assert not [
        key
        for key, route in producer.UPSTREAM_ROUTES.items()
        if route["url"].startswith("https://distfiles.alpinelinux.org/")
    ]
    assert ("apk-tools", "apk-tools-v3.0.12.tar.gz") not in producer.UPSTREAM_ROUTES
    assert ("sqlite", "sqlite-autoconf-3540100.tar.gz") not in producer.UPSTREAM_ROUTES
    assert ("sqlite", "sqlite-src-3540100.zip") not in producer.UPSTREAM_ROUTES


def test_wrong_source_bytes_never_try_an_alternate_url(producer, tmp_path, monkeypatch):
    calls = []

    def download(url, path, **_options):
        calls.append(url)
        path.write_bytes(b"wrong source bytes")
        return {
            "url": url,
            "status": 200,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "size": path.stat().st_size,
        }

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError, match="SHA512"):
        producer.fetch_source(
            "component", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert len(calls) == 1


def test_fetch_failure_names_the_source_and_url_in_the_build_log(
    producer, tmp_path, monkeypatch
):
    # The build log shows only the traceback, so the message itself must say
    # which source broke (0190/0191 logged only "HTTP Error 404"), and every
    # URL tried with its status.
    def download(url, path, **_options):
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "unknown", "source-1.0.tar.gz", "a" * 128, tmp_path / "source"
        )
    message = str(failure.value)
    assert message.startswith("edge-fallback source retrieval failed")
    assert "origin unknown" in message and "source source-1.0.tar.gz" in message
    assert producer.DISTFILES + "source-1.0.tar.gz (status 404)" in message
    assert producer.EDGE_DISTFILES + "source-1.0.tar.gz (status 404)" in message


# enhancedchannelmanager-zazmk.9: a distfiles mirror that is down is treated
# like one that lacks the file. A 404, any 5xx, or a connection/timeout error
# (the transient transport errors of build_native_runtime, after
# download_url's bounded retries) moves to the next route. Every other 4xx
# (401, 403, 410, 418, 429) and every non-transient transport error (a TLS
# certificate failure, a refused redirect) stays fatal with no alternate.
# Integrity is unchanged: every route's bytes must match the recipe sha512.
UNEXPECTED_4XX = [401, 403, 410, 418, 429]
MIRROR_DOWN_5XX = [500, 501, 502, 503, 504, 505]


def _transport_errors():
    import socket
    from urllib.error import URLError

    return {
        "no-route": URLError(OSError(113, "No route to host")),
        "refused": URLError(ConnectionRefusedError(111, "Connection refused")),
        "reset": ConnectionResetError(104, "Connection reset by peer"),
        "timeout": URLError(TimeoutError("timed out")),
        "dns-again": URLError(socket.gaierror(socket.EAI_AGAIN, "Temporary failure")),
    }


def _failing(calls, failures, data=None):
    """download_url stand-in: per-URL exception, else serve ``data``."""

    def download(url, path, **options):
        calls.append(url)
        if url in failures:
            raise failures[url]
        path.write_bytes(data)
        return {"url": url, "status": 200, "sha256": "", "size": len(data)}

    return download


@pytest.mark.parametrize("status", UNEXPECTED_4XX)
def test_unexpected_primary_4xx_has_no_fallback(producer, tmp_path, monkeypatch, status):
    calls = []

    def download(url, path, **_options):
        calls.append(url)
        raise HTTPError(url, status, "recorded failure", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(
        producer.SourceFetchError, match="no alternate route on HTTP status"
    ) as failure:
        producer.fetch_source(
            "unknown", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert calls == [producer.DISTFILES + "source.tar.gz"]
    assert f"(status {status})" in str(failure.value)


@pytest.mark.parametrize("status", MIRROR_DOWN_5XX)
def test_primary_5xx_falls_through_to_edge_distfiles(
    producer, tmp_path, monkeypatch, status
):
    data = b"edge distfiles bytes"
    primary = producer.DISTFILES + "source.tar.gz"
    edge = producer.EDGE_DISTFILES + "source.tar.gz"
    calls = []
    monkeypatch.setattr(producer, "download_url", _serving(calls, {primary: status, edge: data}))
    result = producer.fetch_source(
        "component", "source.tar.gz", hashlib.sha512(data).hexdigest(), tmp_path / "s"
    )
    assert calls == [primary, edge]
    assert result["route"] == "edge-fallback"
    assert result["attempts"][0]["status"] == status


@pytest.mark.parametrize("kind", ["no-route", "refused", "reset", "timeout", "dns-again"])
def test_primary_connection_error_falls_through_to_edge_distfiles(
    producer, tmp_path, monkeypatch, kind
):
    data = b"edge distfiles bytes"
    primary = producer.DISTFILES + "source.tar.gz"
    edge = producer.EDGE_DISTFILES + "source.tar.gz"
    calls = []
    monkeypatch.setattr(
        producer,
        "download_url",
        _failing(calls, {primary: _transport_errors()[kind]}, data),
    )
    result = producer.fetch_source(
        "component", "source.tar.gz", hashlib.sha512(data).hexdigest(), tmp_path / "s"
    )
    assert calls == [primary, edge]
    assert result["route"] == "edge-fallback"
    assert result["attempts"][0]["route"] == "primary"
    assert result["attempts"][0]["status"] is None and result["attempts"][0]["error"]


def test_non_transient_transport_failure_has_no_fallback(producer, tmp_path, monkeypatch):
    import ssl
    from urllib.error import URLError

    for error in [
        URLError(ssl.SSLCertVerificationError(1, "certificate verify failed")),
        URLError("refused non-HTTPS redirect to http://mirror.example/x"),
    ]:
        calls = []
        monkeypatch.setattr(
            producer,
            "download_url",
            _failing(calls, {producer.DISTFILES + "source.tar.gz": error}),
        )
        with pytest.raises(producer.SourceFetchError, match="no alternate on transport"):
            producer.fetch_source(
                "unknown", "source.tar.gz", "a" * 128, tmp_path / "source"
            )
        assert calls == [producer.DISTFILES + "source.tar.gz"]


def _serving(calls, responses, options_seen=None):
    """download_url stand-in: per-URL HTTP status or the bytes to serve."""
    options_seen = [] if options_seen is None else options_seen

    def download(url, path, **options):
        calls.append(url)
        options_seen.append((url, options))
        response = responses[url]
        if isinstance(response, int):
            raise HTTPError(url, response, "recorded", {}, None)
        path.write_bytes(response)
        return {
            "url": url,
            "status": 200,
            "sha256": hashlib.sha256(response).hexdigest(),
            "size": len(response),
        }

    return download


def test_primary_404_takes_same_filename_from_edge_distfiles_when_sha512_matches(
    producer, tmp_path, monkeypatch
):
    # enhancedchannelmanager-rxnn5: Alpine updates a v3.24 package before its
    # tarball reaches distfiles/v3.24. Edge distfiles carries the same file.
    data = b"edge distfiles copy of the exact APKBUILD source"
    expected = hashlib.sha512(data).hexdigest()
    name = "libopenmpt-0.8.10+release.autotools.tar.gz"
    primary = producer.DISTFILES + "libopenmpt-0.8.10%2Brelease.autotools.tar.gz"
    edge = producer.EDGE_DISTFILES + "libopenmpt-0.8.10%2Brelease.autotools.tar.gz"
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls = []
    monkeypatch.setattr(
        producer, "download_url", _serving(calls, {primary: 404, edge: data})
    )
    result = producer.fetch_source("libopenmpt", name, expected, tmp_path / "s")
    assert calls == [primary, edge]
    assert result["route"] == "edge-fallback" and result["sha512"] == expected
    assert [(a["url"], a["route"]) for a in result["attempts"]] == [
        (primary, "primary"),
        (edge, "edge-fallback"),
    ]
    assert result["attempts"][0]["status"] == 404
    assert (tmp_path / "s").read_bytes() == data


def test_primary_success_records_the_primary_route(producer, tmp_path, monkeypatch):
    data = b"v3.24 distfiles bytes"
    primary = producer.DISTFILES + "source.tar.gz"
    calls = []
    monkeypatch.setattr(producer, "download_url", _serving(calls, {primary: data}))
    result = producer.fetch_source(
        "component", "source.tar.gz", hashlib.sha512(data).hexdigest(), tmp_path / "s"
    )
    assert calls == [primary]
    assert result["route"] == "primary"
    assert [a["route"] for a in result["attempts"]] == ["primary"]


def test_edge_fallback_sha512_mismatch_is_a_hard_failure_naming_both_urls(
    producer, tmp_path, monkeypatch
):
    primary = producer.DISTFILES + "source-2.0.tar.gz"
    edge = producer.EDGE_DISTFILES + "source-2.0.tar.gz"
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls = []
    monkeypatch.setattr(
        producer,
        "download_url",
        _serving(calls, {primary: 404, edge: b"re-rolled or tampered bytes"}),
    )
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "component", "source-2.0.tar.gz", "c" * 128, tmp_path / "source"
        )
    message = str(failure.value)
    assert "edge-fallback" in message and "SHA512 mismatch" in message
    assert "origin component" in message and "source source-2.0.tar.gz" in message
    assert primary + " (status 404)" in message and edge + " (status 200)" in message
    assert calls == [primary, edge]
    assert [a["route"] for a in failure.value.attempts] == ["primary", "edge-fallback"]


def test_matching_pinned_route_is_preferred_over_edge_distfiles(
    producer, tmp_path, monkeypatch
):
    data = b"upstream release bytes"
    expected = hashlib.sha512(data).hexdigest()
    primary = producer.DISTFILES + "source.tar.gz"
    pinned = "https://official.example/source.tar.gz"
    monkeypatch.setattr(
        producer,
        "UPSTREAM_ROUTES",
        {("component", "source.tar.gz"): {"sha512": expected, "url": pinned}},
    )
    calls = []
    monkeypatch.setattr(
        producer, "download_url", _serving(calls, {primary: 404, pinned: data})
    )
    result = producer.fetch_source(
        "component", "source.tar.gz", expected, tmp_path / "s"
    )
    assert calls == [primary, pinned]
    assert result["route"] == "pinned"
    assert [a["route"] for a in result["attempts"]] == ["primary", "pinned"]


def test_failed_pinned_route_does_not_then_try_edge_distfiles(
    producer, tmp_path, monkeypatch
):
    # A matching pin is the one authorized alternate for that source; its
    # failure is reported, not papered over with a second alternate.
    primary = producer.DISTFILES + "source.tar.gz"
    pinned = "https://official.example/source.tar.gz"
    monkeypatch.setattr(
        producer,
        "UPSTREAM_ROUTES",
        {("component", "source.tar.gz"): {"sha512": "a" * 128, "url": pinned}},
    )
    calls = []
    monkeypatch.setattr(
        producer, "download_url", _serving(calls, {primary: 404, pinned: 404})
    )
    with pytest.raises(producer.SourceFetchError, match="pinned source retrieval failed"):
        producer.fetch_source(
            "component", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert calls == [primary, pinned]


def test_only_recorded404_can_select_an_exact_checksum_bound_upstream_route(
    producer, tmp_path, monkeypatch
):
    data = b"original source fixture"
    expected = hashlib.sha512(data).hexdigest()
    calls = []
    monkeypatch.setattr(
        producer,
        "UPSTREAM_ROUTES",
        {
            ("component", "source.tar.gz"): {
                "sha512": expected,
                "url": "https://official.example/source.tar.gz",
            }
        },
    )

    def download(url, path, **_options):
        calls.append(url)
        if len(calls) == 1:
            raise HTTPError(url, 404, "Not Found", {}, None)
        path.write_bytes(data)
        return {
            "url": url,
            "status": 200,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }

    monkeypatch.setattr(producer, "download_url", download)
    result = producer.fetch_source(
        "component", "source.tar.gz", expected, tmp_path / "source"
    )
    assert len(calls) == 2 and calls[-1] == "https://official.example/source.tar.gz"
    assert result["attempts"][0]["status"] == 404 and result["sha512"] == expected


@pytest.mark.parametrize("status", [401, 403])
def test_even_an_authorized_upstream_route_cannot_hide_authentication_failure(
    producer, tmp_path, monkeypatch, status
):
    calls = []
    monkeypatch.setattr(
        producer,
        "UPSTREAM_ROUTES",
        {
            ("component", "source.tar.gz"): {
                "sha512": "a" * 128,
                "url": "https://official.example/source.tar.gz",
            }
        },
    )

    def download(url, path, **_options):
        calls.append(url)
        raise HTTPError(url, status, "denied", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError):
        producer.fetch_source(
            "component", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert len(calls) == 1


class _Source:
    status = 200
    headers = {"Content-Type": "application/gzip"}

    def __init__(self, url, chunks):
        self.url = url
        self.chunks = list(chunks)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=-1):
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk


def test_download_retries_transport_failure_from_an_empty_file_and_records_it(
    producer, tmp_path, monkeypatch
):
    # enhancedchannelmanager-3t6n3: retries are transport-only and are recorded
    # in the receipt, so they are never silent.
    from urllib.error import URLError

    data = b"exact source archive bytes"
    url = "https://distfiles.alpinelinux.org/distfiles/v3.24/source.tar.gz"
    path = tmp_path / "source.tar.gz"
    calls, waits = [], []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise URLError(OSError(113, "No route to host"))
        if len(calls) == 2:
            return _Source(url, [b"partial-", ConnectionResetError("reset")])
        return _Source(url, [data])

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", waits.append)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    record = producer.download_url(url, path)
    assert calls == [url] * 3 and waits == [1, 2]
    assert path.read_bytes() == data
    assert record["size"] == len(data)
    assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert [r["attempt"] for r in record["transport_retries"]] == [1, 2]
    assert "No route to host" in record["transport_retries"][0]["error"]


def _three_failures(kind, url):
    from urllib.error import HTTPError

    if kind == "reset":
        return [ConnectionResetError(f"reset {n}") for n in range(1, 4)]
    return [HTTPError(url, 503, f"unavailable {n}", {}, None) for n in range(1, 4)]


def _source_failures(kind, url, count):
    if kind == "reset":
        return [ConnectionResetError(f"reset {n}") for n in range(1, count + 1)]
    return [HTTPError(url, 503, f"unavailable {n}", {}, None) for n in range(1, count + 1)]


@pytest.mark.parametrize("kind", ["reset", "http-503"])
def test_exhausted_retries_are_all_recorded_on_the_final_failure(
    producer, tmp_path, monkeypatch, kind
):
    # Review of 2297b8bf: retry history used to reach only a successful
    # receipt, so an exhausted run looked like one failed attempt. Since
    # zazmk.9 an exhausted primary falls through to edge, which answers 403
    # here so the run still ends in a failure carrying both attempts.
    primary = producer.DISTFILES + "source.tar.gz"
    edge = producer.EDGE_DISTFILES + "source.tar.gz"
    # ljqo4: a source route now gets SOURCE_FETCH_ATTEMPTS, not the shared 3.
    attempts = producer.SOURCE_FETCH_ATTEMPTS
    errors = _source_failures(kind, primary, attempts)
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        if request.full_url == edge:
            raise HTTPError(edge, 403, "Forbidden", {}, None)
        raise errors[len(calls) - 1]

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "component", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert calls == [primary] * attempts + [edge]
    entry, edge_entry = failure.value.attempts
    assert edge_entry["status"] == 403 and edge_entry["transport_retries"] == []
    assert entry["url"] == primary
    assert [r["attempt"] for r in entry["transport_retries"]] == list(
        range(1, attempts)
    )
    recorded = [r["error"] for r in entry["transport_retries"]] + [entry["error"]]
    assert recorded == [str(error) for error in errors]


def test_exhausted_download_carries_its_retry_history_on_the_exception(
    producer, tmp_path, monkeypatch
):
    # APKINDEX/APK downloads call download_url directly, not via fetch_source.
    url = "https://dl-cdn.alpinelinux.org/alpine/v3.24/main/x86_64/APKINDEX.tar.gz"
    errors = _three_failures("reset", url)
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        raise errors[len(calls) - 1]

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(ConnectionResetError) as failure:
        producer.download_url(url, tmp_path / "APKINDEX.tar.gz")
    assert failure.value is errors[2] and len(calls) == 3
    assert failure.value.transport_retries == [
        {"attempt": 1, "error": "reset 1"},
        {"attempt": 2, "error": "reset 2"},
    ]


def test_download_without_transport_failure_records_no_retries(
    producer, tmp_path, monkeypatch
):
    url = "https://distfiles.alpinelinux.org/distfiles/v3.24/source.tar.gz"
    monkeypatch.setattr(
        producer, "urlopen", lambda request, **_k: _Source(url, [b"bytes"])
    )
    monkeypatch.setattr("time.sleep", lambda *_a: pytest.fail("success retried"))
    record = producer.download_url(url, tmp_path / "source.tar.gz")
    assert record["transport_retries"] == []


def test_truncated_source_failing_sha512_is_not_retried_or_rerouted(
    producer, tmp_path, monkeypatch
):
    data = b"exact source archive bytes"
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        return _Source(request.full_url, [data[:-5]])

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr(
        "time.sleep", lambda *_a: pytest.fail("SHA512 mismatch was retried")
    )
    with pytest.raises(producer.SourceFetchError, match="SHA512"):
        producer.fetch_source(
            "component",
            "source.tar.gz",
            hashlib.sha512(data).hexdigest(),
            tmp_path / "source",
        )
    assert len(calls) == 1


def test_download_http_404_is_not_retried(producer, tmp_path, monkeypatch):
    from urllib.error import HTTPError

    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda *_a: pytest.fail("404 retried"))
    with pytest.raises(HTTPError):
        producer.download_url("https://official.example/s.tar.gz", tmp_path / "s")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "which", ["output-exists", "work-exists", "overlap", "receipt-inside"]
)
def test_acquisition_never_overwrites_or_mixes_input_and_evidence_paths(
    producer, tmp_path, which
):
    out = tmp_path / "out"
    work = tmp_path / "work"
    receipt = tmp_path / "receipt.json"
    if which == "output-exists":
        out.mkdir()
    elif which == "work-exists":
        work.mkdir()
    elif which == "overlap":
        work = out / "work"
    else:
        receipt = out / "receipt.json"
    with pytest.raises(producer.InputError):
        producer.validate_destinations(out, work, receipt)


# enhancedchannelmanager-zazmk.8: verified upstream fallback. When distfiles
# v3.24 and edge both answer 404 and no checksum-matching pin exists, the
# source is fetched from the URL the signed recipe's own source= names, and
# accepted only if its SHA512 matches that recipe's sha512sums row. The
# APKBUILD fixtures are recorded verbatim from aports 3.24-stable at
# e8fbe7cf23fb8c0d5d6dd2253ae13a659464fbc9 (2026-12-15).
APKBUILDS = ROOT / "backend/tests/fixtures/alpine"
KRB5_URL = "https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.4.tar.gz"


def _apkbuild(name):
    return (APKBUILDS / (name + "-APKBUILD")).read_text()


def _recipe(source, *, prelude="", pkgver="2.0"):
    return (
        "pkgname=component\n"
        f"pkgver={pkgver}\npkgrel=0\n{prelude}"
        f'source="{source}"\n'
        'sha512sums="\n' + "a" * 128 + "  source-2.0.tar.gz\n\"\n"
    )


def test_recipe_url_expands_the_real_krb5_case_selected_major_minor(producer):
    # krb5 assigns _maj_min twice: $pkgver, then ${pkgver%.*} inside a case
    # arm. Reading only the first assignment would build .../1.22.4/...
    url = producer.recipe_source_url(
        _apkbuild("krb5-1.22.4-r0"),
        "krb5-1.22.4.tar.gz",
        origin="krb5",
        version="1.22.4-r0",
    )
    assert url == KRB5_URL


def test_recipe_url_expands_the_real_libffi_release_url(producer):
    url = producer.recipe_source_url(
        _apkbuild("libffi-3.8.3-r0"),
        "libffi-3.8.3.tar.gz",
        origin="libffi",
        version="3.8.3-r0",
    )
    assert url == (
        "https://github.com/libffi/libffi/releases/download/v3.8.3/libffi-3.8.3.tar.gz"
    )


def test_recipe_url_refuses_the_real_sqlite_conditional_assignments(producer):
    # sqlite builds _ver through `[ $_b -lt 10 ] && _b=0$_b`: a conditional
    # this reader does not evaluate, so it refuses rather than guess.
    with pytest.raises(producer.RecipeSourceRefused, match="_b"):
        producer.recipe_source_url(
            _apkbuild("sqlite-3.54.1-r0"),
            "sqlite-autoconf-3540100.tar.gz",
            origin="sqlite",
            version="3.54.1-r0",
        )


@pytest.mark.parametrize(
    ("prelude", "source", "url"),
    [
        ("", "https://h.example/d/source-$pkgver.tar.gz", "https://h.example/d/source-2.0.tar.gz"),
        ("", "https://h.example/${pkgname}/source-${pkgver}.tar.gz", "https://h.example/component/source-2.0.tar.gz"),
        ("_v=${pkgver%.*}\n", "https://h.example/$_v/source-$pkgver.tar.gz", "https://h.example/2/source-2.0.tar.gz"),
        ("_v=${pkgver//./_}\n", "source-2.0.tar.gz::https://h.example/v$_v.tgz", "https://h.example/v2_0.tgz"),
        ("_v=${pkgver:0:1}\n", "https://h.example/$_v/source-$pkgver.tar.gz", "https://h.example/2/source-2.0.tar.gz"),
        ("_a=${pkgver%%.*}\n_b=${pkgver#\"$_a\".}\n", "https://h.example/$_a/$_b/source-2.0.tar.gz", "https://h.example/2/0/source-2.0.tar.gz"),
        ("", "local.patch\n\thttps://h.example/source-$pkgver.tar.gz\n\t$pkgname.initd", "https://h.example/source-2.0.tar.gz"),
    ],
)
def test_recipe_url_expands_supported_parameter_forms(producer, prelude, source, url):
    recipe = _recipe(source, prelude=prelude)
    assert (
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )
        == url
    )


@pytest.mark.parametrize(
    ("prelude", "source", "reason"),
    [
        ("", "http://h.example/source-2.0.tar.gz", "https"),
        ("", "ftp://h.example/source-2.0.tar.gz", "https"),
        ("", "file:///srv/source-2.0.tar.gz", "https"),
        ("", "source-2.0.tar.gz", "plain URL"),
        ("", "source-2.0.tar.gz::/srv/source-2.0.tar.gz", "plain URL"),
        ("", "https://user:pw@h.example/source-2.0.tar.gz", "credentials"),
        ("", "https://h.example:8443/source-2.0.tar.gz", "port"),
        ("", "https://h.example/$(id)/source-2.0.tar.gz", "command"),
        ("", "https://h.example/`id`/source-2.0.tar.gz", "command"),
        ("", "https://h.example/$_unset/source-2.0.tar.gz", "_unset"),
        ("", "https://h.example/$CARCH/source-2.0.tar.gz", "CARCH"),
        ("", "https://h.example/${pkgver:-1}/source-2.0.tar.gz", "unsupported"),
        ("[ -n x ] && _d=1\n_d=2\n", "https://h.example/$_d/source-2.0.tar.gz", "_d"),
        ("eval \"_e=1\"\n", "https://h.example/source-2.0.tar.gz", "eval"),
        ("", "https://h.example/other-2.0.tar.gz", "no source= entry"),
    ],
)
def test_recipe_url_refuses_what_it_cannot_resolve_safely(producer, prelude, source, reason):
    recipe = _recipe(source, prelude=prelude)
    with pytest.raises(producer.RecipeSourceRefused, match=reason):
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )


def test_recipe_url_refuses_a_recipe_whose_pkgver_is_not_the_signed_version(producer):
    # pkgver is the root of every expansion; it must be the signed-index
    # package version, not whatever the text says.
    with pytest.raises(producer.RecipeSourceRefused, match="pkgver"):
        producer.recipe_source_url(
            _recipe("https://h.example/source-$pkgver.tar.gz"),
            "source-2.0.tar.gz",
            origin="component",
            version="2.1-r0",
        )


def test_recipe_url_refuses_a_second_source_assignment(producer):
    recipe = _recipe("https://h.example/source-2.0.tar.gz") + (
        'case "$CARCH" in x86_64) source="$source extra.patch" ;; esac\n'
    )
    with pytest.raises(producer.RecipeSourceRefused, match="source="):
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )


def _krb5_fetch(producer, monkeypatch, responses, *, routes=None):
    name = "krb5-1.22.4.tar.gz"
    primary = producer.DISTFILES + name
    edge = producer.EDGE_DISTFILES + name
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", routes or {})
    calls = []
    monkeypatch.setattr(
        producer,
        "download_url",
        _serving(calls, {primary: 404, edge: 404, **responses}),
    )
    return name, primary, edge, calls


def test_upstream_fallback_is_taken_after_both_distfiles_404_and_hash_verified(
    producer, tmp_path, monkeypatch
):
    data = b"MIT krb5 1.22.4 release tarball"
    expected = hashlib.sha512(data).hexdigest()
    name, primary, edge, calls = _krb5_fetch(producer, monkeypatch, {KRB5_URL: data})
    result = producer.fetch_source(
        "krb5",
        name,
        expected,
        tmp_path / "s",
        recipe=_apkbuild("krb5-1.22.4-r0"),
        version="1.22.4-r0",
    )
    assert calls == [primary, edge, KRB5_URL]
    # This dict is what prepare() appends to the receipt's "acquisition".
    assert result["route"] == "upstream-fallback" and result["sha512"] == expected
    assert [(a["url"], a["route"]) for a in result["attempts"]] == [
        (primary, "primary"),
        (edge, "edge-fallback"),
        (KRB5_URL, "upstream-fallback"),
    ]
    assert (tmp_path / "s").read_bytes() == data


def test_upstream_fallback_hash_mismatch_fails_naming_every_url_tried(
    producer, tmp_path, monkeypatch
):
    name, primary, edge, calls = _krb5_fetch(
        producer, monkeypatch, {KRB5_URL: b"re-rolled upstream tarball"}
    )
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "krb5",
            name,
            "9" * 128,
            tmp_path / "s",
            recipe=_apkbuild("krb5-1.22.4-r0"),
            version="1.22.4-r0",
        )
    message = str(failure.value)
    assert "upstream-fallback" in message and "SHA512 mismatch" in message
    assert primary + " (status 404)" in message
    assert edge + " (status 404)" in message
    assert KRB5_URL + " (status 200)" in message
    assert calls == [primary, edge, KRB5_URL]  # wrong bytes are never retried
    assert [a["route"] for a in failure.value.attempts] == [
        "primary",
        "edge-fallback",
        "upstream-fallback",
    ]


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://web.mit.edu/source-2.0.tar.gz", "https"),
        ("file:///srv/source-2.0.tar.gz", "https"),
        ("https://user@evil.example/source-2.0.tar.gz", "credentials"),
    ],
)
def test_upstream_fallback_refused_for_disallowed_scheme_or_host(
    producer, tmp_path, monkeypatch, url, reason
):
    name = "source-2.0.tar.gz"
    primary = producer.DISTFILES + name
    edge = producer.EDGE_DISTFILES + name
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls = []
    monkeypatch.setattr(
        producer, "download_url", _serving(calls, {primary: 404, edge: 404})
    )
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "component",
            name,
            "a" * 128,
            tmp_path / "s",
            recipe=_recipe(url),
            version="2.0-r0",
        )
    message = str(failure.value)
    assert "upstream-fallback refused" in message and reason in message
    assert primary + " (status 404)" in message and edge + " (status 404)" in message
    assert calls == [primary, edge]  # the refused URL is never requested


def test_pin_still_wins_over_the_upstream_fallback(producer, tmp_path, monkeypatch):
    data = b"pinned krb5 bytes"
    expected = hashlib.sha512(data).hexdigest()
    pinned = "https://pinned.example/krb5-1.22.4.tar.gz"
    name, primary, edge, calls = _krb5_fetch(
        producer,
        monkeypatch,
        {pinned: data, KRB5_URL: data},
        routes={("krb5", "krb5-1.22.4.tar.gz"): {"sha512": expected, "url": pinned}},
    )
    result = producer.fetch_source(
        "krb5",
        name,
        expected,
        tmp_path / "s",
        recipe=_apkbuild("krb5-1.22.4-r0"),
        version="1.22.4-r0",
    )
    assert calls == [primary, pinned]
    assert result["route"] == "pinned"


@pytest.mark.parametrize("status", UNEXPECTED_4XX)
def test_unexpected_edge_4xx_does_not_reach_the_upstream_fallback(
    producer, tmp_path, monkeypatch, status
):
    name, primary, edge, calls = _krb5_fetch(producer, monkeypatch, {KRB5_URL: b"x"})
    monkeypatch.setattr(
        producer,
        "download_url",
        _serving(calls, {primary: 404, edge: status, KRB5_URL: b"x"}),
    )
    with pytest.raises(
        producer.SourceFetchError, match="edge-fallback source retrieval failed"
    ) as failure:
        producer.fetch_source(
            "krb5",
            name,
            "a" * 128,
            tmp_path / "s",
            recipe=_apkbuild("krb5-1.22.4-r0"),
            version="1.22.4-r0",
        )
    assert calls == [primary, edge]
    assert f"no alternate route on HTTP status {status}" in str(failure.value)


def _edge_down_reaches_upstream(producer, tmp_path, monkeypatch, primary_failure, edge_failure):
    data = b"MIT krb5 1.22.4 release tarball"
    name = "krb5-1.22.4.tar.gz"
    primary = producer.DISTFILES + name
    edge = producer.EDGE_DISTFILES + name
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls = []
    monkeypatch.setattr(
        producer,
        "download_url",
        _failing(calls, {primary: primary_failure, edge: edge_failure}, data),
    )
    result = producer.fetch_source(
        "krb5",
        name,
        hashlib.sha512(data).hexdigest(),
        tmp_path / "s",
        recipe=_apkbuild("krb5-1.22.4-r0"),
        version="1.22.4-r0",
    )
    assert calls == [primary, edge, KRB5_URL]
    assert result["route"] == "upstream-fallback"
    assert [a["route"] for a in result["attempts"]] == [
        "primary",
        "edge-fallback",
        "upstream-fallback",
    ]
    return result


@pytest.mark.parametrize("status", MIRROR_DOWN_5XX)
def test_edge_5xx_falls_through_to_the_upstream_fallback(
    producer, tmp_path, monkeypatch, status
):
    name = "krb5-1.22.4.tar.gz"
    result = _edge_down_reaches_upstream(
        producer,
        tmp_path,
        monkeypatch,
        HTTPError(producer.DISTFILES + name, 404, "Not Found", {}, None),
        HTTPError(producer.EDGE_DISTFILES + name, status, "down", {}, None),
    )
    assert [a["status"] for a in result["attempts"][:2]] == [404, status]


@pytest.mark.parametrize("kind", ["no-route", "refused", "reset", "timeout", "dns-again"])
def test_edge_connection_error_falls_through_to_the_upstream_fallback(
    producer, tmp_path, monkeypatch, kind
):
    name = "krb5-1.22.4.tar.gz"
    _edge_down_reaches_upstream(
        producer,
        tmp_path,
        monkeypatch,
        HTTPError(producer.DISTFILES + name, 503, "down", {}, None),
        _transport_errors()[kind],
    )


def test_mirror_outage_retries_are_bounded_then_fall_through(
    producer, tmp_path, monkeypatch
):
    # The real download_url: each distfiles route gets the bounded source
    # retry (SOURCE_FETCH_ATTEMPTS, ljqo4), then the next route is tried.
    # Every retry is recorded on the failed attempt.
    data = b"MIT krb5 1.22.4 release tarball"
    name = "krb5-1.22.4.tar.gz"
    primary = producer.DISTFILES + name
    edge = producer.EDGE_DISTFILES + name
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls, waits = [], []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        if request.full_url == primary:
            raise HTTPError(primary, 503, "Service Unavailable", {}, None)
        if request.full_url == edge:
            raise ConnectionResetError(104, "Connection reset by peer")
        return _Source(request.full_url, [data])

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", waits.append)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    result = producer.fetch_source(
        "krb5",
        name,
        hashlib.sha512(data).hexdigest(),
        tmp_path / "s",
        recipe=_apkbuild("krb5-1.22.4-r0"),
        version="1.22.4-r0",
    )
    attempts = producer.SOURCE_FETCH_ATTEMPTS
    assert calls == [primary] * attempts + [edge] * attempts + [KRB5_URL]
    assert len(waits) == 2 * (attempts - 1)
    assert result["route"] == "upstream-fallback"
    assert [len(a["transport_retries"]) for a in result["attempts"]] == [
        attempts - 1,
        attempts - 1,
        0,
    ]


def test_edge_outage_with_a_refused_recipe_names_both_causes(
    producer, tmp_path, monkeypatch
):
    name = "source-2.0.tar.gz"
    primary = producer.DISTFILES + name
    edge = producer.EDGE_DISTFILES + name
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls = []
    monkeypatch.setattr(producer, "download_url", _serving(calls, {primary: 503, edge: 502}))
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "component",
            name,
            "a" * 128,
            tmp_path / "s",
            recipe=_recipe("http://h.example/source-2.0.tar.gz"),
            version="2.0-r0",
        )
    message = str(failure.value)
    assert "upstream-fallback refused" in message and "https" in message
    assert primary + " (status 503)" in message and edge + " (status 502)" in message
    assert calls == [primary, edge]


def test_unparseable_recipe_is_never_read_unless_the_fallback_is_needed(
    producer, tmp_path, monkeypatch
):
    # Resolution is lazy: a recipe this reader refuses cannot break a build
    # that distfiles serves.
    data = b"v3.24 distfiles bytes"
    primary = producer.DISTFILES + "source.tar.gz"
    calls = []
    monkeypatch.setattr(producer, "download_url", _serving(calls, {primary: data}))
    result = producer.fetch_source(
        "component",
        "source.tar.gz",
        hashlib.sha512(data).hexdigest(),
        tmp_path / "s",
        recipe="source=\"$(curl evil)\"\n",
        version="1-r0",
    )
    assert result["route"] == "primary"


def test_redirect_to_plain_http_is_refused_and_not_retried(producer):
    from urllib.error import URLError
    from urllib.request import Request

    handler = producer.HttpsOnlyRedirectHandler()
    request = Request("https://github.com/x/y/releases/download/v1/y-1.tar.gz")
    with pytest.raises(URLError, match="non-HTTPS redirect"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "http://objects.example/y-1.tar.gz"
        )
    import build_native_runtime

    try:
        handler.redirect_request(
            request, None, 302, "Found", {}, "http://objects.example/y-1.tar.gz"
        )
    except URLError as refused:
        assert not build_native_runtime.is_transient_fetch_error(refused)


def test_https_cross_host_redirect_is_followed(producer):
    # GitHub release downloads redirect to a githubusercontent.com host; the
    # bytes are bound by SHA512, so the host change is allowed, HTTPS only.
    from urllib.request import Request

    handler = producer.HttpsOnlyRedirectHandler()
    request = Request("https://github.com/x/y/releases/download/v1/y-1.tar.gz")
    followed = handler.redirect_request(
        request, None, 302, "Found", {}, "https://release-assets.example/y-1.tar.gz"
    )
    assert followed.full_url == "https://release-assets.example/y-1.tar.gz"


# ─── Security-review follow-ups (zazmk.8 review, 2026-12-15) ──────────────
# LOW-1: an assignment inside an unevaluated block is not a top-level one.
@pytest.mark.parametrize(
    "block",
    [
        "if [ -n \"$x\" ]; then\nh=evil.example.org\nfi\n",
        "if true\nthen\nh=evil.example.org\nelse\nh=other.example.org\nfi\n",
        "for f in a b; do\nh=evil.example.org\ndone\n",
        "while false; do\nh=evil.example.org\ndone\n",
        "_set() {\nh=evil.example.org\n}\n",
        "(\nh=evil.example.org\n)\n",
        "cat > /dev/null <<EOF\nh=evil.example.org\nEOF\n",
        "echo \"multi\nh=evil.example.org\"\n",
        "true \\\n&& h=evil.example.org\n",
    ],
)
def test_assignment_inside_an_unevaluated_block_is_opaque(producer, block):
    recipe = _recipe(
        "https://$h/source-2.0.tar.gz", prelude="h=good.example.org\n" + block
    )
    with pytest.raises(producer.RecipeSourceRefused, match="recipe variable h"):
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )


def test_assignment_after_a_closed_block_is_still_evaluated(producer):
    # Opaque blocks end where they close; a later plain assignment of another
    # name still resolves (the real krb5 recipe also has functions after it).
    recipe = _recipe(
        "https://$h/source-2.0.tar.gz",
        prelude="if true; then\n_other=1\nfi\nh=good.example.org\n",
    )
    assert producer.recipe_source_url(
        recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
    ) == "https://good.example.org/source-2.0.tar.gz"


# LOW-2: expansion is bounded and refuses instead of hanging or exhausting memory.
def test_pathological_glob_finishes_quickly(producer):
    # No match leaves the value unchanged (shell semantics); the point is
    # that deciding so is linear, not exponential backtracking.
    import time

    prelude = "a=" + "x" * 200 + "\n_v=${a%%*x*x*x*x*x*y}\n"
    recipe = _recipe("https://h.example/$_v/source-2.0.tar.gz", prelude=prelude)
    started = time.monotonic()
    url = producer.recipe_source_url(
        recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
    )
    assert url == "https://h.example/" + "x" * 200 + "/source-2.0.tar.gz"
    assert time.monotonic() - started < 2


def test_glob_with_many_wildcards_resolves_without_backtracking(producer):
    # The same shape, matching, over a long value, is linear time.
    import time

    prelude = "a=" + "x" * 3000 + "y\n_v=${a%%*x*x*x*x*x*y}\n"
    recipe = _recipe("https://h.example/v$_v/source-2.0.tar.gz", prelude=prelude)
    started = time.monotonic()
    url = producer.recipe_source_url(
        recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
    )
    assert url == "https://h.example/v/source-2.0.tar.gz"
    assert time.monotonic() - started < 2


def test_doubling_assignments_refuse_at_the_length_cap(producer):
    import time

    prelude = "a=xxxxxxxx\n" + "a=$a$a\n" * 40
    recipe = _recipe("https://h.example/$a/source-2.0.tar.gz", prelude=prelude)
    started = time.monotonic()
    with pytest.raises(producer.RecipeSourceRefused, match="recipe variable a"):
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )
    assert time.monotonic() - started < 2


def test_substitution_cannot_grow_past_the_length_cap(producer):
    prelude = "a=" + "x" * 2000 + "\n_v=${a//x/yyyyyyyy}\n"
    recipe = _recipe("https://h.example/$_v/source-2.0.tar.gz", prelude=prelude)
    with pytest.raises(producer.RecipeSourceRefused):
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )


# INFO-1: the recipe-named host must be a plain DNS name.
@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "2130706433",
        "0x7f000001",
        "0x7f.0.0.1",
        "017700000001",
        "10.0.0.1",
        "[::1]",
        "[fe80::1]",
        "localhost",
        "app.localhost",
        "intranet",
        "xn--e1afmkfd.xn--p1ai",
        "bücher.example",
        "example.com.",
        "exa_mple.com",
        "-bad.example.com",
    ],
)
def test_recipe_host_must_be_a_plain_dns_name(producer, host):
    with pytest.raises(producer.RecipeSourceRefused, match="host"):
        producer.recipe_source_url(
            _recipe(f"https://{host}/source-2.0.tar.gz"),
            "source-2.0.tar.gz",
            origin="component",
            version="2.0-r0",
        )


@pytest.mark.parametrize(
    "host", ["web.mit.edu", "github.com", "lib.openmpt.org", "a-b.example.co.uk"]
)
def test_recipe_host_accepts_plain_dns_names(producer, host):
    assert producer.recipe_source_url(
        _recipe(f"https://{host}/source-2.0.tar.gz"),
        "source-2.0.tar.gz",
        origin="component",
        version="2.0-r0",
    ) == f"https://{host}/source-2.0.tar.gz"


# INFO-3: a refused redirect closes the intermediate response.
def test_refused_redirect_closes_the_intermediate_response(producer):
    from urllib.error import URLError
    from urllib.request import Request

    class Response:
        closed = False

        def close(self):
            self.closed = True

    response = Response()
    with pytest.raises(URLError):
        producer.HttpsOnlyRedirectHandler().redirect_request(
            Request("https://github.com/x"), response, 302, "Found", {},
            "http://objects.example/y?token=secret",
        )
    assert response.closed


def test_refused_redirect_message_omits_the_query(producer):
    from urllib.error import URLError
    from urllib.request import Request

    with pytest.raises(URLError) as refused:
        producer.HttpsOnlyRedirectHandler().redirect_request(
            Request("https://github.com/x"), None, 302, "Found", {},
            "http://objects.example/y?X-Amz-Signature=secret#frag",
        )
    assert "secret" not in str(refused.value) and "frag" not in str(refused.value)
    assert "http://objects.example/y" in str(refused.value)


# INFO-2: the shipped receipt records no signed redirect tokens or full headers.
def test_download_record_strips_query_and_keeps_allowlisted_headers(
    producer, tmp_path, monkeypatch
):
    url = "https://github.com/o/r/releases/download/v1/r-1.tar.gz"
    final = (
        "https://release-assets.githubusercontent.com/github-production-release"
        "-asset/1/2?sp=r&sv=2018&sig=SECRETSIG&jwt=SECRETJWT#frag"
    )

    class Signed(_Source):
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": "5",
            "ETag": '"abc"',
            "Last-Modified": "Mon, 14 Dec 2026 00:00:00 GMT",
            "Set-Cookie": "session=SECRETCOOKIE",
            "X-Amz-Request-Id": "internal-id",
            "Location": final,
        }

    monkeypatch.setattr(
        producer, "urlopen", lambda request, **_k: Signed(final, [b"bytes"])
    )
    record = producer.download_url(url, tmp_path / "s")
    assert record["final_url"] == (
        "https://release-assets.githubusercontent.com/github-production-release"
        "-asset/1/2"
    )
    assert record["url"] == url
    assert record["headers"] == {
        "Content-Type": "application/octet-stream",
        "Content-Length": "5",
        "ETag": '"abc"',
        "Last-Modified": "Mon, 14 Dec 2026 00:00:00 GMT",
    }
    assert "SECRET" not in json.dumps(record)


def test_failed_attempt_headers_are_allowlisted_too(producer, tmp_path, monkeypatch):
    def download(url, path, **_options):
        raise HTTPError(
            url,
            404,
            "Not Found",
            {"Content-Type": "text/html", "Set-Cookie": "s=SECRETCOOKIE"},
            None,
        )

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source("component", "s.tar.gz", "a" * 128, tmp_path / "s")
    assert failure.value.attempts[0]["headers"] == {"Content-Type": "text/html"}
    assert "SECRET" not in json.dumps(failure.value.attempts, default=str)


def test_rename_splits_at_the_first_separator_as_abuild_does(producer):
    # abuild: name = ${f%%::*}, url = ${f#*::}.
    assert producer.recipe_source_url(
        _recipe("source-2.0.tar.gz::https://h.example/get::v2/source"),
        "source-2.0.tar.gz",
        origin="component",
        version="2.0-r0",
    ) == "https://h.example/get::v2/source"


def test_comment_lines_inside_an_opaque_block_do_not_poison_names(producer):
    # The real mupdf recipe comments out `subpackages="$subpackages
    # $pkgname-cpp:_cpp"` inside a `case "$CARCH"` block.
    recipe = _recipe(
        "https://h.example/$pkgname/source-$pkgver.tar.gz",
        prelude='case "$CARCH" in\n\tx86)\n\t\t#subpackages="$pkgname-cpp"\n\t\t;;\nesac\n',
    )
    assert producer.recipe_source_url(
        recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
    ) == "https://h.example/component/source-2.0.tar.gz"


# ─── Upstream-fallback redirect allowlist (PO decision, zazmk.8) ──────────
# On the upstream-fallback route a redirect is followed only from github.com
# to the hosts in UPSTREAM_FALLBACK_REDIRECTS; every other hop is refused.
GITHUB_RELEASE = "https://github.com/libffi/libffi/releases/download/v3.8.3/libffi-3.8.3.tar.gz"


def _allowlisted_redirect(producer, source, target, fp=None):
    from urllib.request import Request

    return producer.UpstreamFallbackRedirectHandler().redirect_request(
        Request(source), fp, 302, "Found", {}, target
    )


def test_upstream_fallback_redirect_allowlist_is_one_named_constant(producer):
    assert producer.UPSTREAM_FALLBACK_REDIRECTS == {
        "github.com": frozenset(
            {"release-assets.githubusercontent.com", "codeload.github.com"}
        )
    }


@pytest.mark.parametrize(
    "target",
    [
        "https://release-assets.githubusercontent.com/github-production-release-asset/1?sig=x",
        "https://codeload.github.com/tukaani-project/xz/tar.gz/refs/tags/v5.8.5",
    ],
)
def test_allowlisted_github_redirect_is_followed(producer, target):
    followed = _allowlisted_redirect(producer, GITHUB_RELEASE, target)
    assert followed.full_url == target


@pytest.mark.parametrize(
    "target",
    [
        "https://objects.githubusercontent.com/x",
        "https://evil.example/libffi-3.8.3.tar.gz",
        "https://github.com/libffi/libffi/archive/v3.8.3.tar.gz",
    ],
)
def test_redirect_to_an_unlisted_host_is_refused(producer, target):
    from urllib.error import URLError

    with pytest.raises(URLError, match="not on the upstream-fallback redirect allowlist"):
        _allowlisted_redirect(producer, GITHUB_RELEASE, target)


@pytest.mark.parametrize(
    "source",
    [
        "https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.4.tar.gz",
        "https://gitlab.com/x/y.tar.gz",
        "https://github.com.evil.example/x.tar.gz",
        "https://evilgithub.com/x.tar.gz",
    ],
)
def test_allowlisted_target_from_a_non_github_origin_is_refused(producer, source):
    from urllib.error import URLError

    with pytest.raises(URLError, match="not on the upstream-fallback redirect allowlist"):
        _allowlisted_redirect(
            producer, source, "https://release-assets.githubusercontent.com/x"
        )


@pytest.mark.parametrize(
    "source", ["https://release-assets.githubusercontent.com/a", "https://codeload.github.com/a"]
)
def test_redirect_onward_from_an_allowlisted_cdn_is_refused(producer, source):
    from urllib.error import URLError

    with pytest.raises(URLError, match="not on the upstream-fallback redirect allowlist"):
        _allowlisted_redirect(producer, source, "https://codeload.github.com/b")


@pytest.mark.parametrize(
    "target",
    [
        "https://release-assets.githubusercontent.com.evil.example/x",
        "https://evilgithub.com/x",
        "https://codeload.github.com.evil.example/x",
        "https://release-assets.githubusercontent.com./x",
        "https://release-assets.githubusercontent.com:8443/x",
        "https://user:pw@release-assets.githubusercontent.com/x",
        "https://xn--release-assets-githubusercontent-9oc.com/x",
        "https://release-a\u017f\u017fets.githubusercontent.com/x",
    ],
)
def test_lookalike_redirect_targets_are_refused(producer, target):
    from urllib.error import URLError

    with pytest.raises(URLError, match="not on the upstream-fallback redirect allowlist") as refused:
        _allowlisted_redirect(producer, GITHUB_RELEASE, target)
    assert "pw" not in str(refused.value)


def test_redirect_host_case_folds_ascii_only(producer):
    from urllib.error import URLError

    followed = _allowlisted_redirect(
        producer,
        "https://GitHub.COM/libffi/libffi/releases/download/v3.8.3/x.tar.gz",
        "https://Release-Assets.GitHubUserContent.com/x",
    )
    assert followed.full_url == "https://Release-Assets.GitHubUserContent.com/x"
    # Non-ASCII letters that fold to ASCII must not pass as it: U+017F LONG S
    # casefolds to "s", and U+0131 DOTLESS I upper-cases to "I".
    assert "release-a\u017f\u017fets".casefold() == "release-assets"
    assert "g\u0131thub.com".upper().lower() == "github.com"
    with pytest.raises(URLError, match="not on the upstream-fallback redirect allowlist"):
        _allowlisted_redirect(
            producer, GITHUB_RELEASE, "https://release-a\u017f\u017fets.githubusercontent.com/x"
        )
    with pytest.raises(URLError, match="not on the upstream-fallback redirect allowlist"):
        _allowlisted_redirect(
            producer, "https://g\u0131thub.com/x", "https://codeload.github.com/x"
        )


def test_allowlist_refusal_names_host_and_reason_without_query_or_credentials(producer):
    from urllib.error import URLError

    class Response:
        closed = False

        def close(self):
            self.closed = True

    response = Response()
    with pytest.raises(URLError) as refused:
        _allowlisted_redirect(
            producer,
            "https://user:secret@github.com/x?token=SECRETQ",
            "https://evil.example/y?sig=SECRETSIG#frag",
            fp=response,
        )
    message = str(refused.value)
    assert "evil.example" in message and "github.com" in message
    assert "not on the upstream-fallback redirect allowlist" in message
    assert "SECRET" not in message and "secret" not in message and "frag" not in message
    assert response.closed


def test_allowlist_handler_keeps_the_https_only_and_hop_limit_rules(producer):
    from urllib.error import URLError

    assert producer.UpstreamFallbackRedirectHandler.max_redirections == 5
    with pytest.raises(URLError, match="non-HTTPS"):
        _allowlisted_redirect(
            producer, GITHUB_RELEASE, "http://release-assets.githubusercontent.com/x"
        )


def test_only_the_upstream_fallback_route_restricts_redirects(producer, tmp_path, monkeypatch):
    data = b"MIT krb5 1.22.4 release tarball"
    expected = hashlib.sha512(data).hexdigest()
    name = "krb5-1.22.4.tar.gz"
    primary, edge = producer.DISTFILES + name, producer.EDGE_DISTFILES + name
    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    calls, seen = [], []
    monkeypatch.setattr(
        producer,
        "download_url",
        _serving(calls, {primary: 404, edge: 404, KRB5_URL: data}, seen),
    )
    producer.fetch_source(
        "krb5", name, expected, tmp_path / "s",
        recipe=_apkbuild("krb5-1.22.4-r0"), version="1.22.4-r0",
    )
    # ljqo4: every route of one source shares one deadline (one budget).
    deadlines = {options.pop("deadline") for _url, options in seen}
    assert len(deadlines) == 1
    assert seen == [
        (primary, {}),
        (edge, {}),
        (KRB5_URL, {"allowlisted_redirects": True}),
    ]


def test_download_url_routes_allowlisted_redirects_through_the_allowlist_opener(
    producer, tmp_path, monkeypatch
):
    used = []
    monkeypatch.setattr(
        producer,
        "urlopen",
        lambda request, **options: used.append(options) or _Source(request.full_url, [b"x"]),
    )
    producer.download_url("https://github.com/a/b.tar.gz", tmp_path / "a", allowlisted_redirects=True)
    producer.download_url("https://github.com/a/c.tar.gz", tmp_path / "b")
    assert used == [
        {"timeout": 120, "allowlisted_redirects": True},
        {"timeout": 120, "allowlisted_redirects": False},
    ]
    handlers = [type(h) for h in producer._FALLBACK_OPENER.handlers]
    assert producer.UpstreamFallbackRedirectHandler in handlers
    assert producer.HttpsOnlyRedirectHandler in [type(h) for h in producer._OPENER.handlers]
    assert producer.UpstreamFallbackRedirectHandler not in [
        type(h) for h in producer._OPENER.handlers
    ]


# enhancedchannelmanager-zazmk.10: the recipe reader against every package
# this project actually builds. The fixture records, for each origin whose
# source group the 0.18.2-0228 dev image build prepared (Build and Push
# Docker Image run 49990373767: 132 origins on AMD64, 131 on ARM64, which has
# no libvpl), the APKBUILD and recipe-directory file names from aports
# 3.24-stable e46a9298 and the signed v3.24 APKINDEX version per
# architecture. Every remote source (a sha512sums file that is not in the
# recipe directory) must either resolve to an https URL for that file, or be
# refused with exactly the rule recorded below. A recipe change that adds a
# refusal, or lifts one, fails here and has to be recorded on purpose. The
# fixture is a snapshot: CI has no network, so refresh it when the build set
# or aports moves.
FALLBACK_RECIPES = APKBUILDS / "fallback-recipes-3.24-20261217.json.gz"
_LOOP = "; a loop, conditional or architecture-specific append is not evaluated"
_OPAQUE = "assigned or used by an unevaluated statement at line "
KNOWN_REFUSALS = {
    # A while loop appends one patch per patch level to source=.
    "bash": "recipe must assign source= exactly once: it assigns source= 2 times (lines 18, 29)" + _LOOP,
    "readline": "recipe must assign source= exactly once: it assigns source= 2 times (lines 21, 31)" + _LOOP,
    # pkgname is mentioned inside a $BOOTSTRAP conditional before source=.
    "brotli": "recipe pkgname is not resolvable: " + _OPAQUE + "18",
    "gcc": "recipe pkgname is not resolvable: " + _OPAQUE + "9",
    "libxml2": "recipe pkgname is not resolvable: " + _OPAQUE + "14",
    "musl": "recipe pkgname is not resolvable: " + _OPAQUE + "17",
    "util-linux": "recipe pkgname is not resolvable: " + _OPAQUE + "56",
    # _openrc_files is a multi-line list of local files spliced into source=.
    "busybox": "a recipe variable adds whitespace to source entry $_openrc_files",
    # _ver is built through `[ $_b -lt 10 ] && _b=0$_b`.
    "sqlite": "recipe variable _ver: recipe variable _b: " + _OPAQUE + "27",
}


def _fallback_recipes():
    import gzip

    return json.loads(gzip.decompress(FALLBACK_RECIPES.read_bytes()))


def _remote_sources(entry, producer):
    from alpine_source_inputs import checksum_rows

    rows = checksum_rows(entry["apkbuild"])
    return sorted(name for name in rows if name not in entry["local_files"])


def test_every_package_we_build_is_read_by_the_fallback_or_refused_by_a_known_rule(
    producer,
):
    recorded = _fallback_recipes()
    assert len(recorded["origins"]) == 132
    resolved, refused = 0, {}
    for origin, entry in recorded["origins"].items():
        sources = _remote_sources(entry, producer)
        for arch, version in entry["versions"].items():
            for filename in sources:
                try:
                    url = producer.recipe_source_url(
                        entry["apkbuild"], filename, origin=origin, version=version
                    )
                except producer.RecipeSourceRefused as error:
                    refused.setdefault(origin, set()).add(str(error))
                    continue
                assert url.startswith("https://"), (origin, filename, url)
                resolved += 1
    assert {origin: messages for origin, messages in refused.items()} == {
        origin: {message} for origin, message in KNOWN_REFUSALS.items()
    }
    # 128 AMD64 and 127 ARM64 remote sources resolve (libvpl is AMD64 only).
    assert resolved == 255


def test_no_package_we_build_needs_plain_http_or_an_architecture_specific_source(
    producer,
):
    # The two zazmk.10 refusal classes. Plain http/ftp stays refused (https
    # only, PO decision), and an arch-conditional source= is not evaluated.
    # Neither occurs in the recorded build set, so the reader is not
    # extended; this fails if a recipe starts to need either.
    for origin, entry in _fallback_recipes()["origins"].items():
        text = entry["apkbuild"]
        assert not re.search(r"(?m)^[^#\n]*source\+?=[^\n]*\$\{?CARCH", text), origin
        assert not re.search(r'(?m)case\s+"?\$\{?CARCH\}?"?\s+in(?:(?!esac).)*source\+?=', text, re.S), origin
        for filename in _remote_sources(entry, producer):
            for version in entry["versions"].values():
                try:
                    producer.recipe_source_url(text, filename, origin=origin, version=version)
                except producer.RecipeSourceRefused as error:
                    assert "must be https" not in str(error), (origin, filename)


def test_source_count_refusal_names_the_count_and_lines(producer):
    recipe = _recipe("https://h.example/source-2.0.tar.gz") + (
        'case "$CARCH" in x86_64) source="$source extra.patch" ;; esac\n'
    )
    with pytest.raises(producer.RecipeSourceRefused) as refused:
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )
    assert str(refused.value) == (
        "recipe must assign source= exactly once: it assigns source= 2 times"
        " (lines 4, 8)" + _LOOP
    )


def test_unresolvable_pkgname_names_the_statement_not_a_mismatch(producer):
    recipe = _recipe(
        "https://h.example/source-2.0.tar.gz",
        prelude='if [ -z "$BOOTSTRAP" ]; then\n\tsubpackages="py3-$pkgname"\nfi\n',
    )
    with pytest.raises(producer.RecipeSourceRefused) as refused:
        producer.recipe_source_url(
            recipe, "source-2.0.tar.gz", origin="component", version="2.0-r0"
        )
    assert str(refused.value) == "recipe pkgname is not resolvable: " + _OPAQUE + "4"


def test_unresolvable_variable_names_the_line_of_the_statement(producer):
    with pytest.raises(producer.RecipeSourceRefused) as refused:
        producer.recipe_source_url(
            _apkbuild("sqlite-3.54.1-r0"),
            "sqlite-autoconf-3540100.tar.gz",
            origin="sqlite",
            version="3.54.1-r0",
        )
    assert str(refused.value).startswith("recipe variable _ver: recipe variable _b: " + _OPAQUE)


# ─── enhancedchannelmanager-ljqo4: bounded source-fetch retries ─────────
#
# Image builds failed when GitLab's anti-bot proxy answered the apk-tools
# upstream fallback with HTTP 418 (runs 50346418344, 50375860488 AMD64) and
# when a lazy promisor fetch for an aports recipe failed (run 50375860488
# ARM64). Every source route now retries 408/418/425/429/5xx and transport
# failures with exponential backoff and jitter inside a per-source time
# budget; git network failures likewise. Integrity is untouched: every retry
# starts from an empty file and every route's bytes must still match the
# signed recipe's sha512sums row.

APK_TOOLS = "apk-tools-v3.0.13.tar.gz"
APK_TOOLS_GITLAB = (
    "https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS
)


def _apk_tools_recipe():
    return (
        "pkgname=apk-tools\npkgver=3.0.13\npkgrel=0\n"
        'source="https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/'
        'v$pkgver/apk-tools-v$pkgver.tar.gz"\n'
    )


class _Clock:
    """Fake monotonic clock: only sleeps and request durations move it."""

    def __init__(self):
        self.now = 1000.0
        self.waits = []
        self.started = []

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def _http_error(url, status, retry_after=None):
    from email.message import Message

    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, status, "recorded", headers, None)


def _upstream(producer, monkeypatch, responses, *, request_seconds=0.0):
    """Real download_url and fetch_source over a scripted urlopen.

    ``responses`` maps URL to a list consumed per request: an int is an
    HTTP status raised as HTTPError, an exception is raised, bytes are
    served, and a (status, retry_after) tuple is a status with Retry-After.
    A URL absent from ``responses`` answers 404.
    """
    clock = _Clock()
    calls, timeouts = [], []

    def urlopen(request, **kwargs):
        url = request.full_url
        calls.append(url)
        timeouts.append(kwargs.get("timeout"))
        clock.started.append(clock.now)
        clock.now += request_seconds
        queue = responses.get(url)
        if not queue:
            raise _http_error(url, 404)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, tuple):
            raise _http_error(url, item[0], item[1])
        if isinstance(item, int):
            raise _http_error(url, item)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, list):
            return _Source(url, item)
        return _Source(url, [item])

    monkeypatch.setattr(producer, "UPSTREAM_ROUTES", {})
    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr(producer, "_now", lambda: clock.now)
    monkeypatch.setattr("time.sleep", clock.sleep)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    return clock, calls, timeouts


def _fetch_apk_tools(producer, tmp_path, data):
    return producer.fetch_source(
        "apk-tools",
        APK_TOOLS,
        hashlib.sha512(data).hexdigest(),
        tmp_path / "source",
        recipe=_apk_tools_recipe(),
        version="3.0.13-r0",
    )


def test_upstream_418_is_retried_with_backoff_then_verified(
    producer, tmp_path, monkeypatch
):
    data = b"apk-tools 3.0.13 release archive"
    clock, calls, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [418, 418, data]}
    )
    result = _fetch_apk_tools(producer, tmp_path, data)
    primary = producer.DISTFILES + APK_TOOLS
    edge = producer.EDGE_DISTFILES + APK_TOOLS
    # 404 on both distfiles routes is a fall-through, never retried.
    assert calls == [primary, edge] + [APK_TOOLS_GITLAB] * 3
    assert clock.waits == [2.0, 4.0]
    assert result["route"] == "upstream-fallback"
    assert (tmp_path / "source").read_bytes() == data
    retries = result["attempts"][-1]["transport_retries"]
    assert [(r["attempt"], r["status"]) for r in retries] == [(1, 418), (2, 418)]
    assert [r["wait_seconds"] for r in retries] == [2.0, 4.0]


@pytest.mark.parametrize("status", [408, 418, 425, 429, 500, 502, 503, 504])
def test_every_transient_status_is_retried_on_the_source_route(
    producer, tmp_path, monkeypatch, status
):
    data = b"apk-tools 3.0.13 release archive"
    _, calls, _ = _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [status, data]})
    assert _fetch_apk_tools(producer, tmp_path, data)["route"] == "upstream-fallback"
    assert calls.count(APK_TOOLS_GITLAB) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 410, 451])
def test_other_4xx_on_the_upstream_route_is_not_retried(
    producer, tmp_path, monkeypatch, status
):
    _, calls, _ = _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [status]})
    with pytest.raises(producer.SourceFetchError, match=f"status {status}"):
        _fetch_apk_tools(producer, tmp_path, b"never served")
    assert calls.count(APK_TOOLS_GITLAB) == 1


def test_distfiles_404_is_a_single_request_per_route(producer, tmp_path, monkeypatch):
    data = b"edge bytes"
    edge = producer.EDGE_DISTFILES + APK_TOOLS
    clock, calls, _ = _upstream(producer, monkeypatch, {edge: [data]})
    assert _fetch_apk_tools(producer, tmp_path, data)["route"] == "edge-fallback"
    assert calls == [producer.DISTFILES + APK_TOOLS, edge]
    assert clock.waits == []


def test_a_distfiles_418_is_retried_but_still_has_no_alternate_route(
    producer, tmp_path, monkeypatch
):
    # zazmk.9 kept every non-404/5xx 4xx on a distfiles route fatal (it may
    # be a block, not a missing file). Retrying does not change that.
    primary = producer.DISTFILES + APK_TOOLS
    _, calls, _ = _upstream(producer, monkeypatch, {primary: [418]})
    with pytest.raises(producer.SourceFetchError, match="no alternate route"):
        _fetch_apk_tools(producer, tmp_path, b"never served")
    assert calls == [primary] * producer.SOURCE_FETCH_ATTEMPTS


def test_retry_after_is_honoured_and_capped(producer, tmp_path, monkeypatch):
    data = b"apk-tools 3.0.13 release archive"
    clock, _, _ = _upstream(
        producer,
        monkeypatch,
        {APK_TOOLS_GITLAB: [(429, "7"), (503, "3600"), data]},
    )
    _fetch_apk_tools(producer, tmp_path, data)
    # 7s exceeds the 2s backoff and is honoured; 3600s is cut to the cap.
    assert clock.waits == [7.0, producer.RETRY_AFTER_CAP_SECONDS]


def test_retry_after_http_date_is_honoured(producer, tmp_path, monkeypatch):
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone

    data = b"apk-tools 3.0.13 release archive"
    when = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True
    )
    clock, _, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [(503, when), data]}
    )
    _fetch_apk_tools(producer, tmp_path, data)
    assert len(clock.waits) == 1 and 15.0 <= clock.waits[0] <= 20.0


@pytest.mark.parametrize("value", ["soon", "-5", "1e9", "", "0"])
def test_unusable_or_short_retry_after_falls_back_to_backoff(
    producer, tmp_path, monkeypatch, value
):
    data = b"apk-tools 3.0.13 release archive"
    clock, _, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [(429, value), data]}
    )
    _fetch_apk_tools(producer, tmp_path, data)
    assert clock.waits == [2.0]


def test_persistent_418_fails_within_the_budget_naming_every_url(
    producer, tmp_path, monkeypatch
):
    clock, calls, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [418]}, request_seconds=1.0
    )
    start = clock.now
    with pytest.raises(producer.SourceFetchError) as failure:
        _fetch_apk_tools(producer, tmp_path, b"never served")
    assert clock.now - start <= producer.SOURCE_FETCH_BUDGET_SECONDS
    assert calls.count(APK_TOOLS_GITLAB) == producer.SOURCE_FETCH_ATTEMPTS
    message = str(failure.value)
    for url in [
        producer.DISTFILES + APK_TOOLS,
        producer.EDGE_DISTFILES + APK_TOOLS,
        APK_TOOLS_GITLAB,
    ]:
        assert url in message
    assert f"(status 418, {producer.SOURCE_FETCH_ATTEMPTS} attempts)" in message
    assert not failure.value.integrity
    line = producer.failure_error_line(failure.value)
    assert line.startswith("::error::")
    assert "upstream fetch failure, not an integrity failure" in line
    assert "apk-tools" in line and APK_TOOLS_GITLAB in line
    assert "\n" not in line


def test_slow_upstream_stops_retrying_when_the_budget_is_spent(
    producer, tmp_path, monkeypatch
):
    # Each 503 takes 100s to arrive: the budget, not the attempt count, ends
    # the run, and no wait is started that would cross the deadline.
    clock, calls, timeouts = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [503]}, request_seconds=100.0
    )
    start = clock.now
    with pytest.raises(producer.SourceFetchError):
        _fetch_apk_tools(producer, tmp_path, b"never served")
    assert calls.count(APK_TOOLS_GITLAB) < producer.SOURCE_FETCH_ATTEMPTS
    budget = producer.SOURCE_FETCH_BUDGET_SECONDS
    assert clock.now - start <= budget + 100.0
    assert all(0 < t <= producer.SOURCE_REQUEST_TIMEOUT_SECONDS for t in timeouts)
    # A request's timeout never exceeds what is left of the budget, and here
    # the last one had less than a full request timeout left.
    deadline = start + budget
    assert all(
        at + t <= deadline + 1e-6 for at, t in zip(clock.started, timeouts)
    )
    assert timeouts[-1] < producer.SOURCE_REQUEST_TIMEOUT_SECONDS


def test_corrupted_body_after_a_retry_is_still_rejected(
    producer, tmp_path, monkeypatch
):
    data = b"apk-tools 3.0.13 release archive"
    clock, calls, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [418, b"tampered archive bytes"]}
    )
    with pytest.raises(producer.SourceFetchError, match="SHA512 mismatch") as failure:
        _fetch_apk_tools(producer, tmp_path, data)
    # Wrong bytes are never retried: one 418 retry, then the verified failure.
    assert calls.count(APK_TOOLS_GITLAB) == 2 and clock.waits == [2.0]
    assert failure.value.integrity
    line = producer.failure_error_line(failure.value)
    assert "integrity failure" in line and "not an integrity" not in line


def test_partial_body_then_retry_restarts_from_an_empty_file(
    producer, tmp_path, monkeypatch
):
    data = b"apk-tools 3.0.13 release archive"
    _upstream(
        producer,
        monkeypatch,
        {
            APK_TOOLS_GITLAB: [
                [b"apk-tools 3.0.13 rel", ConnectionResetError(104, "reset")],
                data,
            ]
        },
    )
    result = _fetch_apk_tools(producer, tmp_path, data)
    assert (tmp_path / "source").read_bytes() == data
    assert result["sha512"] == hashlib.sha512(data).hexdigest()


def test_truncated_body_after_a_retry_is_rejected_not_accepted(
    producer, tmp_path, monkeypatch
):
    # A short body that ends cleanly is not a transport error; the SHA512
    # check is what refuses it, after the retry, and it is not retried.
    data = b"apk-tools 3.0.13 release archive"
    _, calls, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [503, data[:-4]]}
    )
    with pytest.raises(producer.SourceFetchError, match="SHA512 mismatch"):
        _fetch_apk_tools(producer, tmp_path, data)
    assert calls.count(APK_TOOLS_GITLAB) == 2


def test_apk_and_index_downloads_keep_the_shared_transport_policy(
    producer, tmp_path, monkeypatch
):
    # download_url without a deadline (APKINDEX and APK files) is unchanged:
    # a 418 there is fatal at once, as build_native_runtime decides.
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        raise _http_error(request.full_url, 418)

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda *_a: pytest.fail("418 retried"))
    with pytest.raises(HTTPError):
        producer.download_url("https://dl-cdn.example/x.apk", tmp_path / "x.apk")
    assert len(calls) == 1


# ─── git: the exact original object retrieval ───────────────────────────


def _git_runner(results):
    """subprocess.run stand-in: per call, (returncode, stdout, stderr) or an
    exception instance to raise."""
    import subprocess

    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        item = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(item, BaseException):
            raise item
        code, stdout, stderr = item
        return subprocess.CompletedProcess(command, code, stdout, stderr)

    return run, calls


PROMISOR_FAILURE = (
    b"error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\n"
    b"fatal: could not fetch 3f1c0ffee from promisor remote\n"
)


def _git(producer, monkeypatch, results):
    run, calls = _git_runner(results)
    clock = _Clock()
    monkeypatch.setattr(producer.subprocess, "run", run)
    monkeypatch.setattr(producer, "_now", lambda: clock.now)
    monkeypatch.setattr("time.sleep", clock.sleep)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    return clock, calls


ARCHIVE = ["archive", "--format=tar", "abc123:main/libvorbis"]


def test_transient_git_failure_is_retried_and_returns_only_the_good_output(
    producer, tmp_path, monkeypatch
):
    clock, calls = _git(
        producer,
        monkeypatch,
        [(128, b"partial", PROMISOR_FAILURE), (128, b"", PROMISOR_FAILURE),
         (0, b"exact tar bytes", b"")],
    )
    log = tmp_path / "git-fetch.log"
    out = producer.git_command(tmp_path, ARCHIVE, {}, log)
    assert out == b"exact tar bytes"
    assert len(calls) == 3 and clock.waits == [2.0, 4.0]
    text = log.read_text()
    assert text.count("exit=128") == 2 and text.count("exit=0") == 1
    assert "retry 1/" in text and "retry 2/" in text


@pytest.mark.parametrize(
    "stderr",
    [
        b"fatal: unable to access 'https://github.com/alpinelinux/aports/': "
        b"Could not resolve host: github.com\n",
        b"fatal: the remote end hung up unexpectedly\nfatal: early EOF\n",
        b"error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly\n",
        b"fatal: unable to access 'https://github.com/alpinelinux/aports/': "
        b"Failed to connect to github.com port 443 after 130000 ms: "
        b"Connection timed out\n",
        b"fatal: unable to access 'https://github.com/alpinelinux/aports/': "
        b"The requested URL returned error: 429\n",
        b"fetch-pack: unexpected disconnect while reading sideband packet\n",
    ],
)
def test_git_network_failures_are_transient(producer, stderr):
    assert producer.git_failure_is_transient(stderr)


@pytest.mark.parametrize(
    "stderr",
    [
        b"fatal: not a valid object name abc123:main/libvorbis\n",
        b"fatal: unable to access 'https://github.com/alpinelinux/aports/': "
        b"SSL certificate problem: unable to get local issuer certificate\n",
        b"fatal: unable to access 'https://github.com/alpinelinux/aports/': "
        b"The requested URL returned error: 403\n",
        b"fatal: remote error: upload-pack: not our ref 3f1c0ffee\n"
        b"fatal: could not fetch 3f1c0ffee from promisor remote\n",
        b"fatal: Authentication failed for 'https://github.com/alpinelinux/aports/'\n",
        b"",
    ],
)
def test_git_local_and_identity_failures_are_not_transient(producer, stderr):
    assert not producer.git_failure_is_transient(stderr)


def test_non_transient_git_failure_is_not_retried(producer, tmp_path, monkeypatch):
    clock, calls = _git(
        producer, monkeypatch, [(128, b"", b"fatal: not a valid object name x\n")]
    )
    with pytest.raises(producer.InputError, match="not a valid object name") as failure:
        producer.git_command(tmp_path, ARCHIVE, {}, tmp_path / "git-fetch.log")
    assert len(calls) == 1 and clock.waits == []
    assert not isinstance(failure.value, producer.GitFetchError)


def test_git_timeout_is_retried(producer, tmp_path, monkeypatch):
    import subprocess

    _, calls = _git(
        producer,
        monkeypatch,
        [subprocess.TimeoutExpired(["git"], 120), (0, b"tar", b"")],
    )
    assert producer.git_command(tmp_path, ARCHIVE, {}, tmp_path / "log") == b"tar"
    assert len(calls) == 2
    assert all(
        0 < kwargs["timeout"] <= producer.GIT_ATTEMPT_TIMEOUT_SECONDS
        for _, kwargs in calls
    )


def test_persistent_git_failure_is_bounded_and_named_as_an_upstream_failure(
    producer, tmp_path, monkeypatch
):
    clock, calls = _git(producer, monkeypatch, [(128, b"", PROMISOR_FAILURE)])
    with pytest.raises(producer.GitFetchError) as failure:
        producer.git_command(tmp_path, ARCHIVE, {}, tmp_path / "git-fetch.log")
    assert len(calls) == producer.GIT_ATTEMPTS
    assert sum(clock.waits) <= producer.GIT_BUDGET_SECONDS
    message = str(failure.value)
    assert message.startswith("exact original Git object retrieval failed")
    assert f"after {producer.GIT_ATTEMPTS} attempts" in message
    assert "could not fetch 3f1c0ffee from promisor remote" in message
    assert "main/libvorbis" in message
    line = producer.failure_error_line(failure.value)
    assert line.startswith("::error::")
    assert "upstream fetch failure, not an integrity failure" in line
    assert "\n" not in line


def test_git_attempt_timeouts_never_exceed_the_remaining_budget(
    producer, tmp_path, monkeypatch
):
    import subprocess

    clock = _Clock()
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs["timeout"])
        clock.now += kwargs["timeout"]
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(producer.subprocess, "run", run)
    monkeypatch.setattr(producer, "_now", lambda: clock.now)
    monkeypatch.setattr("time.sleep", clock.sleep)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    start = clock.now
    with pytest.raises(producer.GitFetchError):
        producer.git_command(tmp_path, ARCHIVE, {}, tmp_path / "log")
    assert clock.now - start <= producer.GIT_BUDGET_SECONDS + 1e-6


def test_main_prints_one_error_line_and_still_fails(
    producer, tmp_path, monkeypatch, capsys
):
    error = producer.SourceFetchError(
        "upstream-fallback source retrieval failed",
        [{"url": APK_TOOLS_GITLAB, "status": 418, "transport_retries": []}],
        origin="apk-tools",
        filename=APK_TOOLS,
    )

    def prepare(*_args):
        raise error

    monkeypatch.setattr(producer, "prepare", prepare)
    monkeypatch.setattr(
        "sys.argv",
        [
            "prepare",
            "--runtime-inventory", str(tmp_path / "i.json"),
            "--architecture", "x86_64",
            "--output-dir", str(tmp_path / "o"),
            "--work-dir", str(tmp_path / "w"),
            "--receipt-file", str(tmp_path / "r.json"),
        ],
    )
    with pytest.raises(producer.SourceFetchError):
        producer.main()
    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("::error::")]
    assert len(lines) == 1 and "upstream fetch failure" in lines[0]


def test_other_input_errors_get_no_fetch_error_line(producer):
    assert producer.failure_error_line(producer.InputError("bad inventory")) is None


# ─── ljqo4 security-review fix-ups ──────────────────────────────────────


def test_a_route_started_with_no_budget_left_fails_cleanly(
    producer, tmp_path, monkeypatch
):
    # Review finding 1: the primary hangs until the shared budget is spent,
    # so edge would start with a zero or negative timeout. It must not be
    # requested at all; the failure is a named, non-integrity SourceFetchError.
    budget = producer.SOURCE_FETCH_BUDGET_SECONDS
    primary = producer.DISTFILES + APK_TOOLS
    clock, calls, timeouts = _upstream(
        producer,
        monkeypatch,
        {primary: [TimeoutError("timed out")]},
        request_seconds=budget,
    )
    with pytest.raises(producer.SourceFetchError) as failure:
        _fetch_apk_tools(producer, tmp_path, b"never served")
    assert calls == [primary]
    assert all(t > 0 for t in timeouts)
    message = str(failure.value)
    assert "budget" in message and primary in message
    assert "edge-fallback" in message
    assert not failure.value.integrity
    line = producer.failure_error_line(failure.value)
    assert "upstream fetch failure, not an integrity failure" in line


def test_retry_source_never_starts_a_request_below_the_minimum(
    producer, tmp_path, monkeypatch
):
    clock = _Clock()
    monkeypatch.setattr(producer, "_now", lambda: clock.now)
    calls = []
    with pytest.raises(producer.SourceBudgetSpent):
        producer.retry_source(
            lambda attempt, timeout: calls.append(timeout),
            label="x",
            deadline=clock.now + producer.SOURCE_MIN_REQUEST_SECONDS / 2,
            on_retry=lambda *_a: None,
        )
    assert calls == []


@pytest.mark.parametrize(
    "value", ["²", "٣", "9" * 500, "-5", "²³", " 7x"]
)
def test_hostile_retry_after_never_crashes_the_retry(
    producer, tmp_path, monkeypatch, value
):
    # Review finding 2: http.client decodes headers as latin-1, so byte 0xB2
    # arrives as superscript two, which str.isdigit() accepts and float()
    # refuses. Any value that is not plain ASCII digits or an HTTP-date is
    # ignored and the normal backoff applies.
    data = b"apk-tools 3.0.13 release archive"
    clock, _, _ = _upstream(
        producer, monkeypatch, {APK_TOOLS_GITLAB: [(429, value), data]}
    )
    assert _fetch_apk_tools(producer, tmp_path, data)["route"] == "upstream-fallback"
    assert clock.waits == [2.0]


def test_plain_digits_and_http_date_retry_after_still_parse(producer):
    from email.message import Message
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone

    def error(value):
        headers = Message()
        headers["Retry-After"] = value
        return HTTPError("https://x.example/", 429, "x", headers, None)

    assert producer.retry_after_seconds(error("7")) == 7.0
    when = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True
    )
    assert 25.0 <= producer.retry_after_seconds(error(when)) <= 30.0
    assert producer.retry_after_seconds(error("²")) is None


def test_partial_file_from_an_exhausted_route_does_not_block_the_next(
    producer, tmp_path, monkeypatch
):
    # Review finding 3: the primary answers 200 and resets mid-body on every
    # attempt, leaving its last partial at the target. Edge must still run;
    # the partial is kept beside it as evidence, never used or checked.
    data = b"edge distfiles bytes"
    primary = producer.DISTFILES + APK_TOOLS
    edge = producer.EDGE_DISTFILES + APK_TOOLS
    _, calls, _ = _upstream(
        producer,
        monkeypatch,
        {
            primary: [[b"partial primary", ConnectionResetError(104, "reset")]],
            edge: [data],
        },
    )
    target = tmp_path / "source"
    result = _fetch_apk_tools(producer, tmp_path, data)
    assert result["route"] == "edge-fallback"
    assert calls == [primary] * producer.SOURCE_FETCH_ATTEMPTS + [edge]
    assert target.read_bytes() == data
    kept = tmp_path / "source.partial-primary"
    assert kept.read_bytes() == b"partial primary"
    assert result["attempts"][0]["partial_kept_as"] == kept.name


def test_a_kept_partial_is_never_the_verified_source(producer, tmp_path, monkeypatch):
    # The partial is moved aside; if the next route serves wrong bytes the
    # SHA512 check still refuses them (it never reads the partial).
    data = b"apk-tools 3.0.13 release archive"
    primary = producer.DISTFILES + APK_TOOLS
    edge = producer.EDGE_DISTFILES + APK_TOOLS
    _upstream(
        producer,
        monkeypatch,
        {
            primary: [[data[:10], ConnectionResetError(104, "reset")]],
            edge: [b"tampered"],
        },
    )
    with pytest.raises(producer.SourceFetchError, match="SHA512 mismatch"):
        _fetch_apk_tools(producer, tmp_path, data)


# ─── k0fcq: rebuild a GitLab archive from its exact Git objects ─────────────
# GitLab's anti-bot proxy (go-away) serves HTTP 418, its challenge status, to
# some GitHub runners for the apk-tools 3.0.13 archive URL. Eight AMD64 builds
# failed that way on 2026-12-18 (every retry of a blocked runner was a 418;
# every passing runner got 200 first try), while distfiles lacked the tarball
# until 2026-12-19 01:00Z. GitLab builds that archive as
# ``git archive --format=tar --prefix=<project>-<ref>/ <ref> | gzip -n``: on
# 2026-12-19 that pipeline over the v3.0.13 tag fetched from
# gitlab.alpinelinux.org/alpine/apk-tools.git reproduced the recipe's sha512
# (f8eaf545...db754) byte for byte, with GNU gzip and with BusyBox gzip.

APK_TOOLS_REPOSITORY = "https://gitlab.alpinelinux.org/alpine/apk-tools.git"
GIT_ROUTE = {
    "repository": APK_TOOLS_REPOSITORY,
    "ref": "v3.0.13",
    "prefix": "apk-tools-v3.0.13/",
}


def test_the_apk_tools_archive_url_maps_to_its_git_repository_and_prefix(producer):
    assert producer.gitlab_archive_route(APK_TOOLS_GITLAB, APK_TOOLS) == GIT_ROUTE


def test_a_nested_gitlab_namespace_keeps_its_full_path(producer):
    url = "https://gitlab.alpinelinux.org/alpine/infra/abuild/-/archive/3.15.0/abuild-3.15.0.tar.gz"
    assert producer.gitlab_archive_route(url, "abuild-3.15.0.tar.gz") == {
        "repository": "https://gitlab.alpinelinux.org/alpine/infra/abuild.git",
        "ref": "3.15.0",
        "prefix": "abuild-3.15.0/",
    }


@pytest.mark.parametrize(
    "url,filename",
    [
        # Another host, even another GitLab, is never rebuilt.
        ("https://gitlab.example.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
        ("https://gitlab.alpinelinux.org.example.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
        ("http://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
        # The archive name must be <project>-<ref>.tar.gz and the source filename.
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/apk-tools-v3.0.12.tar.gz", "apk-tools-v3.0.12.tar.gz"),
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, "other.tar.gz"),
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/apk-tools-v3.0.13.zip", "apk-tools-v3.0.13.zip"),
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/apk-tools-v3.0.13.tar.bz2", "apk-tools-v3.0.13.tar.bz2"),
        # A ref that git could read as an option or a range is refused.
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/-v3/apk-tools--v3.tar.gz", "apk-tools--v3.tar.gz"),
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3..v4/apk-tools-v3..v4.tar.gz", "apk-tools-v3..v4.tar.gz"),
        # No project namespace, a query, a fragment, a port or credentials.
        ("https://gitlab.alpinelinux.org/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS + "?x=1", APK_TOOLS),
        ("https://gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS + "#x", APK_TOOLS),
        ("https://gitlab.alpinelinux.org:8443/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
        ("https://u@gitlab.alpinelinux.org/alpine/apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
        ("https://gitlab.alpinelinux.org/alpine/../apk-tools/-/archive/v3.0.13/" + APK_TOOLS, APK_TOOLS),
    ],
)
def test_anything_but_an_alpine_gitlab_tar_gz_archive_url_is_not_rebuilt(
    producer, url, filename
):
    assert producer.gitlab_archive_route(url, filename) is None


def _git_route(producer, monkeypatch, outcome):
    """Script reconstruct_gitlab_archive: bytes written, or an exception."""
    calls = []

    def reconstruct(route, target, **git):
        calls.append((route, target, git))
        if isinstance(outcome, BaseException):
            raise outcome
        target.write_bytes(outcome)
        return {
            "url": route["repository"],
            "ref": route["ref"],
            "prefix": route["prefix"],
            "commit": "28ba9a2d54d9f0cb3397b05a727067b7bbc23c0a",
            "status": None,
            "size": len(outcome),
            "sha256": hashlib.sha256(outcome).hexdigest(),
            "transport_retries": [],
        }

    monkeypatch.setattr(producer, "reconstruct_gitlab_archive", reconstruct)
    return calls


def _fetch_apk_tools_with_git(producer, tmp_path, data):
    return producer.fetch_source(
        "apk-tools",
        APK_TOOLS,
        hashlib.sha512(data).hexdigest(),
        tmp_path / "source",
        recipe=_apk_tools_recipe(),
        version="3.0.13-r0",
        git={"work": tmp_path, "env": {}, "log": tmp_path / "git-fetch.log"},
    )


def test_persistent_gitlab_418_is_rebuilt_from_git_and_verified(
    producer, tmp_path, monkeypatch
):
    data = b"apk-tools 3.0.13 release archive"
    _, calls, _ = _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418]})
    rebuilt = _git_route(producer, monkeypatch, data)
    result = _fetch_apk_tools_with_git(producer, tmp_path, data)
    assert calls.count(APK_TOOLS_GITLAB) == producer.SOURCE_FETCH_ATTEMPTS
    assert result["route"] == "gitlab-git-archive"
    assert result["sha512"] == hashlib.sha512(data).hexdigest()
    assert (tmp_path / "source").read_bytes() == data
    assert [route for route, _, _ in rebuilt] == [GIT_ROUTE]
    git = dict(rebuilt[0][2])
    deadline = git.pop("deadline")
    assert git == {"work": tmp_path, "env": {}, "log": tmp_path / "git-fetch.log"}
    # The rebuild gets what is left of this source's budget, not a new one.
    assert deadline == 1000.0 + producer.SOURCE_FETCH_BUDGET_SECONDS
    assert [a["route"] for a in result["attempts"]] == [
        "primary", "edge-fallback", "upstream-fallback", "gitlab-git-archive",
    ]
    assert result["attempts"][-1]["url"] == APK_TOOLS_REPOSITORY
    assert result["attempts"][-1]["commit"] == "28ba9a2d54d9f0cb3397b05a727067b7bbc23c0a"


@pytest.mark.parametrize("status", [418, 429, 503])
def test_every_transient_upstream_failure_falls_through_to_the_git_rebuild(
    producer, tmp_path, monkeypatch, status
):
    data = b"apk-tools 3.0.13 release archive"
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [status]})
    _git_route(producer, monkeypatch, data)
    assert _fetch_apk_tools_with_git(producer, tmp_path, data)["route"] == "gitlab-git-archive"


@pytest.mark.parametrize("status", [400, 401, 403, 410, 451])
def test_a_refusal_on_the_upstream_route_is_never_rebuilt(
    producer, tmp_path, monkeypatch, status
):
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [status]})
    rebuilt = _git_route(producer, monkeypatch, b"never used")
    with pytest.raises(producer.SourceFetchError, match=f"status {status}"):
        _fetch_apk_tools_with_git(producer, tmp_path, b"never served")
    assert rebuilt == []


def test_upstream_bytes_that_arrive_are_used_and_git_is_not_touched(
    producer, tmp_path, monkeypatch
):
    data = b"apk-tools 3.0.13 release archive"
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418, data]})
    rebuilt = _git_route(producer, monkeypatch, b"never used")
    assert _fetch_apk_tools_with_git(producer, tmp_path, data)["route"] == "upstream-fallback"
    assert rebuilt == []


def test_without_a_git_store_the_upstream_failure_stays_final(
    producer, tmp_path, monkeypatch
):
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418]})
    rebuilt = _git_route(producer, monkeypatch, b"never used")
    with pytest.raises(producer.SourceFetchError, match="status 418"):
        _fetch_apk_tools(producer, tmp_path, b"never served")
    assert rebuilt == []


def test_a_non_gitlab_upstream_418_is_never_rebuilt(producer, tmp_path, monkeypatch):
    url = "https://downloads.example.org/apk-tools-v3.0.13.tar.gz"
    recipe = (
        "pkgname=apk-tools\npkgver=3.0.13\n"
        'source="https://downloads.example.org/apk-tools-v$pkgver.tar.gz"\n'
    )
    _upstream(producer, monkeypatch, {url: [418]})
    rebuilt = _git_route(producer, monkeypatch, b"never used")
    with pytest.raises(producer.SourceFetchError, match="status 418"):
        producer.fetch_source(
            "apk-tools", APK_TOOLS, "0" * 128, tmp_path / "source",
            recipe=recipe, version="3.0.13-r0",
            git={"work": tmp_path, "env": {}, "log": tmp_path / "log"},
        )
    assert rebuilt == []


def test_rebuilt_bytes_that_differ_are_an_integrity_failure(
    producer, tmp_path, monkeypatch
):
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418]})
    _git_route(producer, monkeypatch, b"a different compressor's bytes")
    with pytest.raises(producer.SourceFetchError) as failure:
        _fetch_apk_tools_with_git(producer, tmp_path, b"apk-tools 3.0.13 release archive")
    assert failure.value.integrity
    assert str(failure.value).startswith(
        "gitlab-git-archive source SHA512 mismatch against the APKBUILD sha512sums row"
    )
    assert "the rebuild may not reproduce GitLab's archive bytes" in str(failure.value)
    assert producer.failure_error_line(failure.value).startswith("::error::integrity failure")


def test_a_git_network_failure_names_both_routes_as_an_upstream_failure(
    producer, tmp_path, monkeypatch
):
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418]})
    _git_route(
        producer,
        monkeypatch,
        producer.GitFetchError("exact original Git object retrieval failed after 4 attempts"),
    )
    with pytest.raises(producer.SourceFetchError) as failure:
        _fetch_apk_tools_with_git(producer, tmp_path, b"never served")
    message = str(failure.value)
    assert not failure.value.integrity
    assert message.startswith(
        "upstream-fallback source retrieval failed after primary HTTP 404 and "
        "edge HTTP 404; gitlab-git-archive rebuild failed"
    )
    assert message.endswith(
        f"{APK_TOOLS_GITLAB} (status 418, {producer.SOURCE_FETCH_ATTEMPTS} attempts); "
        f"{APK_TOOLS_REPOSITORY} (git network failure))"
    )
    assert failure.value.attempts[-1]["route"] == "gitlab-git-archive"
    assert "after 4 attempts" in failure.value.attempts[-1]["error"]
    line = producer.failure_error_line(failure.value)
    assert "upstream fetch failure, not an integrity failure" in line


def test_a_refused_git_rebuild_is_named_refused(producer, tmp_path, monkeypatch):
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418]})
    _git_route(
        producer,
        monkeypatch,
        producer.InputError("exact original Git object retrieval failed: not our ref"),
    )
    with pytest.raises(producer.SourceFetchError) as failure:
        _fetch_apk_tools_with_git(producer, tmp_path, b"never served")
    assert str(failure.value).endswith(f"{APK_TOOLS_REPOSITORY} (git refused))")
    assert not failure.value.integrity


def test_a_partial_upstream_body_is_set_aside_before_the_rebuild(
    producer, tmp_path, monkeypatch
):
    data = b"apk-tools 3.0.13 release archive"
    _upstream(
        producer,
        monkeypatch,
        {APK_TOOLS_GITLAB: [[b"partial", ConnectionResetError(104, "reset")]]},
    )
    _git_route(producer, monkeypatch, data)
    result = _fetch_apk_tools_with_git(producer, tmp_path, data)
    assert result["route"] == "gitlab-git-archive"
    assert (tmp_path / "source.partial-upstream-fallback").read_bytes() == b"partial"
    assert (tmp_path / "source").read_bytes() == data


GITLAB_GIT_CONFIG = [
    "-c", "http.followRedirects=false",
    "-c", "protocol.allow=never",
    "-c", "protocol.https.allow=always",
]
COMMIT = "28ba9a2d54d9f0cb3397b05a727067b7bbc23c0a"


def _rebuild_pipeline(producer, monkeypatch, *, gzip=(0, b"gzipped tar stream", b"")):
    """Script the rebuild: git_command (the network fetch) and _bounded_step
    (every local step) are recorded; each step's output is scripted."""
    fetches, steps = [], []

    def git_command(repo, args, env, log, *, origin=producer.GIT_ORIGIN, deadline=None):
        fetches.append({"repo": repo, "args": args, "origin": origin, "deadline": deadline})
        return b""

    def bounded_step(command, *, env, deadline, step, stdin=None, output=None,
                     cap=producer.MAX_SOURCE_BYTES):
        steps.append({"command": command, "step": step, "deadline": deadline,
                      "stdin": stdin.read() if stdin is not None else None,
                      "output": output, "cap": cap})
        if step == "init":
            Path(command[-1]).mkdir(exist_ok=True)
            return b""
        if step == "rev-parse":
            return (COMMIT + "\n").encode()
        if step == "archive":
            output.write_bytes(b"tar stream")
            return b""
        code, data, stderr = gzip
        if code != 0:
            raise producer.InputError("gzip of the rebuilt archive failed: " + stderr.decode())
        output.write_bytes(data)
        return b""

    monkeypatch.setattr(producer, "git_command", git_command)
    monkeypatch.setattr(producer, "_bounded_step", bounded_step)
    monkeypatch.setattr(producer, "_now", lambda: 1000.0)
    return fetches, steps


def test_the_rebuild_runs_the_gitlab_archive_pipeline(producer, tmp_path, monkeypatch):
    # The fetch names the GitLab repository and the ref (never GIT_ORIGIN),
    # the archive is of the fetched commit under the prefix, and gzip -c -n
    # compresses it (no name, no timestamp: GitLab's own flags).
    fetches, steps = _rebuild_pipeline(producer, monkeypatch)
    target = tmp_path / "source"
    record = producer.reconstruct_gitlab_archive(
        GIT_ROUTE, target, work=tmp_path, env={}, log=tmp_path / "git-fetch.log",
        deadline=1200.0,
    )
    assert [f["args"] for f in fetches] == [
        [*GITLAB_GIT_CONFIG, "fetch", "--no-tags", "--no-recurse-submodules",
         "--depth=1", APK_TOOLS_REPOSITORY, "v3.0.13"],
    ]
    assert fetches[0]["origin"] == APK_TOOLS_REPOSITORY
    assert fetches[0]["deadline"] == 1200.0
    assert [s["step"] for s in steps] == ["init", "rev-parse", "archive", "gzip"]
    store = Path(steps[0]["command"][-1])
    assert steps[1]["command"] == [
        "git", "-C", str(store), *GITLAB_GIT_CONFIG,
        "rev-parse", "--verify", "FETCH_HEAD^{commit}",
    ]
    assert steps[2]["command"] == [
        "git", "-C", str(store), *GITLAB_GIT_CONFIG,
        "archive", "--format=tar", "--prefix=apk-tools-v3.0.13/", COMMIT,
    ]
    assert steps[3]["command"] == ["gzip", "-c", "-n"]
    assert steps[3]["stdin"] == b"tar stream"
    assert steps[3]["output"] == target
    # Every local step is bounded by the source's own deadline and the
    # archive by the same size cap as a download.
    assert {s["deadline"] for s in steps} == {1200.0}
    assert steps[2]["cap"] == producer.MAX_SOURCE_BYTES
    assert target.read_bytes() == b"gzipped tar stream"
    assert record["url"] == APK_TOOLS_REPOSITORY and record["commit"] == COMMIT
    assert record["sha256"] == hashlib.sha256(b"gzipped tar stream").hexdigest()
    # The per-source Git store is gone; only the rebuilt archive remains.
    assert not store.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]


def test_the_download_cap_is_the_shared_source_cap(producer):
    assert producer.MAX_SOURCE_BYTES == 512 * 1024**2


def test_a_failed_gzip_is_refused_and_the_store_removed(producer, tmp_path, monkeypatch):
    _, steps = _rebuild_pipeline(producer, monkeypatch, gzip=(1, b"", b"gzip: write error"))
    with pytest.raises(producer.InputError, match="gzip: write error"):
        producer.reconstruct_gitlab_archive(
            GIT_ROUTE, tmp_path / "source", work=tmp_path, env={}, log=tmp_path / "log",
            deadline=1200.0,
        )
    assert not Path(steps[0]["command"][-1]).exists()


def test_a_failed_fetch_removes_the_store(producer, tmp_path, monkeypatch):
    _, steps = _rebuild_pipeline(producer, monkeypatch)

    def git_command(repo, args, env, log, *, origin=producer.GIT_ORIGIN, deadline=None):
        raise producer.GitFetchError("exact original Git object retrieval failed after 4 attempts")

    monkeypatch.setattr(producer, "git_command", git_command)
    with pytest.raises(producer.GitFetchError):
        producer.reconstruct_gitlab_archive(
            GIT_ROUTE, tmp_path / "source", work=tmp_path, env={}, log=tmp_path / "log",
            deadline=1200.0,
        )
    assert not Path(steps[0]["command"][-1]).exists()
    assert list(tmp_path.glob("gitlab-archive-*")) == []


def test_no_rebuild_starts_when_the_source_budget_is_spent(producer, tmp_path, monkeypatch):
    fetches, steps = _rebuild_pipeline(producer, monkeypatch)
    with pytest.raises(producer.RebuildStepError) as failure:
        producer.reconstruct_gitlab_archive(
            GIT_ROUTE, tmp_path / "source", work=tmp_path, env={}, log=tmp_path / "log",
            deadline=1000.0 + producer.SOURCE_MIN_REQUEST_SECONDS - 1,
        )
    assert failure.value.outcome == "budget spent"
    assert fetches == [] and steps == []


def _real_now(producer, monkeypatch):
    import time as real_time

    monkeypatch.setattr(producer, "_now", real_time.monotonic)
    return real_time.monotonic()


def test_a_local_step_over_the_size_cap_is_stopped(producer, tmp_path, monkeypatch):
    now = _real_now(producer, monkeypatch)
    output = tmp_path / "archive.tar"
    with pytest.raises(producer.RebuildStepError) as failure:
        producer._bounded_step(
            ["sh", "-c", "head -c 5000 /dev/zero"], env=None, deadline=now + 30,
            step="archive", output=output, cap=1000,
        )
    assert failure.value.outcome == "archive over the size cap"
    assert output.stat().st_size <= 1000


def test_a_local_step_past_the_deadline_is_killed(producer, tmp_path, monkeypatch):
    import time as real_time

    now = _real_now(producer, monkeypatch)
    with pytest.raises(producer.RebuildStepError) as failure:
        producer._bounded_step(
            ["sleep", "30"], env=None, deadline=now + 0.5, step="archive",
        )
    assert failure.value.outcome == "local step timed out"
    assert real_time.monotonic() - now < 10


def test_a_local_step_returns_its_output_and_names_a_failure(producer, tmp_path, monkeypatch):
    now = _real_now(producer, monkeypatch)
    assert producer._bounded_step(
        ["sh", "-c", "printf abc"], env=None, deadline=now + 30, step="rev-parse"
    ) == b"abc"
    with pytest.raises(producer.InputError, match="boom") as failure:
        producer._bounded_step(
            ["sh", "-c", "echo boom >&2; exit 3"], env=None, deadline=now + 30,
            step="rev-parse",
        )
    assert not isinstance(failure.value, producer.RebuildStepError)


@pytest.mark.parametrize(
    "outcome", ["local step timed out", "archive over the size cap", "budget spent"]
)
def test_a_local_rebuild_failure_has_its_own_label(producer, tmp_path, monkeypatch, outcome):
    _upstream(producer, monkeypatch, {APK_TOOLS_GITLAB: [418]})
    _git_route(producer, monkeypatch, producer.RebuildStepError("archive: x", outcome))
    with pytest.raises(producer.SourceFetchError) as failure:
        _fetch_apk_tools_with_git(producer, tmp_path, b"never served")
    assert str(failure.value).endswith(f"{APK_TOOLS_REPOSITORY} (git {outcome}))")
    assert not failure.value.integrity


def test_git_command_never_runs_past_the_given_deadline(producer, tmp_path, monkeypatch):
    import subprocess

    clock = _Clock()
    timeouts = []

    def run(command, **kwargs):
        timeouts.append(kwargs["timeout"])
        clock.now += kwargs["timeout"]
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(producer.subprocess, "run", run)
    monkeypatch.setattr(producer, "_now", lambda: clock.now)
    monkeypatch.setattr("time.sleep", clock.sleep)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    start = clock.now
    with pytest.raises(producer.GitFetchError):
        producer.git_command(tmp_path, ["fetch"], {}, tmp_path / "log", deadline=start + 50)
    assert clock.now - start <= 50 + 1e-6
    assert timeouts[0] <= 50


def test_git_network_failure_names_the_repository_it_fetched(
    producer, tmp_path, monkeypatch
):
    clock, _ = _git(producer, monkeypatch, [(128, b"", PROMISOR_FAILURE)])
    with pytest.raises(producer.GitFetchError) as failure:
        producer.git_command(
            tmp_path, ["fetch"], {}, tmp_path / "log", origin=APK_TOOLS_REPOSITORY
        )
    assert "(origin " + APK_TOOLS_REPOSITORY + ")" in str(failure.value)
    assert producer.GIT_ORIGIN not in str(failure.value)


# A tagged commit with fixed identities and dates, so its Git ids and its
# GitLab-style archive bytes are the same on every machine. The digest was
# measured with GNU gzip 1.14 and with BusyBox 1.37 gzip (identical output),
# the two gzip builds a developer machine and the Alpine builder carry.
_FIXED_REPO_ENV = {
    "GIT_AUTHOR_NAME": "ECM test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_AUTHOR_DATE": "2026-12-19T00:00:00Z",
    "GIT_COMMITTER_NAME": "ECM test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_DATE": "2026-12-19T00:00:00Z",
}
FIXED_COMMIT = "a3796142942ba64f0d460426d30a4565409eff76"
FIXED_ARCHIVE_SHA512 = (
    "20b3f417c343ef6eb66d726009818e6d5b6d45478b90b1c68b5d2222e3940f9e"
    "7435f4109837ada11b43802191d6be45d7beb6855fedc4cd63b0ef2842750968"
)


@pytest.mark.skipif(
    __import__("shutil").which("git") is None or __import__("shutil").which("gzip") is None,
    reason="needs git and gzip (the Alpine builder and the backend test image have both)",
)
def test_a_real_git_rebuild_is_byte_stable(producer, tmp_path, monkeypatch):
    import os
    import subprocess
    import time as real_time

    # The fixture is served over file://; production allows https only.
    monkeypatch.setattr(producer, "GITLAB_GIT_PROTOCOL", "file")

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C",
        "TZ": "UTC",
    }
    upstream = tmp_path / "apk-tools"
    (upstream / "src").mkdir(parents=True)
    (upstream / "README.md").write_text("apk-tools fixture\n")
    (upstream / "src" / "apk.c").write_text("int main(void) { return 0; }\n")
    for args in [
        ["init", "-q", "-b", "master"],
        ["add", "."],
        ["commit", "-q", "-m", "fixture"],
        ["tag", "-a", "v3.0.13", "-m", "v3.0.13"],
    ]:
        subprocess.run(
            ["git", "-C", str(upstream), *args],
            check=True, capture_output=True, env={**env, **_FIXED_REPO_ENV},
        )
    work = tmp_path / "work"
    work.mkdir()
    record = producer.reconstruct_gitlab_archive(
        {**GIT_ROUTE, "repository": upstream.as_uri()},
        work / "source",
        work=work,
        env=env,
        log=work / "git-fetch.log",
        deadline=real_time.monotonic() + 60,
    )
    assert sorted(p.name for p in work.iterdir()) == ["git-fetch.log", "source"]
    data = (work / "source").read_bytes()
    assert record["commit"] == FIXED_COMMIT
    assert hashlib.sha512(data).hexdigest() == FIXED_ARCHIVE_SHA512
    import gzip
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as archive:
        assert sorted(archive.getnames()) == [
            "apk-tools-v3.0.13", "apk-tools-v3.0.13/README.md",
            "apk-tools-v3.0.13/src", "apk-tools-v3.0.13/src/apk.c",
        ]
    assert data[:10] == bytes.fromhex("1f8b0800000000000003")


@pytest.mark.skipif(
    __import__("shutil").which("git") is None,
    reason="needs git (the Alpine builder and the backend test image have it)",
)
def test_real_git_refuses_a_non_https_repository(producer, tmp_path):
    # protocol.allow=never plus protocol.https.allow=always: git itself
    # refuses a file:// remote before any transfer.
    import os
    import subprocess
    import time as real_time

    upstream = tmp_path / "apk-tools"
    upstream.mkdir()
    subprocess.run(["git", "init", "-q", str(upstream)], check=True, capture_output=True)
    work = tmp_path / "work"
    work.mkdir()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
           "GIT_CONFIG_NOSYSTEM": "1"}
    with pytest.raises(producer.InputError) as failure:
        producer.reconstruct_gitlab_archive(
            {**GIT_ROUTE, "repository": upstream.as_uri()}, work / "source",
            work=work, env=env, log=work / "log", deadline=real_time.monotonic() + 60,
        )
    assert not isinstance(failure.value, producer.GitFetchError)
    assert "transport 'file' not allowed" in str(failure.value)
    assert list(work.glob("gitlab-archive-*")) == []
