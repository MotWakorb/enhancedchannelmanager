"""A DBAS category that parses but has the wrong shape refuses the restore.

Bead ``enhancedchannelmanager-4h9af``, the follow-up to ``…-zmcuc``. After
zmcuc an UNPARSEABLE category refuses the restore, but a member that parses to
the wrong shape (a list where a mapping belongs, a mapping where the row list
belongs, rows that are not records) still decoded as an EMPTY category, so a
corrupted or hand-edited artifact could silently restore zero rows for it.

Every decoder now checks the shape at each point it reads and raises
:class:`ArtifactCategoryRefused` with ``reason="wrong_shape"`` and a fixed
message naming the category. What stays empty, as before:

* an absent member, an empty member, a section set to ``null`` or ``[]``;
* a member whose section key is absent;
* the producer's own degraded stubs: ``{<key>: {"_warning": ...}}`` for one
  failed fetch, and ``{"_warning": ...}`` for a Dispatcharr that was not
  connected (``routers/backup.py`` ``_gather_dispatcharr_sections``).

Layer: the real decoder on real ZIP artifacts, and the real restore task for
the operator-facing report.
"""
from __future__ import annotations

import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dbas.restore_artifact import (
    _SECTION_TO_ENTITY,
    ArtifactCategoryRefused,
    decode_artifact_to_plan,
)
from dbas.restore_contracts import EntityType
from routers.backup import validate_artifact_manifest
from tests.dbas.test_yaml_budget_roundtrip import _write_artifact
from tests.tasks.test_dbas_restore_task import _make_task

# Every entity-list section the decoder maps, plus the logo inventory, which is
# decoded the same way but merged into the LOGO category.
ENTITY_SECTIONS = sorted(_SECTION_TO_ENTITY) + ["logos"]
BLOB_SECTIONS = ["core_settings", "comskip"]


def _refusal(category: str) -> str:
    return (
        "Backup category '%s' is not in the shape a restore expects; the "
        "restore was refused rather than treating the category as empty"
        % category
    )


def _decode(path):
    with zipfile.ZipFile(path) as zf:
        return decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))


def _entity_wrong_shapes(key: str) -> dict[str, bytes]:
    return {
        "document_is_a_list": b"- a\n- b\n",
        "document_is_a_scalar": b"just text\n",
        "container_is_a_list": b"dispatcharr:\n- 1\n- 2\n",
        "rows_are_a_mapping": ("dispatcharr:\n  %s:\n    id: 1\n    name: x\n" % key).encode(),
        "rows_are_a_scalar": ("dispatcharr:\n  %s: 5\n" % key).encode(),
        "a_row_is_not_a_record": ("dispatcharr:\n  %s:\n  - {id: 1, name: x}\n  - 7\n" % key).encode(),
        "database_rows_are_a_mapping": ("database:\n  %s:\n    id: 1\n" % key).encode(),
    }


def _blob_wrong_shapes(key: str) -> dict[str, bytes]:
    return {
        "document_is_a_list": b"- a\n- b\n",
        "container_is_a_scalar": b"dispatcharr: 3\n",
        "blob_is_a_list": ("dispatcharr:\n  %s:\n  - a\n  - b\n" % key).encode(),
        "blob_is_a_scalar": ("dispatcharr:\n  %s: yes\n" % key).encode(),
    }


ECM_SETTINGS_WRONG_SHAPES = {
    "document_is_a_list": b"- a\n- b\n",
    "values_are_a_list": b"settings:\n- user_timezone\n- UTC\n",
    "values_are_a_scalar": b"settings: UTC\n",
}


def _cases():
    for key in ENTITY_SECTIONS:
        for kind, blob in _entity_wrong_shapes(key).items():
            yield pytest.param(key, blob, id="%s-%s" % (key, kind))
    for key in BLOB_SECTIONS:
        for kind, blob in _blob_wrong_shapes(key).items():
            yield pytest.param(key, blob, id="%s-%s" % (key, kind))
    for kind, blob in ECM_SETTINGS_WRONG_SHAPES.items():
        yield pytest.param("settings", blob, id="settings-%s" % kind)
    # ECM's own alert methods (#1027 review finding 3, merged from 0.18.2-0129)
    # decode through the same entity-list reader, so they refuse the same way.
    for kind, blob in _entity_wrong_shapes("alert_methods").items():
        yield pytest.param("alert_methods", blob, id="alert_methods-%s" % kind)


@pytest.mark.parametrize("category, member", list(_cases()))
def test_a_wrong_shape_category_refuses_the_decode(tmp_path, category, member):
    path = _write_artifact(tmp_path, {"categories/%s.yaml" % category: member})

    with pytest.raises(ArtifactCategoryRefused) as error:
        _decode(path)

    assert error.value.category == category
    assert error.value.reason == "wrong_shape"
    assert str(error.value) == _refusal(category)


@pytest.mark.parametrize("key", ENTITY_SECTIONS)
@pytest.mark.parametrize(
    "member",
    [
        "dispatcharr:\n  {key}: []\n",
        "dispatcharr:\n  {key}: null\n",
        "dispatcharr:\n  other_section: []\n",
        "ecm_export: {{version: x}}\n",
        # The producer's per-fetch degraded stub.
        "dispatcharr:\n  {key}:\n    _warning: Failed to fetch {key}\n",
        # The producer's Dispatcharr-not-connected stub.
        "dispatcharr:\n  _warning: Dispatcharr not connected\n",
    ],
    ids=["empty_list", "null", "key_absent", "no_container", "fetch_stub", "offline_stub"],
)
def test_legitimately_empty_entity_sections_still_decode_as_empty(tmp_path, key, member):
    path = _write_artifact(
        tmp_path, {"categories/%s.yaml" % key: member.format(key=key).encode()}
    )
    plan = _decode(path)
    entity_type = _SECTION_TO_ENTITY.get(key, EntityType.LOGO)
    assert plan.category(entity_type).entities == []


@pytest.mark.parametrize("key", BLOB_SECTIONS)
@pytest.mark.parametrize(
    "member",
    ["dispatcharr:\n  {key}: {{}}\n", "dispatcharr:\n  {key}: null\n", "ecm_export: {{}}\n"],
    ids=["empty_mapping", "null", "key_absent"],
)
def test_legitimately_empty_settings_blobs_still_decode_as_empty(tmp_path, key, member):
    path = _write_artifact(
        tmp_path, {"categories/%s.yaml" % key: member.format(key=key).encode()}
    )
    assert _decode(path).category(EntityType.SETTINGS).entities == []


@pytest.mark.parametrize("key", BLOB_SECTIONS)
def test_the_producers_degraded_settings_stub_decodes_as_empty(tmp_path, key):
    """Review S2: a degraded core_settings/comskip backup must still restore.

    Built from the producer's own stub (``routers.backup._degraded_section``)
    and dumped the way the producer dumps a category, so the test follows the
    real shape rather than a hand-typed copy of it.
    """
    import yaml

    from routers.backup import _degraded_section

    document = {"dispatcharr": {key: _degraded_section(key, RuntimeError("down"))}}
    path = _write_artifact(
        tmp_path,
        {"categories/%s.yaml" % key: yaml.safe_dump(document).encode()},
    )
    assert _decode(path).category(EntityType.SETTINGS).entities == []


@pytest.mark.parametrize(
    "member", [b"settings: {}\n", b"settings: null\n", b"ecm_export: {}\n"],
    ids=["empty_mapping", "null", "key_absent"],
)
def test_legitimately_empty_ecm_settings_still_decode_as_empty(tmp_path, member):
    path = _write_artifact(tmp_path, {"categories/settings.yaml": member})
    assert _decode(path).category(EntityType.ECM_SETTINGS).entities == []


def test_well_shaped_categories_still_decode_their_rows(tmp_path):
    path = _write_artifact(
        tmp_path,
        {
            "categories/channels.yaml": b"dispatcharr:\n  channels:\n  - {id: 1, name: A}\n",
            "categories/core_settings.yaml": b"dispatcharr:\n  core_settings: {k: v}\n",
            "categories/settings.yaml": b"settings: {user_timezone: UTC}\n",
            "categories/logos.yaml": b"dispatcharr:\n  logos:\n  - {id: 3, name: L, url: 'http://x/l.png'}\n",
            "categories/alert_methods.yaml": b"database:\n  alert_methods:\n  - {id: 5, name: D}\n",
        },
    )
    plan = _decode(path)
    assert [c["name"] for c in plan.category(EntityType.CHANNEL).entities] == ["A"]
    assert plan.category(EntityType.SETTINGS).entities == [
        {"section": "core_settings", "values": {"k": "v"}}
    ]
    # The alert-methods member is present, so the ECM-settings record says so
    # (#1027 security review F6).
    assert plan.category(EntityType.ECM_SETTINGS).entities == [
        {"values": {"user_timezone": "UTC"}, "alert_methods_in_artifact": True}
    ]
    assert [r["name"] for r in plan.category(EntityType.ALERT_METHOD).entities] == ["D"]
    assert [r["name"] for r in plan.category(EntityType.LOGO).entities] == ["L"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_pool_is_tmp_path")
@pytest.mark.parametrize("confirm_apply", [False, True], ids=["preview", "apply"])
async def test_a_wrong_shape_category_fails_preview_and_apply_before_any_destination_call(
    tmp_path, confirm_apply
):
    path = _write_artifact(
        tmp_path,
        {"categories/channels.yaml": b"dispatcharr:\n  channels:\n    id: 1\n    name: x\n"},
    )
    task = _make_task(path, confirm_apply=confirm_apply)
    get_client = MagicMock()
    dry_run = AsyncMock()
    apply = AsyncMock()
    with (
        patch("dispatcharr_client.get_client", get_client),
        patch("dbas.restore_orchestrator.run_dry_run", dry_run),
        patch("dbas.restore_orchestrator.run_restore", apply),
    ):
        result = await task.execute()

    assert result.success is False
    assert result.message == _refusal("channels")
    get_client.assert_not_called()
    dry_run.assert_not_awaited()
    apply.assert_not_awaited()
