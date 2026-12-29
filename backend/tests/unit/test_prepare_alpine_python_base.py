"""Acquiring public base evidence must retain exact digests and scoped trust."""

import base64
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def producer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "prepare_alpine_python_base", ROOT / "scripts/prepare_alpine_python_base.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    # Socket-layer guard: fixture handlers below subclass and override these,
    # so only a request that would really leave the machine fails here.
    import urllib.request

    for handler, method in [
        (urllib.request.HTTPSHandler, "https_open"),
        (urllib.request.HTTPHandler, "http_open"),
    ]:
        monkeypatch.setattr(
            handler, method, lambda *_a: pytest.fail("real network in unit test")
        )


def test_release_fingerprint_is_checked_independently_of_success_status(
    producer, tmp_path, monkeypatch
):
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        if "--show-keys" in args:
            return SimpleNamespace(
                returncode=0,
                stdout="pub:::::::::\nfpr:::::::::" + producer.RELEASE_KEY + ":\n",
                stderr="",
            )
        if "--import" in args:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="[GNUPG:] VALIDSIG "
            + producer.RELEASE_KEY
            + " 2026-10-25 1792955973 0 4 0 1 10 00 "
            + producer.RELEASE_KEY
            + "\n",
            stderr="",
        )

    monkeypatch.setattr(producer.subprocess, "run", run)
    fixture = json.loads(
        gzip.decompress(
            (
                ROOT / "backend/tests/fixtures/alpine/python-base-oci-metadata.json.gz"
            ).read_bytes()
        )
    )
    for name in [
        "source/Python-3.12.16.tar.xz.asc",
        "source/python-release-manager.asc",
    ]:
        p = tmp_path / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(base64.b64decode(fixture["files"][name]))
    result = producer.verify_release(tmp_path / "source", tmp_path / "gpg")
    assert result["fingerprint"] == producer.RELEASE_KEY and len(commands) == 3
    assert all("--no-auto-key-retrieve" in c and "--homedir" in c for c in commands)


@pytest.mark.parametrize(
    "mutation",
    ["wrong-key", "nonzero", "bad-status", "missing-validsig", "duplicate-validsig"],
)
def test_successful_gpg_process_is_not_enough_to_authenticate_the_release(
    producer, tmp_path, monkeypatch, mutation
):
    fixture = json.loads(
        gzip.decompress(
            (
                ROOT / "backend/tests/fixtures/alpine/python-base-oci-metadata.json.gz"
            ).read_bytes()
        )
    )
    for name in [
        "source/Python-3.12.16.tar.xz.asc",
        "source/python-release-manager.asc",
    ]:
        p = tmp_path / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(base64.b64decode(fixture["files"][name]))

    def run(args, **kwargs):
        if "--show-keys" in args:
            key = "0" * 40 if mutation == "wrong-key" else producer.RELEASE_KEY
            return SimpleNamespace(
                returncode=0,
                stdout="pub:::::::::\nfpr:::::::::" + key + ":\n",
                stderr="",
            )
        if "--import" in args:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        text = (
            "[GNUPG:] VALIDSIG "
            + producer.RELEASE_KEY
            + " 2026-10-25 1792955973 0 4 0 1 10 00 "
            + producer.RELEASE_KEY
            + "\n"
        )
        if mutation == "bad-status":
            text += "[GNUPG:] BADSIG test\n"
        elif mutation == "missing-validsig":
            text = "[GNUPG:] GOODSIG label-only\n"
        elif mutation == "duplicate-validsig":
            text *= 2
        return SimpleNamespace(
            returncode=1 if mutation == "nonzero" else 0, stdout=text, stderr=""
        )

    monkeypatch.setattr(producer.subprocess, "run", run)
    with pytest.raises(producer.InputError):
        producer.verify_release(tmp_path / "source", tmp_path / "gpg")


def test_digest_failure_retains_failed_download_and_has_no_fallback(
    producer, tmp_path, monkeypatch
):
    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            if getattr(self, "done", False):
                return b""
            self.done = True
            return b"incorrect original bytes"

    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        return Response()

    monkeypatch.setattr(producer, "safe_urlopen", urlopen)
    target = tmp_path / "download"
    with pytest.raises(producer.InputError, match="hash"):
        producer.fetch("https://official.example/source", target, "0" * 64)
    assert len(calls) == 1 and target.read_bytes() == b"incorrect original bytes"


def test_bearer_token_is_used_only_in_request_not_public_receipt(
    producer, tmp_path, monkeypatch
):
    data = b"original blob"

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            if getattr(self, "done", False):
                return b""
            self.done = True
            return data

    requests = []

    def urlopen(request, **kwargs):
        requests.append(request)
        return Response()

    monkeypatch.setattr(producer, "safe_urlopen", urlopen)
    result = producer.fetch(
        "https://registry.example/blob",
        tmp_path / "blob",
        hashlib.sha256(data).hexdigest(),
        headers={"Authorization": "Bearer secret-fixture"},
    )
    assert requests[0].get_header("Authorization") == "Bearer secret-fixture"
    assert "secret-fixture" not in json.dumps(result)


class _Body:
    """A urlopen-style response whose read() may raise after some bytes."""

    status = 200

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size):
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk


def test_transient_transport_error_retries_from_an_empty_file(
    producer, tmp_path, monkeypatch
):
    # enhancedchannelmanager-3t6n3: prepare_alpine_rust_sources fetches ~546
    # crates through this function, which previously had no retry at all.
    from urllib.error import URLError

    data = b"original crate bytes"
    target = tmp_path / "crate"
    calls, waits = [], []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise URLError(OSError(101, "Network unreachable"))
        if len(calls) == 2:
            # Partial bytes then an abrupt reset: the next attempt must not
            # append to or resume from these bytes.
            return _Body([b"partial-", ConnectionResetError("reset mid-body")])
        return _Body([data])

    monkeypatch.setattr(producer, "safe_urlopen", urlopen)
    monkeypatch.setattr("time.sleep", waits.append)
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.0)
    result = producer.fetch(
        "https://static.crates.io/crates/x/x-1.0.0.crate",
        target,
        hashlib.sha256(data).hexdigest(),
        size=len(data),
    )
    assert len(calls) == 3 and waits == [1, 2]
    assert target.read_bytes() == data
    assert result["size"] == len(data)


def test_truncated_body_failing_the_hash_is_not_retried(
    producer, tmp_path, monkeypatch
):
    data = b"original crate bytes"
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        return _Body([data[:-4]])

    monkeypatch.setattr(producer, "safe_urlopen", urlopen)
    monkeypatch.setattr(
        "time.sleep", lambda *_a: pytest.fail("hash mismatch was retried")
    )
    target = tmp_path / "crate"
    with pytest.raises(producer.InputError, match="hash"):
        producer.fetch(
            "https://static.crates.io/crates/x/x-1.0.0.crate",
            target,
            hashlib.sha256(data).hexdigest(),
            size=len(data),
        )
    assert len(calls) == 1 and target.read_bytes() == data[:-4]


def test_fatal_http_status_is_not_retried(producer, tmp_path, monkeypatch):
    from urllib.error import HTTPError

    calls = []

    def urlopen(request, **kwargs):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 400, "Bad Request", {}, None)

    monkeypatch.setattr(producer, "safe_urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda *_a: pytest.fail("HTTP 400 retried"))
    with pytest.raises(HTTPError):
        producer.fetch("https://registry.example/blob", tmp_path / "b", "0" * 64)
    assert len(calls) == 1


# --- enhancedchannelmanager-wjeo2: registry Authorization and redirects -----


def _fake_https(routes, seen):
    """HTTP(S) handlers that serve canned responses and records each request.

    It replaces only the socket layer. urllib's real HTTPErrorProcessor and
    the module's real redirect handler still process every 3xx.
    """
    import email.message
    import io
    import urllib.request
    import urllib.response

    def serve(req):
        seen.append(
            {
                "url": req.full_url,
                "authorization": req.get_header("Authorization"),
                "accept": req.get_header("Accept"),
            }
        )
        status, headers, body = routes[req.full_url]
        message = email.message.Message()
        for key, value in headers.items():
            message[key] = value
        response = urllib.response.addinfourl(
            io.BytesIO(body), message, req.full_url, status
        )
        response.msg = "fixture"
        return response

    # Both replace urllib's real socket handlers, so no request can leave.
    class FakeHTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return serve(req)

    class FakeHTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return serve(req)

    return FakeHTTPS(), FakeHTTP()


@pytest.fixture
def no_proxy(monkeypatch):
    for name in ["https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"]:
        monkeypatch.delenv(name, raising=False)


def _redirect_fetch(producer, monkeypatch, tmp_path, location, *later):
    """Fetch through start -> location -> *later; the last hop serves bytes."""
    import urllib.request

    data = b"original registry blob"
    start = "https://registry-1.docker.io/v2/library/python/blobs/sha256:" + "a" * 64
    hops = [start, location, *later]
    routes = {
        hop: (307, {"Location": following}, b"")
        for hop, following in zip(hops, hops[1:])
    }
    routes[hops[-1]] = (200, {"Content-Length": str(len(data))}, data)
    seen = []
    real = urllib.request.build_opener
    monkeypatch.setattr(
        producer,
        "build_opener",
        lambda *handlers: real(*_fake_https(routes, seen), *handlers),
    )
    result = producer.fetch(
        start,
        tmp_path / "blob",
        hashlib.sha256(data).hexdigest(),
        headers={"Authorization": "Bearer secret-fixture", "Accept": "x/y"},
        size=len(data),
    )
    assert (tmp_path / "blob").read_bytes() == data
    assert "secret-fixture" not in json.dumps(result)
    return seen


def test_cross_host_blob_redirect_never_forwards_registry_authorization(
    producer, tmp_path, monkeypatch, no_proxy
):
    signed = (
        "https://production.cloudflare.docker.com/registry-v2/docker/registry/v2/"
        "blobs/sha256/aa/blob/data?X-Amz-Signature=fixture&X-Amz-Expires=1200"
    )
    seen = _redirect_fetch(producer, monkeypatch, tmp_path, signed)
    assert [hop["url"] for hop in seen] == [seen[0]["url"], signed]
    assert seen[0]["authorization"] == "Bearer secret-fixture"
    assert seen[1]["authorization"] is None
    # Non-credential headers still follow the redirect.
    assert seen[1]["accept"] == "x/y"


@pytest.mark.parametrize(
    "location",
    [
        "https://registry-1.docker.io:8443/v2/library/python/blobs/moved",
        "http://registry-1.docker.io/v2/library/python/blobs/moved",
        "https://evil.registry-1.docker.io/v2/library/python/blobs/moved",
    ],
    ids=["other-port", "other-scheme", "subdomain"],
)
def test_other_origin_redirect_variants_drop_authorization(
    producer, tmp_path, monkeypatch, no_proxy, location
):
    seen = _redirect_fetch(producer, monkeypatch, tmp_path, location)
    assert seen[1]["url"] == location and seen[1]["authorization"] is None


def test_authorization_is_never_restored_on_a_later_hop_back_to_the_registry(
    producer, tmp_path, monkeypatch, no_proxy
):
    # registry -> CDN -> registry: once the token is dropped for the CDN hop,
    # returning to the original origin must not bring it back.
    cdn = "https://production.cloudflare.docker.com/registry-v2/blob?X-Amz-Signature=f"
    back = "https://registry-1.docker.io/v2/library/python/blobs/after-cdn"
    seen = _redirect_fetch(producer, monkeypatch, tmp_path, cdn, back)
    assert [hop["url"] for hop in seen][1:] == [cdn, back]
    assert seen[0]["authorization"] == "Bearer secret-fixture"
    assert seen[1]["authorization"] is None
    assert seen[2]["authorization"] is None


def test_same_origin_redirect_keeps_registry_authorization(
    producer, tmp_path, monkeypatch, no_proxy
):
    # Same scheme, host and port is the same trust boundary as the original
    # request (the registry itself), so the bearer token is kept.
    moved = "https://registry-1.docker.io/v2/library/python/blobs/moved"
    seen = _redirect_fetch(producer, monkeypatch, tmp_path, moved)
    assert seen[1]["url"] == moved
    assert seen[1]["authorization"] == "Bearer secret-fixture"


def test_production_fetch_path_uses_the_authorization_safe_redirect_handler(
    producer, tmp_path, monkeypatch
):
    handlers = []

    class Opener:
        def open(self, request, timeout):
            raise ConnectionRefusedError("stop after recording the opener")

    def build_opener(*given):
        handlers.extend(given)
        return Opener()

    monkeypatch.setattr(producer, "build_opener", build_opener)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(ConnectionRefusedError):
        producer.fetch("https://registry.example/blob", tmp_path / "b", "0" * 64)
    assert handlers and all(
        isinstance(h, producer.SameOriginAuthorizationRedirect) for h in handlers
    )
