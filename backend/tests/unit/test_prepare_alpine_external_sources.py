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
    # file name under any other recorded digest fails with no second fetch.
    calls = []

    def download(url, path):
        calls.append(url)
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError, match="no authorized alternate route"):
        producer.fetch_source(
            "dbus", "dbus-1.16.6.tar.xz", "b" * 128, tmp_path / "source"
        )
    assert calls == [producer.DISTFILES + "dbus-1.16.6.tar.xz"]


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


def test_current_apk_tools_route_is_alpine_edge_distfiles_not_a_version_substitution(producer):
    # The URL is Alpine's own edge distfiles copy (the gitlab source= URL
    # answers GitHub runners with HTTP 418) and the digest is the aports
    # 3.24-stable 73569f2a (main/apk-tools 3.0.12-r0) sha512sums row. The
    # superseded 3.0.11 route is gone: no allowlist entry outlives the
    # package version it was granted for.
    route = producer.UPSTREAM_ROUTES[("apk-tools", "apk-tools-v3.0.12.tar.gz")]
    assert route == {
        "sha512": "76b385d2cc5a87bfb9f8774e963b707936a8866bc056f9e4df4c933c388bee63fef0cf4bdf67eeeb57dfe0328dfd11e547054e2e9866ff8f4b3c8b176a50454c",
        "url": "https://distfiles.alpinelinux.org/distfiles/edge/apk-tools-v3.0.12.tar.gz",
    }
    assert [key for key in producer.UPSTREAM_ROUTES if key[0] == "apk-tools"] == [
        ("apk-tools", "apk-tools-v3.0.12.tar.gz")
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


def test_current_sqlite_routes_are_alpine_edge_distfiles_not_a_version_substitution(producer):
    # Alpine distfiles v3.24 lacks 3.54.1 and edge carries it, so each URL is
    # Alpine's own edge distfiles copy and each digest is the aports
    # 3.24-stable ba70cf54 sha512sums row.
    assert producer.UPSTREAM_ROUTES[("sqlite", "sqlite-autoconf-3540100.tar.gz")] == {
        "sha512": "3df4348f54f5cd0554eec6d91e1d08a70535b7b78f497b2c6f24910b5087f6ef70483c9e35fa388bd8f38483cb8d1cb84e98ccdd58b9f525a10e0cf48c8c6742",
        "url": "https://distfiles.alpinelinux.org/distfiles/edge/sqlite-autoconf-3540100.tar.gz",
    }
    assert producer.UPSTREAM_ROUTES[("sqlite", "sqlite-src-3540100.zip")] == {
        "sha512": "1c728b93da228d2c135096a5896728934d7d3eda4bdaa2dd05bb02812691ed56c8a4a9181b3b00215f5849d5cd8a191a7cbbc132f11b1fa2ebb6f8abaa92c677",
        "url": "https://distfiles.alpinelinux.org/distfiles/edge/sqlite-src-3540100.zip",
    }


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
    # which source broke (0190/0191 logged only "HTTP Error 404").
    def download(url, path):
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError) as failure:
        producer.fetch_source(
            "unknown", "source-1.0.tar.gz", "a" * 128, tmp_path / "source"
        )
    message = str(failure.value)
    assert message.startswith("source retrieval failed; no authorized alternate route")
    assert "origin unknown" in message and "source source-1.0.tar.gz" in message
    assert producer.DISTFILES + "source-1.0.tar.gz" in message
    assert "status 404" in message


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_http_failure_without_exact_authorized_route_has_no_fallback(
    producer, tmp_path, monkeypatch, status
):
    calls = []

    def download(url, path):
        calls.append(url)
        raise HTTPError(url, status, "recorded failure", {}, None)

    monkeypatch.setattr(producer, "download_url", download)
    with pytest.raises(producer.SourceFetchError):
        producer.fetch_source(
            "unknown", "source.tar.gz", "a" * 128, tmp_path / "source"
        )
    assert len(calls) == 1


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
