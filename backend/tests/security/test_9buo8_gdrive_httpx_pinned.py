"""The Google Drive adapter runs on httpx through the SSRF chokepoint (bead 9buo8).

Before: the adapter called ``google-api-python-client`` and ``google-auth``,
neither of which ``backend/requirements.txt`` ships, so every Google Drive
operation failed with ``ModuleNotFoundError: No module named 'google'``. Test
Connection said only "Google Drive request failed". The SDK also did its own
DNS after ECM's pre-check, so a resolver could answer differently the second
time.

Now the adapter signs the service account's JWT with ``cryptography`` (already
shipped), trades it for an access token at ``oauth2.googleapis.com`` and calls
Drive v3 on ``www.googleapis.com``, all on httpx with
``security.stream_outbound.SSRFPinnedTransport``: one lookup per request,
every answer checked, a connection to the checked address with the host name
kept for TLS and ``Host:``. Only those two hosts, over https, are reached; a
redirect is a failed request; uploads use resumable sessions in bounded
chunks; failures show fixed text and log no remote text or credential.

The Google endpoints are an in-memory fake at the socket layer
(``tests/_fake_google_drive.py``). That proves the code paths against Google's
documented request shapes, not behaviour against the real service.
"""
from __future__ import annotations

import ast
import json
import socket
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from cloud_storage import get_adapter
from cloud_storage import gdrive_adapter
from tests._fake_google_drive import (  # noqa: F401 -- fake_drive is a fixture
    ACCESS_TOKEN,
    API_HOST,
    CLIENT_EMAIL,
    GOOGLE_IP,
    PRIVATE_KEY_ID,
    TOKEN_HOST,
    FakeDrive,
    fake_drive,
    service_account,
)
from tests._outbound_pin_harness import socket_guard  # noqa: F401 -- fixture

METADATA = "169.254.169.254"
ALLOWED = {TOKEN_HOST, API_HOST}
REFUSED = (
    "The Google Drive endpoint is refused by the outbound address policy; "
    "the ECM log has the reason"
)
UNRESOLVED = (
    "The Google Drive endpoint could not be resolved, so no connection was made; "
    "check the address and DNS"
)


def _texts(provider="Google Drive", missing="folder or file"):
    return {
        "auth": f"{provider} did not accept the credentials; check them on the cloud target",
        "permission": (
            f"{provider} refused access with these credentials; check the account's permissions"
        ),
        "not_found": f"{provider} could not find the {missing}; check the cloud target settings",
        "network": f"ECM could not reach {provider}; check the network and the endpoint",
        "timeout": f"{provider} did not answer in time; try again later",
        "provider": f"{provider} request failed; see the server log for details",
    }


TEXT = _texts()


def _artifact(tmp_path, size=4096, name="ecm-backup-1.zip"):
    path = tmp_path / name
    path.write_bytes(bytes(i % 251 for i in range(size)))
    return path


def _key_fragments():
    """Lines of the private key body: none may reach a log or a result."""
    pem = service_account()["private_key"]
    return [line for line in pem.splitlines() if line and "PRIVATE KEY" not in line][:3]


@pytest.fixture
def no_leaks(caplog):
    """Fail the test if a credential or a remote error text reaches the log."""
    caplog.set_level("DEBUG")
    yield caplog
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for secret in [ACCESS_TOKEN, PRIVATE_KEY_ID, "assertion", "Invalid Credentials",
                   "File not found", "upload_id", *_key_fragments()]:
        assert secret not in logged


# ---------------------------------------------------------------------------
# No SDK
# ---------------------------------------------------------------------------

def test_the_adapter_imports_no_google_sdk():
    tree = ast.parse(Path(gdrive_adapter.__file__).read_text())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert not roots & {"google", "googleapiclient", "httplib2", "oauth2client"}


@pytest.mark.asyncio
async def test_it_works_with_the_google_sdk_unimportable(monkeypatch, fake_drive, tmp_path):
    for name in ("google", "google.auth", "google.oauth2", "googleapiclient"):
        monkeypatch.setitem(sys.modules, name, None)
    drive = fake_drive()

    tested = await drive.adapter().test_connection()
    uploaded = await drive.adapter().upload(_artifact(tmp_path), "ecm-backup-1.zip")

    assert tested.success is True, tested.message
    assert uploaded.success is True, uploaded.error


def test_gdrive_is_a_supported_provider():
    from cloud_storage import SUPPORTED_PROVIDERS

    assert "gdrive" in SUPPORTED_PROVIDERS


# ---------------------------------------------------------------------------
# End to end through the API, the factory and the adapter
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_inline_test_route_connects_through_the_factory(async_client, fake_drive):
    drive = fake_drive(mode=None)

    response = await async_client.post("/api/cloud-targets/test", json={
        "provider_type": "gdrive",
        "credentials": {
            "service_account_json": json.dumps(service_account()), "folder_id": "ROOT",
        },
    })

    assert response.status_code == 200, response.text
    assert response.json()["success"] is True, response.json()
    assert response.json()["message"] == "Connected to folder 'ECM Backups'"
    assert len(drive.token_requests) == 1
    assert ACCESS_TOKEN not in response.text


@pytest.mark.asyncio
async def test_a_saved_target_tests_through_the_factory(async_client, fake_drive, tmp_path):
    from unittest.mock import patch

    from cloud_storage.crypto import reset_key_cache

    drive = fake_drive(mode=None)
    reset_key_cache()
    try:
        with patch("cloud_storage.crypto.KEY_FILE", tmp_path / ".k"), \
             patch("cloud_storage.crypto.CONFIG_DIR", tmp_path), \
             patch("routers.cloud_targets.journal"):
            created = await async_client.post("/api/cloud-targets", json={
                "name": "Drive", "provider_type": "gdrive", "upload_path": "/",
                "credentials": {
                    "service_account_json": json.dumps(service_account()), "folder_id": "ROOT",
                },
            })
            assert created.status_code == 201, created.text
            tested = await async_client.post(f"/api/cloud-targets/{created.json()['id']}/test")
    finally:
        reset_key_cache()

    assert tested.status_code == 200, tested.text
    assert tested.json()["success"] is True, tested.json()
    assert len(drive.token_requests) == 1


# ---------------------------------------------------------------------------
# The token
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_token_is_a_signed_jwt_bearer_grant(fake_drive, no_leaks):
    drive = fake_drive()

    result = await drive.adapter().test_connection()

    assert result.success is True, result.message
    assert len(drive.token_requests) == 1
    assert drive.token_requests[0]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    header, claims = drive.assertions[0]
    assert header == {"alg": "RS256", "typ": "JWT", "kid": PRIVATE_KEY_ID}
    assert claims["iss"] == CLIENT_EMAIL
    assert claims["aud"] == "https://oauth2.googleapis.com/token"
    assert claims["exp"] - claims["iat"] == 3600
    token_request = next(r for r in drive.requests if r.headers["Host"] == TOKEN_HOST)
    assert "Authorization" not in token_request.headers


@pytest.mark.asyncio
async def test_the_signed_jwt_asks_for_the_full_drive_scope(fake_drive):
    """``drive.file`` covers only files the app created or opened, so it cannot
    see a folder or shared drive an operator creates and shares with the
    service account. The scope is the full ``drive`` scope, exactly."""
    drive = fake_drive()

    await drive.adapter().test_connection()

    (_header, claims), = drive.assertions
    assert claims["scope"] == "https://www.googleapis.com/auth/drive"
    assert gdrive_adapter._SCOPE == "https://www.googleapis.com/auth/drive"


@pytest.mark.asyncio
async def test_one_token_serves_every_call_of_an_adapter(fake_drive, tmp_path):
    drive = fake_drive()
    adapter = drive.adapter()

    await adapter.upload(_artifact(tmp_path), "a.zip")
    await adapter.upload(_artifact(tmp_path, name="a.zip.sha256"), "a.zip.sha256")
    await adapter.list_files("")

    assert len(drive.token_requests) == 1


@pytest.mark.asyncio
async def test_an_operator_token_uri_is_never_contacted(fake_drive, tmp_path):
    """The key's ``token_uri`` is ignored: the token host is fixed (was SEC-1, uomwu)."""
    drive = fake_drive()
    adapter = drive.adapter(service_account_json=json.dumps(
        service_account(token_uri=f"http://{METADATA}/computeMetadata/v1/token"),
    ))

    result = await adapter.upload(_artifact(tmp_path), "a.zip")

    assert result.success is True, result.error
    assert set(drive.resolver.lookups) <= ALLOWED
    assert all(r.headers["Host"] in ALLOWED for r in drive.connected)


@pytest.mark.asyncio
@pytest.mark.parametrize("info", [
    {"private_key": None},
    {"private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-key\n-----END PRIVATE KEY-----\n"},
    {"client_email": None},
    {"client_email": 42},
    "ec-key",
], ids=["no-key", "garbage-key", "no-email", "email-not-text", "ec-key"])
async def test_an_unusable_key_is_a_credentials_failure_before_any_socket(
    fake_drive, tmp_path, no_leaks, info,
):
    drive = fake_drive()
    if info == "ec-key":
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        sa = service_account(private_key=pem)
    else:
        sa = {k: v for k, v in service_account(**info).items() if v is not None}
    adapter = drive.adapter(service_account_json=json.dumps(sa))

    uploaded = await adapter.upload(_artifact(tmp_path), "a.zip")
    tested = await adapter.test_connection()

    assert uploaded.error == TEXT["auth"]
    assert tested.message == TEXT["auth"]
    assert drive.connected == []


@pytest.mark.asyncio
async def test_a_refused_grant_is_a_credentials_failure(fake_drive, no_leaks):
    drive = fake_drive()
    drive.overrides["token"] = lambda r: httpx.Response(
        400, json={"error": "invalid_grant", "error_description": "Invalid JWT Signature."},
    )

    result = await drive.adapter().test_connection()

    assert result.message == TEXT["auth"]
    assert "Invalid JWT" not in result.message


@pytest.mark.parametrize("value", ["{not json", "[1, 2]", '"text"'])
def test_a_key_that_is_not_a_json_object_is_refused_with_fixed_text(value):
    with pytest.raises(ValueError) as caught:
        get_adapter("gdrive", {"service_account_json": value, "folder_id": "ROOT"})
    assert "not json" not in str(caught.value)
    assert "1, 2" not in str(caught.value)


@pytest.mark.parametrize("folder_id", ["../x", "a/b", "a b", "x?y", "", "é", "a" * 300])
def test_a_folder_id_that_is_not_a_drive_id_is_refused(folder_id):
    with pytest.raises(ValueError) as caught:
        get_adapter("gdrive", {"service_account_json": "{}", "folder_id": folder_id})
    if folder_id:
        assert folder_id not in str(caught.value)


# ---------------------------------------------------------------------------
# The pin: hosts, addresses, redirects
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_every_request_connects_to_the_checked_address_with_the_host_kept(
    fake_drive, tmp_path,
):
    drive = fake_drive()

    result = await drive.adapter().upload(_artifact(tmp_path), "ECM/a.zip")

    assert result.success is True, result.error
    assert drive.connected
    assert {r.url.host for r in drive.connected} == {GOOGLE_IP}
    assert {r.url.scheme for r in drive.connected} == {"https"}
    assert {r.headers["Host"] for r in drive.connected} == ALLOWED
    assert all(r.extensions["sni_hostname"] == r.headers["Host"] for r in drive.connected)
    assert set(drive.resolver.lookups) == ALLOWED
    # Bearer only to the Drive host; the token host gets the signed assertion.
    for request in drive.connected:
        if request.headers["Host"] == API_HOST:
            assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        else:
            assert "Authorization" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["upload", "test_connection", "delete", "list_files"])
@pytest.mark.parametrize("mode_value", ["lan_friendly", "public_only"])
async def test_a_poisoned_lookup_is_refused_before_any_socket(
    fake_drive, tmp_path, no_leaks, operation, mode_value,
):
    drive = fake_drive(answer=[METADATA], mode=mode_value)
    adapter = drive.adapter()

    if operation == "upload":
        result = await adapter.upload(_artifact(tmp_path), "a.zip")
        assert result.success is False
        assert result.error == REFUSED
    elif operation == "test_connection":
        result = await adapter.test_connection()
        assert result.success is False
        assert result.message == REFUSED
    elif operation == "delete":
        deleted = await adapter.delete("a.zip")
        assert deleted is False
    else:
        listed = await adapter.list_files("")
        assert listed == []
    assert drive.connected == []
    assert METADATA in no_leaks.text  # the reason is in the log only


@pytest.mark.asyncio
async def test_tls_is_always_verified_even_with_the_insecure_flag(fake_drive):
    """The Skip-TLS toggle is WebDAV's; the routes still pass ``insecure`` to every adapter."""
    drive = fake_drive()

    result = await drive.adapter(insecure=True).test_connection()

    assert result.success is True, result.message
    assert drive.built
    assert all(kwargs["verify"] is True for kwargs in drive.built)


@pytest.mark.asyncio
async def test_a_lan_answer_is_refused_under_public_only(fake_drive):
    drive = fake_drive(answer=["10.0.0.5"], mode="public_only")
    result = await drive.adapter().test_connection()
    assert result.message == REFUSED
    assert drive.connected == []


@pytest.mark.asyncio
async def test_a_failed_lookup_says_so(fake_drive):
    drive = fake_drive(answer=socket.gaierror(socket.EAI_NONAME, "no such name"))
    result = await drive.adapter().test_connection()
    assert result.message == UNRESOLVED
    assert drive.connected == []


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed(fake_drive, tmp_path):
    drive = fake_drive()
    drive.overrides["list"] = lambda r: httpx.Response(
        302, headers={"Location": f"http://{METADATA}/latest/meta-data/"},
    )

    result = await drive.adapter().upload(_artifact(tmp_path), "a.zip")

    assert result.success is False
    assert METADATA not in drive.resolver.lookups
    assert all(urlsplit(str(r.url)).hostname != METADATA for r in drive.connected)


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,value", [
    ("TOKEN_URL", "https://oauth2.googleapis.com.attacker.example/token"),
    ("TOKEN_URL", "http://oauth2.googleapis.com/token"),
    ("DRIVE_API", "https://www.googleapis.com:8443/drive/v3"),
    ("DRIVE_API", "https://drive.attacker.example/drive/v3"),
    ("UPLOAD_API", "https://user:pw@www.googleapis.com/upload/drive/v3"),
    ("UPLOAD_API", "https://upload.attacker.example/upload/drive/v3"),
])
async def test_only_the_fixed_google_hosts_are_reached(
    monkeypatch, fake_drive, tmp_path, attribute, value,
):
    drive = fake_drive()
    monkeypatch.setattr(gdrive_adapter, attribute, value)

    result = await drive.adapter().upload(_artifact(tmp_path), "a.zip")

    assert result.success is False
    assert result.error == REFUSED
    host = urlsplit(value).hostname
    if host not in ALLOWED:
        assert host not in drive.resolver.lookups


@pytest.mark.asyncio
@pytest.mark.parametrize("location", [
    "https://upload.attacker.example/upload?upload_id=x",
    f"http://{API_HOST}/upload/drive/v3/files?uploadType=resumable&upload_id=x",
    f"https://{METADATA}/upload",
])
async def test_an_upload_session_off_the_fixed_host_is_refused(
    fake_drive, tmp_path, no_leaks, location,
):
    drive = fake_drive()
    drive.overrides["upload_start"] = lambda r: httpx.Response(200, headers={"Location": location})

    result = await drive.adapter().upload(_artifact(tmp_path), "a.zip")

    assert result.error == REFUSED
    assert urlsplit(location).hostname not in drive.resolver.lookups or (
        urlsplit(location).hostname == API_HOST
    )
    assert not any(r.method == "PUT" for r in drive.connected)


@pytest.mark.asyncio
async def test_every_drive_call_supports_shared_drives(fake_drive, tmp_path):
    drive = fake_drive()
    adapter = drive.adapter()
    await adapter.upload(_artifact(tmp_path), "ECM/a.zip")
    await adapter.list_files("ECM")
    await adapter.delete("ECM/a.zip")
    await adapter.test_connection()

    api_calls = [
        r for r in drive.connected
        if r.headers["Host"] == API_HOST and "upload_id" not in str(r.url)
    ]
    assert api_calls
    for request in api_calls:
        params = parse_qs(request.url.query.decode())
        assert params.get("supportsAllDrives") == ["true"], request.url
        if request.method == "GET" and request.url.path == "/drive/v3/files":
            assert params.get("includeItemsFromAllDrives") == ["true"]


# ---------------------------------------------------------------------------
# Uploads: resumable sessions in bounded chunks
# ---------------------------------------------------------------------------

def test_the_chunk_size_is_a_multiple_of_256_kib():
    assert gdrive_adapter._CHUNK_SIZE % (256 * 1024) == 0
    assert gdrive_adapter._CHUNK_SIZE <= 32 * 1024 * 1024


@pytest.mark.asyncio
async def test_a_new_file_uploads_through_a_resumable_session(fake_drive, tmp_path):
    drive = fake_drive()
    artifact = _artifact(tmp_path)

    result = await drive.adapter().upload(artifact, "ecm-backup-1.zip")

    assert result.success is True, result.error
    assert result.file_size == artifact.stat().st_size
    assert drive.created == [{"name": "ecm-backup-1.zip", "parents": ["ROOT"]}]
    (fid,) = drive.contents
    assert drive.contents[fid] == artifact.read_bytes()
    assert result.remote_url == f"https://drive.google.com/file/d/{fid}/view"
    start = next(r for r in drive.connected if "uploadType=resumable" in str(r.url))
    assert start.method == "POST"
    assert start.url.path == "/upload/drive/v3/files"
    assert start.headers["X-Upload-Content-Length"] == str(artifact.stat().st_size)


@pytest.mark.asyncio
async def test_a_large_file_goes_in_chunks_no_bigger_than_the_chunk_size(
    monkeypatch, fake_drive, tmp_path,
):
    monkeypatch.setattr(gdrive_adapter, "_CHUNK_SIZE", 256 * 1024)
    drive = fake_drive()
    artifact = _artifact(tmp_path, size=600 * 1024 + 7)

    result = await drive.adapter().upload(artifact, "big.zip")

    assert result.success is True, result.error
    assert [size for _range, size in drive.chunks] == [262144, 262144, 90119]
    assert [rng for rng, _size in drive.chunks] == [
        "bytes 0-262143/614407", "bytes 262144-524287/614407", "bytes 524288-614406/614407",
    ]
    assert list(drive.contents.values()) == [artifact.read_bytes()]


@pytest.mark.asyncio
async def test_an_upload_resumes_from_what_google_kept(monkeypatch, fake_drive, tmp_path):
    """A 308 with ``Range: bytes=0-N`` means resend from N+1, not from the chunk's end."""
    monkeypatch.setattr(gdrive_adapter, "_CHUNK_SIZE", 256 * 1024)
    drive = fake_drive(FakeDrive(accept_limit=100_000))
    artifact = _artifact(tmp_path, size=300_000)

    result = await drive.adapter().upload(artifact, "big.zip")

    assert result.success is True, result.error
    assert [rng.split("/")[0] for rng, _ in drive.chunks] == [
        "bytes 0-262143", "bytes 100000-299999", "bytes 200000-299999",
    ]
    assert list(drive.contents.values()) == [artifact.read_bytes()]


@pytest.mark.asyncio
async def test_an_upload_google_never_advances_gives_up(fake_drive, tmp_path, no_leaks):
    drive = fake_drive()
    drive.overrides["upload_chunk"] = lambda r: httpx.Response(308)

    result = await drive.adapter().upload(_artifact(tmp_path), "a.zip")

    assert result.success is False
    assert result.error == TEXT["provider"]
    puts = [r for r in drive.connected if r.method == "PUT"]
    assert 1 < len(puts) <= 10


@pytest.mark.asyncio
async def test_an_empty_file_uploads(fake_drive, tmp_path):
    drive = fake_drive()
    artifact = _artifact(tmp_path, size=0)

    result = await drive.adapter().upload(artifact, "empty.zip")

    assert result.success is True, result.error
    assert drive.chunks == [("bytes */0", 0)]
    assert list(drive.contents.values()) == [b""]


@pytest.mark.asyncio
async def test_a_file_of_the_same_name_is_overwritten_in_place(fake_drive, tmp_path):
    drive = fake_drive(FakeDrive(folders={"OLD1": ("a.zip", "ROOT", "file")}))
    artifact = _artifact(tmp_path)

    result = await drive.adapter().upload(artifact, "a.zip")

    assert result.success is True, result.error
    assert drive.created == []
    assert drive.contents == {"OLD1": artifact.read_bytes()}
    start = next(r for r in drive.connected if "uploadType=resumable" in str(r.url))
    assert start.method == "PATCH"
    assert start.url.path == "/upload/drive/v3/files/OLD1"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["../../drive/v3/about", "a/b", "x?y=1", ""])
async def test_an_id_drive_returns_must_look_like_a_drive_id(fake_drive, tmp_path, bad_id):
    drive = fake_drive()
    drive.overrides["list"] = lambda r: httpx.Response(200, json={"files": [{"id": bad_id}]})

    result = await drive.adapter().upload(_artifact(tmp_path), "ECM/a.zip")

    assert result.success is False
    assert result.error == TEXT["provider"]
    assert all("about" not in r.url.path for r in drive.connected)


# ---------------------------------------------------------------------------
# Test connection, list, delete
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_test_connection_names_the_folder(fake_drive):
    drive = fake_drive()

    result = await drive.adapter().test_connection()

    assert result.success is True
    assert result.message == "Connected to folder 'ECM Backups'"
    assert result.provider_info == {"folder_id": "ROOT", "folder_name": "ECM Backups"}


@pytest.mark.asyncio
async def test_test_connection_refuses_a_folder_id_that_names_a_file(fake_drive):
    drive = fake_drive(FakeDrive(root_id="FILE1", folders={"FILE1": ("x.zip", "P", "application/zip")}))

    result = await drive.adapter().test_connection()

    assert result.success is False
    assert result.message == (
        "The Google Drive Folder ID names a file, not a folder; check the cloud target settings"
    )


@pytest.mark.asyncio
async def test_list_files_follows_every_page_within_the_folder(fake_drive):
    names = [f"ecm-backup-{i}.zip" for i in range(5)]
    drive = fake_drive(FakeDrive(
        folders={f"Z{i}": (n, "ROOT", "file") for i, n in enumerate(names)}, page_size=2,
    ))

    listed = await drive.adapter().list_files("/")

    assert listed == names
    assert [c.get("pageToken") for c in drive.list_calls] == [None, "p2", "p4"]
    assert all(c["q"] == "'ROOT' in parents and trashed=false" for c in drive.list_calls)


@pytest.mark.asyncio
async def test_delete_removes_the_file(fake_drive):
    drive = fake_drive(FakeDrive(folders={"Z1": ("a.zip", "ROOT", "file")}))

    deleted = await drive.adapter().delete("a.zip")

    assert deleted is True
    assert drive.deleted == ["Z1"]


# ---------------------------------------------------------------------------
# Failures: fixed text, no remote text, no credential in the log
# ---------------------------------------------------------------------------

def _status(status, message="File not found: 1AbSecretFolder."):
    return lambda r: httpx.Response(status, json={"error": {"code": status, "message": message}})


@pytest.mark.asyncio
@pytest.mark.parametrize("route,override,category", [
    ("get", _status(401, "Invalid Credentials"), "auth"),
    ("get", _status(403, "The user does not have sufficient permissions"), "permission"),
    ("get", _status(404), "not_found"),
    ("get", _status(500, "Backend Error at 1AbSecretFolder"), "provider"),
    ("get", lambda r: httpx.Response(200, text="<html>not json</html>"), "provider"),
    ("token", lambda r: httpx.Response(401, json={"error": "invalid_client"}), "auth"),
])
async def test_test_connection_failures_show_fixed_category_text(
    fake_drive, no_leaks, route, override, category,
):
    drive = fake_drive()
    drive.overrides[route] = override

    result = await drive.adapter().test_connection()

    assert result.success is False
    assert result.message == TEXT[category]
    assert "1AbSecretFolder" not in no_leaks.text


@pytest.mark.asyncio
@pytest.mark.parametrize("route,override,category", [
    ("list", _status(403, "Insufficient permissions for 1AbSecretFolder"), "permission"),
    ("create", _status(404), "not_found"),
    ("upload_start", _status(403, "The user's Drive storage quota has been exceeded."), "permission"),
    ("upload_chunk", _status(500, "Backend Error"), "provider"),
])
async def test_upload_failures_show_fixed_category_text(
    fake_drive, tmp_path, no_leaks, route, override, category,
):
    drive = fake_drive()
    drive.overrides[route] = override

    result = await drive.adapter().upload(_artifact(tmp_path), "ECM/a.zip")

    assert result.success is False
    assert result.error == TEXT[category]
    assert "1AbSecretFolder" not in no_leaks.text
    assert "quota" not in no_leaks.text


@pytest.mark.asyncio
async def test_a_network_failure_is_a_network_failure(monkeypatch, fake_drive, no_leaks):
    drive = fake_drive()

    def refuse(request):
        raise httpx.ConnectError("connection refused by www.googleapis.com", request=request)

    drive.overrides["get"] = refuse

    result = await drive.adapter().test_connection()

    assert result.message == TEXT["network"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "list_files"])
async def test_delete_and_list_failures_log_the_category_only(fake_drive, no_leaks, operation):
    drive = fake_drive(FakeDrive(folders={"Z1": ("a.zip", "ROOT", "file")}))
    drive.overrides["list"] = _status(404)

    adapter = drive.adapter()
    if operation == "delete":
        deleted = await adapter.delete("a.zip")
        assert deleted is False
    else:
        listed = await adapter.list_files("")
        assert listed == []

    assert TEXT["not_found"] in no_leaks.text
    assert "HTTPStatusError" in no_leaks.text
