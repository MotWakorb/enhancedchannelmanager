"""Throwaway Dispatcharr harness pin and v0.19.0 recorded fixtures (bead h7xxj.3).

Two things are pinned here:

* Every compose file under tests/dbas-test-env/ defaults its Dispatcharr image
  to the 0.35.1 index digest from docs/dispatcharr_api.md, not to a tag, and
  defaults its compose project to a zz-throwaway-* name. A tag can move under
  a recorded fixture; a digest cannot.
* dispatcharr_v019_shapes_recorded.json loads, names the platform it was
  recorded on, marks each section live or source-derived, and still carries
  the fields the v0.19.0 features are built against. The field assertions
  are on the recorded bodies, so a re-record on a release that drops or
  renames a field fails here first.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

# Reads docs/dispatcharr_api.md (the digest of record), so it runs on the
# docs-only lane too.
pytestmark = pytest.mark.docs_content

REPO = Path(__file__).resolve().parents[3]
HARNESS = REPO / "tests" / "dbas-test-env"
COMPOSE_FILES = sorted(HARNESS.glob("docker-compose.*.yml"))
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dispatcharr_v019_shapes_recorded.json"
DOC = REPO / "docs" / "dispatcharr_api.md"

DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
DISPATCHARR_IMAGE_LINE = re.compile(r"^\s*image:\s*(?P<ref>\S*dispatcharr/dispatcharr\S*)\s*$", re.M)
PINNED_DEFAULT = re.compile(
    r"^\$\{DISPATCHARR_IMAGE:-ghcr\.io/dispatcharr/dispatcharr@(?P<digest>sha256:[0-9a-f]{64})\}$"
)


def _doc_035_digest() -> str:
    text = DOC.read_text()
    m = re.search(r"0\.35\.1[^\n]*?index digest `(sha256:[0-9a-f]{64})`", text)
    assert m, "docs/dispatcharr_api.md no longer names the 0.35.1 index digest"
    return m.group(1)


RECORDED = json.loads(FIXTURE.read_text())
SHAPES = RECORDED["shapes"]


def _ex(shape: str, label: str) -> dict:
    return SHAPES[shape]["exchanges"][label]


# --------------------------------------------------------------------------
# Harness pin
# --------------------------------------------------------------------------

def test_harness_has_the_three_compose_files():
    names = {p.name for p in COMPOSE_FILES}
    assert names == {
        "docker-compose.dbas-test.yml",
        "docker-compose.dbas-sync-test.yml",
        "docker-compose.xc-provider.yml",
    }


@pytest.mark.parametrize("compose", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_dispatcharr_default_is_the_035_digest_not_a_tag(compose: Path):
    refs = [m.group("ref") for m in DISPATCHARR_IMAGE_LINE.finditer(compose.read_text())]
    assert len(refs) == 2, f"{compose.name}: expected web + celery Dispatcharr images, got {refs}"
    expected = _doc_035_digest()
    for ref in refs:
        m = PINNED_DEFAULT.match(ref)
        assert m, f"{compose.name}: Dispatcharr image default is not a digest: {ref}"
        assert m.group("digest") == expected


@pytest.mark.parametrize("compose", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_project_name_is_a_throwaway(compose: Path):
    m = re.search(r"^name:\s*(\S+)\s*$", compose.read_text(), re.M)
    assert m and m.group(1).startswith("zz-throwaway-"), compose.name


def test_pin_check_rejects_a_tag_and_a_bare_digestless_reference():
    # The regex the parametrized test relies on must fail on the old default.
    for bad in (
        "ghcr.io/dispatcharr/dispatcharr:${DISPATCHARR_VERSION:-latest}",
        "${DISPATCHARR_IMAGE:-ghcr.io/dispatcharr/dispatcharr:0.35.1}",
        "${DISPATCHARR_IMAGE:-ghcr.io/dispatcharr/dispatcharr:dev}",
    ):
        assert not PINNED_DEFAULT.match(bad), bad


# --------------------------------------------------------------------------
# record-run-version.py
# --------------------------------------------------------------------------

def _load_recorder():
    spec = importlib.util.spec_from_file_location("record_run_version", HARNESS / "record-run-version.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_recorder_default_image_matches_compose_default():
    assert _load_recorder().DEFAULT_IMAGE == f"ghcr.io/dispatcharr/dispatcharr@{_doc_035_digest()}"


@pytest.mark.parametrize(
    "body",
    [b'{"version": "", "timestamp": null}', b'{"timestamp": null}', b'["0.35.1"]',
     b'{"version": null}', b'{"git_commit": "0.35.1"}', b'not json'],
)
def test_recorder_refuses_a_body_without_a_version(body: bytes):
    with pytest.raises(Exception):
        _load_recorder().parse_version(body)


def test_recorder_parses_the_recorded_version_response():
    body = json.dumps(RECORDED["capture"]["version_response"]).encode()
    assert _load_recorder().parse_version(body) == "0.35.1"


# --------------------------------------------------------------------------
# Fixture provenance
# --------------------------------------------------------------------------

def test_fixture_names_the_platform_it_was_recorded_on():
    cap = RECORDED["capture"]
    assert cap["dispatcharr_version"] == "0.35.1"
    assert cap["version_response"]["version"] == "0.35.1"
    assert cap["image"] == f"ghcr.io/dispatcharr/dispatcharr@{_doc_035_digest()}"
    assert cap["image"] in cap["running_image_repo_digests"]


def test_every_section_declares_live_or_source_derived():
    for name, shape in SHAPES.items():
        assert shape["provenance"] in {"live", "source-derived"}, name
        if shape["provenance"] == "live":
            assert shape["exchanges"], name
        else:
            assert shape.get("source"), name
    assert SHAPES["proxy_stream_switch_success"]["provenance"] == "source-derived"


def test_no_unredacted_tokens():
    def walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in {"task_token", "token", "access", "refresh"}:
                    assert v == f"<redacted:{k}>", f"{path}.{k}"
                walk(v, f"{path}.{k}")
        elif isinstance(o, list):
            for v in o:
                walk(v, path)
    walk(RECORDED)
    assert "eyJ" not in FIXTURE.read_text()  # no JWT


# --------------------------------------------------------------------------
# The v0.19.0 shapes
# --------------------------------------------------------------------------

def test_streams_carry_is_radio_and_is_radio_filters():
    rows = _ex("stream_is_radio", "streams_list")["body"]["results"]
    assert all(isinstance(r["is_radio"], bool) for r in rows)
    assert "effective_is_radio" not in rows[0]
    filtered = _ex("stream_is_radio", "streams_list_is_radio_true")["body"]["results"]
    assert filtered and all(r["is_radio"] for r in filtered)


def test_channels_carry_is_radio_override_and_effective_value():
    after = _ex("channel_is_radio", "auto_created_channel_get_after_override")["body"]
    assert after["is_radio"] is True
    assert after["override"]["is_radio"] is False
    assert after["effective_is_radio"] is False
    only = _ex("channel_is_radio", "channels_list_only_radio_true")["body"]["results"]
    assert only and all(r["effective_is_radio"] for r in only)
    assert any(r["is_radio"] is False for r in only)  # effective, not base
    refreshed = _ex("channel_is_radio", "auto_created_channel_get_after_m3u_refresh")["body"]
    assert refreshed["is_radio"] is False and refreshed["override"]["is_radio"] is True


def test_groups_carry_custom_and_order_and_reorder_is_full_replace():
    group = _ex("channel_group_custom_and_order", "group_create")["body"]
    assert {"sort_order", "min_channel_number", "is_custom", "channel_count"} <= group.keys()
    assert _ex("channel_group_custom_and_order", "groups_reorder")["status_code"] == 204
    assert _ex("channel_group_custom_and_order", "groups_reorder_unknown_id")["status_code"] == 400
    ranked = [g["sort_order"] for g in _ex("channel_group_custom_and_order", "groups_list_after_reorder")["body"]]
    assert all(isinstance(s, int) for s in ranked)
    partial = _ex("channel_group_custom_and_order", "groups_list_after_partial_reorder")["body"]
    assert sum(g["sort_order"] is not None for g in partial) == 2
    reset = _ex("channel_group_custom_and_order", "groups_list_after_reset")["body"]
    assert all(g["sort_order"] is None for g in reset)
    assert _ex("channel_group_custom_and_order", "group_claim_custom")["body"]["is_custom"] is True
    assert _ex("channel_group_custom_and_order", "group_unclaim_custom_empty")["body"]["is_custom"] is False
    refused = _ex("channel_group_custom_and_order", "group_unclaim_custom_refused_has_channels")
    assert refused["status_code"] == 400 and "error" in refused["body"]


def test_profile_start_empty():
    assert _ex("channel_profile_start_empty", "profile_create_start_empty_true")["body"]["channels"] == []
    full = _ex("channel_profile_start_empty", "profile_create_start_empty_false")["body"]["channels"]
    omitted = _ex("channel_profile_start_empty", "profile_create_start_empty_omitted")["body"]["channels"]
    assert full and full == omitted
    assert "start_empty" not in _ex("channel_profile_start_empty", "profile_get_start_empty_true")["body"]


def test_m3u_account_hash_key():
    created = _ex("m3u_account_hash_key", "m3u_account_create_with_hash_key")["body"]
    assert created["hash_key"] == "tvg_id,name"
    assert _ex("m3u_account_hash_key", "m3u_account_patch_hash_key_invalid")["status_code"] == 400
    assert _ex("m3u_account_hash_key", "m3u_account_patch_hash_key_clear")["status_code"] == 409
    cleared = _ex("m3u_account_hash_key", "m3u_account_get_after_hash_key_clear_when_idle")["body"]
    assert cleared["hash_key"] is None and "hash_key" not in cleared["custom_properties"]


def test_auto_created_channels_count_matches_the_delete():
    count = _ex("m3u_auto_created_channels_count", "auto_created_channels_count")["body"]
    assert set(count) == {"count", "sample_names"}
    deleted = _ex("m3u_auto_created_channels_count", "m3u_account_delete")["body"]
    assert deleted == {"deleted_channels": count["count"]}


def test_epg_grid_window_params():
    for label in ("epg_grid_default", "epg_grid_days_prev_days", "epg_grid_start_end"):
        body = _ex("epg_grid_window", label)["body"]
        assert set(body) == {"data"} and body["data"], label
    start_end = _ex("epg_grid_window", "epg_grid_start_end")
    assert all(p["start_time"].startswith(start_end["query"]["start"][:10]) for p in start_end["body"]["data"])
    assert _ex("epg_grid_window", "epg_grid_channel_profile_empty")["body"] == {"data": []}
    assert _ex("epg_grid_window", "epg_grid_start_invalid")["status_code"] == 400


def test_refresh_account_info_is_async_and_lands_on_the_profile():
    assert _ex("m3u_refresh_account_info", "refresh_account_info_xc")["status_code"] == 202
    assert _ex("m3u_refresh_account_info", "refresh_account_info_non_xc")["status_code"] == 400
    assert _ex("m3u_refresh_account_info", "refresh_account_info_missing_profile")["status_code"] == 404
    profile = _ex("m3u_refresh_account_info", "m3u_profiles_list_after_refresh_account_info")["body"][0]
    info = profile["custom_properties"]
    assert {"user_info", "server_info", "last_refresh", "auth_timestamp"} <= info.keys()
    assert {"exp_date", "max_connections", "active_cons", "status"} <= info["user_info"].keys()
    # The credentials ride along (a placeholder here): the reason ECM must allow-list.
    assert info["user_info"]["password"] == "<synthetic-xc-password>"
    assert profile["exp_date"]


def test_backups_list_and_status_shapes():
    listed = _ex("backups", "backups_list_after_create")["body"]
    assert listed and set(listed[0]) == {"name", "size", "created"}
    created = _ex("backups", "backup_create")
    assert created["status_code"] == 202 and {"task_id", "task_token"} <= created["body"].keys()
    assert _ex("backups", "backup_status_final")["body"]["state"] == "completed"
    assert _ex("backups", "backup_status_unknown_task")["body"] == {"state": "pending"}


def test_proxy_switch_recorded_failures():
    assert _ex("proxy_stream_switch_inactive_channel", "proxy_next_stream_inactive")["status_code"] == 404
    assert _ex("proxy_stream_switch_inactive_channel", "proxy_change_stream_missing_args")["status_code"] == 400
