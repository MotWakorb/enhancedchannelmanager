"""A DBAS category that does not parse refuses the restore; it is never read as empty.

Bead ``enhancedchannelmanager-zmcuc``. ``dbas/restore_artifact.py`` used to
catch a ``yaml.YAMLError`` (or a non-UTF-8 member) for a category, log it and
decode the category as EMPTY. A preview then reported "0 channels" for an
archive that carried channels, Apply was offered, and the restore quietly
skipped the category. A member that is present but unreadable now raises
:class:`ArtifactCategoryRefused`, which the restore task turns into a failed
preview or apply before any destination call, exactly like a budget refusal.

A category that is absent, or present and empty, is unchanged: it still decodes
as an empty category.
"""
from __future__ import annotations

import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dbas.restore_artifact import ArtifactCategoryRefused, decode_artifact_to_plan
from dbas.restore_contracts import EntityType
from routers.backup import validate_artifact_manifest
from tests.dbas.test_yaml_budget_roundtrip import _write_artifact
from tests.tasks.test_dbas_restore_task import _make_task

# Every read seam in the decoder: an entity category, a Dispatcharr settings
# blob, ECM's own settings blob, ECM's own alert methods (#1027 review finding
# 3) and the logo inventory.
CATEGORY_MEMBERS = ["channels", "core_settings", "settings", "alert_methods", "logos"]

MALFORMED_MEMBERS = {
    # A flow sequence that never closes: a scanner/parser error.
    "unparseable": b"dispatcharr:\n  channels: [{id: 1, name: x}\n",
    # Bytes that are not UTF-8.
    "not_utf8": b"dispatcharr:\n  channels:\n  - name: \xff\xfe\n",
    # A python tag the safe loader has no constructor for: what the full
    # yaml.dump wrote for a Decimal before this bead.
    "python_tag": b"dispatcharr:\n  channels:\n  - id: !!python/object/apply:decimal.Decimal ['1']\n",
}


def _refusal(category: str) -> str:
    return (
        "Backup category '%s' could not be read as YAML; the restore was refused "
        "rather than treating the category as empty" % category
    )


def _decode(path):
    with zipfile.ZipFile(path) as zf:
        return decode_artifact_to_plan(zf, manifest=validate_artifact_manifest(zf))


@pytest.mark.parametrize("category", CATEGORY_MEMBERS)
@pytest.mark.parametrize("kind", sorted(MALFORMED_MEMBERS))
def test_a_malformed_category_refuses_the_decode(tmp_path, category, kind):
    path = _write_artifact(
        tmp_path, {"categories/%s.yaml" % category: MALFORMED_MEMBERS[kind]}
    )
    with pytest.raises(ArtifactCategoryRefused) as error:
        _decode(path)

    assert error.value.category == category
    assert error.value.reason == "malformed"
    assert str(error.value) == _refusal(category)


@pytest.mark.parametrize("category", CATEGORY_MEMBERS)
def test_an_empty_category_member_still_decodes_as_empty(tmp_path, category):
    path = _write_artifact(tmp_path, {"categories/%s.yaml" % category: b""})
    plan = _decode(path)
    assert plan.category(EntityType.CHANNEL).entities == []
    assert plan.category(EntityType.SETTINGS).entities == []
    assert plan.category(EntityType.ECM_SETTINGS).entities == []
    assert plan.category(EntityType.ALERT_METHOD).entities == []
    assert plan.category(EntityType.LOGO).entities == []


def test_an_absent_category_still_decodes_as_empty(tmp_path):
    path = _write_artifact(
        tmp_path, {"categories/m3u_accounts.yaml": b"dispatcharr:\n  m3u_accounts:\n  - {id: 1, name: P}\n"}
    )
    plan = _decode(path)
    assert [a["name"] for a in plan.category(EntityType.M3U_ACCOUNT).entities] == ["P"]
    assert plan.category(EntityType.CHANNEL).entities == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("restore_pool_is_tmp_path")
@pytest.mark.parametrize("confirm_apply", [False, True], ids=["preview", "apply"])
async def test_a_malformed_category_fails_preview_and_apply_before_any_destination_call(
    tmp_path, confirm_apply
):
    path = _write_artifact(
        tmp_path, {"categories/channels.yaml": MALFORMED_MEMBERS["unparseable"]}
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
