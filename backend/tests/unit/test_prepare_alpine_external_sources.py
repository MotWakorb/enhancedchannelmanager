"""Source acquisition cannot replace exact signed subjects or bypass bad bytes."""

import hashlib
import importlib.util
import json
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


def test_current_krb5_route_is_exact_official_original_source_not_a_version_substitution(producer):
    route = producer.UPSTREAM_ROUTES[("krb5", "krb5-1.22.3.tar.gz")]
    assert route == {
        "sha512": "0276d83dee90e76d50a506d22901e658212094c1191fc09b8510273b4bfc56195ab1dd1c80b5fd8288b4aa9323c62f0b60ab3f6227ea113b4712bc54cb144abb",
        "url": "https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.3.tar.gz",
    }


def test_current_krb5_1_22_4_route_is_the_recipe_declared_release_not_a_version_substitution(producer):
    # Alpine distfiles v3.24 and edge lack 1.22.4, so the URL is the APKBUILD
    # source= URL and the digest is the aports 3.24-stable main/krb5
    # 1.22.4-r0 sha512sums row. The krb5 routes are exactly these two.
    route = producer.UPSTREAM_ROUTES[("krb5", "krb5-1.22.4.tar.gz")]
    assert route == {
        "sha512": "969021454c4bf0c0498dfe39741df95162df00245bffb60e48686f3ff49df63456639071b61e87fa8880aff706d63f21826cd71e51070b885152e985afce00e5",
        "url": "https://web.mit.edu/kerberos/dist/krb5/1.22/krb5-1.22.4.tar.gz",
    }
    assert [key for key in producer.UPSTREAM_ROUTES if key[0] == "krb5"] == [
        ("krb5", "krb5-1.22.3.tar.gz"),
        ("krb5", "krb5-1.22.4.tar.gz"),
    ]


def test_krb5_1_22_4_route_is_not_taken_for_a_different_recipe_digest(
    producer, tmp_path, monkeypatch
):
    # The route is bound to the recipe's sha512sums row: a 404 for the same
    # file name under any other recorded digest never contacts the pinned
    # URL. Only the checksum-bound edge distfiles fallback is tried.
    calls = []

    def download(url, path):
        calls.append(url)
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError):
        producer.fetch_source(
            "krb5", "krb5-1.22.4.tar.gz", "b" * 128, tmp_path / "source"
        )
    assert calls == [
        producer.DISTFILES + "krb5-1.22.4.tar.gz",
        producer.EDGE_DISTFILES + "krb5-1.22.4.tar.gz",
    ]


def test_current_dbus_route_is_the_recipe_declared_release_not_a_version_substitution(producer):
    # Alpine distfiles v3.24 lacks 1.16.6, so the URL is the APKBUILD source=
    # URL and the digest is the aports 3.24-stable main/dbus 1.16.6-r0
    # sha512sums row. Exactly one dbus route: no allowlist entry outlives the
    # package version it was granted for.
    route = producer.UPSTREAM_ROUTES[("dbus", "dbus-1.16.6.tar.xz")]
    assert route == {
        "sha512": "9cba4fa22f58736e2c783b1a7b67f0515ebc2d63fab10ce11a324d5843553a9e6a19022de91e4714754377abb12be7d2c101e35a1564f964fa0e23f51e18e48c",
        "url": "https://dbus.freedesktop.org/releases/dbus/dbus-1.16.6.tar.xz",
    }
    assert [key for key in producer.UPSTREAM_ROUTES if key[0] == "dbus"] == [
        ("dbus", "dbus-1.16.6.tar.xz")
    ]


def test_dbus_route_is_not_taken_for_a_different_recipe_digest(
    producer, tmp_path, monkeypatch
):
    # The route is bound to the recipe's sha512sums row: a 404 for the same
    # file name under any other recorded digest never contacts the pinned
    # URL. Only the checksum-bound edge distfiles fallback is tried.
    calls = []

    def download(url, path):
        calls.append(url)
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError):
        producer.fetch_source(
            "dbus", "dbus-1.16.6.tar.xz", "b" * 128, tmp_path / "source"
        )
    assert calls == [
        producer.DISTFILES + "dbus-1.16.6.tar.xz",
        producer.EDGE_DISTFILES + "dbus-1.16.6.tar.xz",
    ]


def test_current_libffi_route_is_the_recipe_declared_release_not_a_version_substitution(producer):
    # Alpine distfiles v3.24 and edge lack 3.8.3, so the URL is the APKBUILD
    # source= URL and the digest is the aports 3.24-stable 45a0d26f
    # sha512sums row. The superseded 3.8.2 route is gone: no allowlist entry
    # outlives the package version it was granted for.
    route = producer.UPSTREAM_ROUTES[("libffi", "libffi-3.8.3.tar.gz")]
    assert route == {
        "sha512": "893b89cb647e2b7384fd75261513124b594637e7c9e228e9797cb9dda70f35516b8797e7240ab4d4c27c9dc64243b76bcf2287f34174572a8a9d738f1f4f0cc4",
        "url": "https://github.com/libffi/libffi/releases/download/v3.8.3/libffi-3.8.3.tar.gz",
    }
    assert [key for key in producer.UPSTREAM_ROUTES if key[0] == "libffi"] == [
        ("libffi", "libffi-3.8.3.tar.gz")
    ]


def test_current_openssl_route_is_the_recipe_declared_release_not_a_version_substitution(producer):
    # No Alpine distfiles branch (edge, v3.15-v3.25) carries 3.5.10, so the
    # URL is the APKBUILD source= URL and the digest is the aports cfb6d670
    # sha512sums row.
    route = producer.UPSTREAM_ROUTES[("openssl", "openssl-3.5.10.tar.gz")]
    assert route == {
        "sha512": "49493c3a39e46275140dba404d6f0130a5c9a55523284ac2982954fb4797eeb04ae5bccd01efc86f97444cff2416b3a1f684a664be8d7ca098455d9a741987dd",
        "url": "https://github.com/openssl/openssl/releases/download/openssl-3.5.10/openssl-3.5.10.tar.gz",
    }


def test_current_xz_route_is_the_recipe_declared_archive_not_a_version_substitution(producer):
    # No Alpine distfiles branch (edge, v3.15-v3.25) carries 5.8.5, so the
    # URL is the APKBUILD source= URL and the digest is the aports 5504df8c
    # sha512sums row.
    route = producer.UPSTREAM_ROUTES[("xz", "xz-5.8.5.tar.gz")]
    assert route == {
        "sha512": "7b1f6439cf69fac45cc5a70e038a6794eb0cbcbe00717e33da93ba20d01d01339d237dd3a8a6d683ffe111566a4d3d977ba2099ca4c76e7e861651b860252481",
        "url": "https://github.com/tukaani-project/xz/archive/refs/tags/v5.8.5/xz-5.8.5.tar.gz",
    }


def test_current_libseccomp_route_is_the_recipe_declared_release_not_a_version_substitution(producer):
    # Alpine distfiles v3.24 and edge carry only 2.6.0 and 2.6.1, so the URL
    # is the APKBUILD source= URL and the digest is the aports a5e691a7
    # sha512sums row.
    route = producer.UPSTREAM_ROUTES[("libseccomp", "libseccomp-2.6.2.tar.gz")]
    assert route == {
        "sha512": "fffad60003ba2e098d0a3e7df6bf194eaf38fd597b0711c02c9c52e5263f680a1effbc34e11d9b200691b60784e911fc08c21f0b478f964cc185e8a1c86f9bd8",
        "url": "https://github.com/seccomp/libseccomp/releases/download/v2.6.2/libseccomp-2.6.2.tar.gz",
    }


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

    def download(url, path):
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
    def download(url, path):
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


@pytest.mark.parametrize("status", [401, 403, 410, 418, 429, 500, 503])
def test_non404_http_failure_has_no_fallback(producer, tmp_path, monkeypatch, status):
    # Only a recorded 404 ("not mirrored yet") selects an alternate. 410 is
    # deliberately excluded: the distfiles host has never been seen to send
    # it, and every other status may be an outage, a block or an auth change.
    calls = []

    def download(url, path):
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


def test_primary_transport_failure_has_no_fallback(producer, tmp_path, monkeypatch):
    from urllib.error import URLError

    calls = []

    def download(url, path):
        calls.append(url)
        raise URLError(OSError(113, "No route to host"))

    monkeypatch.setattr(producer, "download_url", download)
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

    def download(url, path):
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

    def download(url, path):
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


@pytest.mark.parametrize("kind", ["reset", "http-503"])
def test_exhausted_retries_are_all_recorded_on_the_final_failure(
    producer, tmp_path, monkeypatch, kind
):
    # Review of 2297b8bf: retry history used to reach only a successful
    # receipt, so an exhausted run looked like one failed attempt.
    primary = producer.DISTFILES + "source.tar.gz"
    errors = _three_failures(kind, primary)
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        raise errors[len(calls) - 1]

    monkeypatch.setattr(producer, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "component", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert calls == [primary] * 3
    [entry] = failure.value.attempts
    assert entry["url"] == primary
    assert [r["attempt"] for r in entry["transport_retries"]] == [1, 2]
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


@pytest.mark.parametrize("status", [403, 503])
def test_edge_non404_does_not_reach_the_upstream_fallback(
    producer, tmp_path, monkeypatch, status
):
    name, primary, edge, calls = _krb5_fetch(
        producer, monkeypatch, {KRB5_URL: b"x"}
    )
    monkeypatch.setattr(
        producer,
        "download_url",
        _serving(calls, {primary: 404, edge: status, KRB5_URL: b"x"}),
    )
    with pytest.raises(producer.SourceFetchError, match="edge-fallback"):
        producer.fetch_source(
            "krb5",
            name,
            "a" * 128,
            tmp_path / "s",
            recipe=_apkbuild("krb5-1.22.4-r0"),
            version="1.22.4-r0",
        )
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
    def download(url, path):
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
