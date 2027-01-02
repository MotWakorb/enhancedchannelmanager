"""The candidate cannot silently build a different application from a PR merge."""

import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/verify_alpine_application_source.py"
VERSION_TOUCHPOINTS = (
    "backend/main.py",
    "backend/routers/backup.py",
    "frontend/package.json",
)


@pytest.fixture
def verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_application_source",
        ROOT / "scripts/verify_alpine_application_source.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_version_bump_source_preflight_accepts_the_complete_committed_tree(tmp_path):
    """Exercise the same pinned-manifest evidence producer as native CI."""
    output = tmp_path / "application-source.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--output-file", str(output)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = json.loads(output.read_text())
    manifest_path = ROOT / "docker/alpine-native/application-source.json"
    manifest = json.loads(manifest_path.read_text())
    assert record["status"] == "PINNED_APPLICATION_SOURCE_ONLY"
    assert record["file_count"] == len(manifest["files"])
    assert (
        record["manifest_sha256"]
        == hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("relative", VERSION_TOUCHPOINTS)
def test_version_bump_source_preflight_rejects_each_stale_touchpoint(
    verifier, tmp_path, relative
):
    """Version declarations remain exact source bytes, never exempt metadata."""
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    source_root = tmp_path / "source"
    for row in manifest["files"]:
        source = ROOT / row["path"]
        target = source_root / row["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(source.stat().st_mode & 0o777)
    version = json.loads((ROOT / "frontend/package.json").read_text())["version"]
    release, separator, build = version.rpartition("-")
    stale = (
        f"{release}-{int(build) - 1:04d}"
        if separator and build.isdigit() and int(build) > 0
        else "0.0.0-0000"
    )
    assert stale != version
    path = source_root / relative
    original = path.read_bytes()
    assert original.count(version.encode()) == 1
    path.write_bytes(original.replace(version.encode(), stale.encode()))
    output = tmp_path / "application-source.json"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(source_root),
            "--output-file",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "application source bytes or executable bit differ: " + relative in (
        result.stderr
    )
    assert not output.exists()


def test_real_recorded_application_map_retains_date_and_container_adaptations(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    assert len(manifest["files"]) == 1390
    assert (
        manifest["baseline_application_commit"]
        == "06cc4bf5a1b9eb1f6ef29f617513d237cda2f531"
    )
    changed = [r for r in manifest["files"] if "adaptation_commit" in r]
    assert len(changed) == 1 and changed[0]["path"] == "backend/date_placeholders.py"
    assert changed[0]["adaptation_commit"] == "df80c49d96d33f6747d5610e98bea732a8618c30"
    assert all(
        r["path"] != "backend/requirements.txt" or "adaptation_commit" not in r
        for r in manifest["files"]
    )
    result = verifier.verify(ROOT, manifest)
    assert {r["path"] for r in result["adaptations"]} == {
        "backend/date_placeholders.py",
        "mcp-server/Dockerfile",
    }


PENDING_MERGE_PREVIEW_FILES = (
    "backend/channel_pipeline_engine.py",
    "backend/channel_pipeline_executor.py",
    "backend/routers/channel_pipeline.py",
    "backend/services/m3u_dedup_hook.py",
    "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
    "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
    "frontend/src/test/mocks/handlers.ts",
    "frontend/src/types/channelPipeline.ts",
)


MCP_TOOLS_HEADING_FILES = (
    "frontend/src/components/settings/MCPSettingsSection.test.tsx",
    "frontend/src/components/settings/MCPSettingsSection.tsx",
    "frontend/src/components/settings/mcpToolCategories.ts",
)


M3U_EMPTY_STATE_FILES = (
    "frontend/src/components/M3ULinkedAccountsModal.tsx",
    "frontend/src/components/TaskEditorModal.tsx",
    "frontend/src/components/tabs/M3UManagerTab.test.tsx",
    "frontend/src/components/tabs/M3UManagerTab.tsx",
    "frontend/src/components/tabs/StatsTab.tsx",
)
M3U_EMPTY_STATE_ADDED_FILES = (
    "frontend/src/utils/m3uAccountVisibility.test.ts",
    "frontend/src/utils/m3uAccountVisibility.ts",
)


SEARCH_RELOAD_MOUNT_FILES = ("frontend/src/App.tsx",)
SEARCH_RELOAD_MOUNT_ADDED_FILES = ("frontend/src/App.searchReload.test.tsx",)

CSS_TOKEN_LINT_FILES = (
    "frontend/src/components/ChannelsPane.css",
    "frontend/src/components/ChannelsPane.tsx",
    "frontend/src/components/DummyEPGProfileModal.css",
    "frontend/src/components/EditMode.css",
    "frontend/src/components/FindDuplicatesModal.css",
    "frontend/src/components/GracenoteConflictModal.css",
    "frontend/src/components/ScheduleEditor.css",
    "frontend/src/components/ScheduledTasksSection.tsx",
    "frontend/src/components/ShowMoreRows.css",
    "frontend/src/components/TaskEditorModal.css",
    "frontend/src/components/TaskHistoryPanel.tsx",
    "frontend/src/components/TaskStatusPill.css",
    "frontend/src/components/channelPipeline/BulkRuleSettingsModal.tsx",
    "frontend/src/components/channelPipeline/ChannelPipelineTab.css",
    "frontend/src/components/settings/BackupRestoreSection.css",
    "frontend/src/components/settings/EventSyncTeamAliasesSection.css",
    "frontend/src/components/settings/LinkedAccountsSection.css",
    "frontend/src/components/settings/NormalizationEngineSection.css",
    "frontend/src/components/settings/TagEngineSection.css",
    "frontend/src/components/tabs/SettingsTab.css",
    "frontend/src/components/tabs/SettingsTab.tsx",
    "frontend/src/components/tabs/StatsTab.css",
)
CSS_TOKEN_LINT_ADDED_FILES = (
    "frontend/src/cssAudits/cssTokenFallbackBaseline.ts",
    "frontend/src/cssAudits/cssTokenResolution.audit.test.ts",
    "frontend/src/cssAudits/cssTokenResolution.test.ts",
    "frontend/src/cssAudits/cssTokenResolution.ts",
)


DIGEST_HTML_ESCAPE_FILES = ("backend/m3u_digest_template.py",)


BACKUP_NOTICE_ACCURACY_FILES = ("backend/entrypoint.sh",)


DISCORD_DIGEST_MENTIONS_FILES = (
    "backend/alert_methods_discord.py",
    "backend/m3u_digest_template.py",
    "backend/routers/settings.py",
    "backend/services/notification_service.py",
    "backend/tasks/m3u_digest.py",
)
DISCORD_DIGEST_MENTIONS_ADDED_FILES = ("backend/discord_markdown.py",)


PREVIEW_PREFLIGHT_REFUSAL_FILES = (
    "backend/tasks/dbas_restore.py",
    "backend/tasks/dbas_sync.py",
    "frontend/src/components/DbasRestoreModal.test.tsx",
    "frontend/src/components/DbasRestoreModal.tsx",
    "frontend/src/components/DbasRestoreSavedModal.test.tsx",
    "frontend/src/components/DbasRestoreSavedModal.tsx",
    "frontend/src/components/RestoreCompleteSummary.test.tsx",
    "frontend/src/components/RestoreCompleteSummary.tsx",
    "frontend/src/components/settings/SyncTargetsCard.test.tsx",
)
PREVIEW_PREFLIGHT_REFUSAL_ADDED_FILES = (
    "frontend/src/utils/restorePreview.test.ts",
    "frontend/src/utils/restorePreview.ts",
)


NUMBERING_BASELINE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_number.py",
        "backend/channel_number_apply.py",
        "backend/channel_number_plan.py",
        "backend/routers/channels.py",
        "frontend/src/hooks/useChangeHistory.test.ts",
        "frontend/src/services/api.ts",
        "frontend/src/utils/channelNumber.ts",
        "frontend/src/utils/channelNumberConcurrency.ts",
        "frontend/src/utils/channelNumberPlan.ts",
        "frontend/src/utils/channelNumberShift.test.ts",
        "frontend/src/utils/channelNumberShift.ts",
    }
)

NUMBERING_BASELINE_ADDED_FILES = (
    "frontend/src/utils/channelNumberVectors.json",
    "frontend/src/utils/channelNumberVectors.test.ts",
)


CONTAINER_PERSISTENCE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/entrypoint.sh",
    }
)


UNDO_HISTORY_ADDED_FILES = ("frontend/src/App.changeHistory.test.tsx",)

UNDO_HISTORY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/App.bulkCreateStaging.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/hooks/useChangeHistory.test.ts",
        "frontend/src/hooks/useChangeHistory.ts",
        "frontend/src/hooks/useEditMode.concurrentNumbering.test.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/types/history.ts",
        "frontend/src/utils/channelSnapshot.ts",
    }
)


EDITMODE_JOURNAL_CHANGED_FILES = frozenset(
    {
        "backend/channel_number_plan.py",
        "backend/dbas/retention.py",
        "backend/main.py",
        "backend/models.py",
        "backend/routers/backup.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/epg.py",
        "backend/routers/event_sync_aliases.py",
        "backend/routers/event_sync_exclusions.py",
        "backend/routers/event_sync_reviews.py",
        "backend/routers/m3u.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/normalization.py",
        "backend/routers/settings.py",
        "backend/routers/sync_targets.py",
        "backend/stream_prober.py",
        "backend/task_engine.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/dbas_sync_client.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/package.json",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/types/editMode.ts",
        "frontend/src/utils/channelNumberPlan.test.ts",
        "frontend/src/utils/channelNumberPlan.ts",
    }
)

EDITMODE_JOURNAL_ADDED_FILES = frozenset(
    {
        "backend/journal_residue.py",
        "frontend/src/components/ChannelsPane.renumberShift.test.tsx",
        "frontend/src/utils/groupReorderRenumber.test.ts",
        "frontend/src/utils/groupReorderRenumber.ts",
    }
)


CAPTURE_REDACTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/config.py",
        "backend/database.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/importers/epg_sources.py",
        "backend/dbas/importers/groups_profiles.py",
        "backend/dbas/importers/logos.py",
        "backend/dbas/importers/m3u_accounts.py",
        "backend/dbas/importers/settings_agents.py",
        "backend/dbas/importers/users.py",
        "backend/dbas/placeholder_rebind.py",
        "backend/dispatcharr_client.py",
        "backend/m3u_change_detector.py",
        "backend/media_connection_errors.py",
        "backend/notification_migration.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/m3u.py",
        "backend/task_engine.py",
        "backend/task_scheduler.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/m3u_change_monitor.py",
        "backend/tasks/m3u_refresh.py",
        "backend/tasks/yaml_backup.py",
    }
)


PROBE_ACCURACY_AND_MUTEX_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_evaluator.py",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/smart_sort_evaluator.py",
        "backend/stream_prober.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tls/subprocess_proxy.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)


BACKUP_LOGO_COLLISION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/restore_artifact.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_sync_engine.py",
    }
)


POOL_HEAL_ROLLBACK_WARN_ADDED_FILES = frozenset(
    {
        "frontend/src/components/channelPipeline/RollbackConfirmDialog.test.tsx",
        "frontend/src/components/channelPipeline/RollbackConfirmDialog.tsx",
        "frontend/src/components/channelPipeline/RollbackFieldTables.tsx",
        "frontend/src/components/channelPipeline/RollbackFieldsResultDialog.tsx",
        "frontend/src/components/channelPipeline/rollbackFieldText.ts",
        "mcp-server/tests/test_hjtln30_rollback_fields.py",
    }
)

POOL_HEAL_ROLLBACK_WARN_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/dispatcharr_client.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/health.py",
        "frontend/src/a11y/modalOverlayManifest.ts",
        "frontend/src/a11y/modalOverlaySemantics.a11y.test.ts",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.css",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/devHarness/dialogCatalog.ts",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/services/channelPipelineApi.test.ts",
        "frontend/src/services/channelPipelineApi.ts",
        "frontend/src/test/mocks/handlers.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/_safety_policy.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)


TEST_HYGIENE_UNDO_CACHE_ADDED_FILES = frozenset(
    {
        "frontend/src/App.channelReload.test.tsx",
        "frontend/src/components/ChannelsPane.editModeExit.test.tsx",
    }
)

TEST_HYGIENE_UNDO_CACHE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/App.bulkCreateStaging.test.tsx",
        "frontend/src/App.editModeCheckpoint.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelsPane.channelNumber.test.tsx",
        "frontend/src/components/ChannelsPane.cleanupLink.test.tsx",
        "frontend/src/components/ChannelsPane.crossGroupMove.test.tsx",
        "frontend/src/components/ChannelsPane.duplicateNumber.test.tsx",
        "frontend/src/components/ChannelsPane.groupActions.test.tsx",
        "frontend/src/components/ChannelsPane.renumberRange.test.tsx",
        "frontend/src/components/ChannelsPane.renumberShift.test.tsx",
        "frontend/src/components/ChannelsPane.renumberStart.test.tsx",
        "frontend/src/components/ChannelsPane.selectionBar.test.tsx",
        "frontend/src/components/ChannelsPane.stagedImmediates.test.tsx",
        "frontend/src/components/ChannelsPane.stagedSideEffects.test.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/HistoryToolbar.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.test.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/hooks/index.ts",
        "frontend/src/types/editMode.ts",
        "frontend/src/types/history.ts",
        "frontend/src/utils/channelSnapshot.ts",
    }
)

TEST_HYGIENE_UNDO_CACHE_REMOVED_FILES = frozenset(
    {
        "frontend/src/App.changeHistory.test.tsx",
        "frontend/src/components/ChannelsPane.directNumberWrite.test.tsx",
        "frontend/src/hooks/useChangeHistory.test.ts",
        "frontend/src/hooks/useChangeHistory.ts",
    }
)


GROUP_SETTINGS_QUADRATIC_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dispatcharr_client.py",
        "backend/services/event_sync_preflight.py",
        "backend/services/profile_reconcile.py",
    }
)


LIBFFI_SOURCE_ROUTE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


CLEAR_ALL_GROUPS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "mcp-server/tests/test_hbjuu_clear_flags_guidance.py",
        "mcp-server/tests/test_onazy_destructive_guardrails.py",
        "mcp-server/tests/test_p2_clear_auto_created.py",
        "mcp-server/tools/channels.py",
    }
)

CLEAR_ALL_GROUPS_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_0m06f_clear_all_groups.py"}
)


M3U_REQUEST_VALIDATION_NAMES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/m3u.py",
        "backend/routers/epg.py",
        "backend/tasks/m3u_refresh.py",
        "backend/tasks/m3u_change_monitor.py",
        "backend/tasks/m3u_digest.py",
        "mcp-server/_endpoint_contracts.py",
    }
)


OUTBOUND_UPLOAD_HARDENING_ADDED_FILES = frozenset(
    {"backend/security/smtp_outbound.py"}
)
OUTBOUND_UPLOAD_HARDENING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_smtp.py",
        "backend/auth/routes.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/s3_adapter.py",
        "backend/cloud_storage/upload_security.py",
        "backend/cloud_storage/webdav_adapter.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/epg.py",
        "backend/routers/m3u.py",
        "backend/routers/settings.py",
        "backend/safe_detail.py",
        "backend/security/ssrf.py",
        "backend/security/stream_outbound.py",
        "backend/services/bounded_body.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/m3u_digest.py",
    }
)


COMPOUND_CONDITIONS_DOWNLOAD_LINKS_USER_PROFILE_REMAP_AND_ADMIN_WRITES_ADDED_FILES = frozenset(
    {
        "frontend/src/components/ChannelProfilesListModal.nonAdmin.test.tsx",
        "frontend/src/components/ChannelsPane.nonAdmin.test.tsx",
        "frontend/src/components/settings/NormalizationEngineSection.compoundTagGroup.test.tsx",
        "frontend/src/components/settings/NormalizationEngineSection.saveError.test.tsx",
    }
)
COMPOUND_CONDITIONS_DOWNLOAD_LINKS_USER_PROFILE_REMAP_AND_ADMIN_WRITES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/dispatcharr_validation.py",
        "backend/dbas/importers/users.py",
        "backend/dbas/m3u_account_profiles.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/normalization_engine.py",
        "backend/routers/__init__.py",
        "backend/routers/channel_groups.py",
        "backend/routers/health.py",
        "backend/routers/normalization.py",
        "backend/routers/notifications.py",
        "backend/routers/stats.py",
        "backend/routers/stream_stats.py",
        "backend/routers/tasks.py",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelProfilesListModal.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/SelectionActionBar.tsx",
        "frontend/src/components/settings/NormalizationEngineSection.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/components/tabs/EPGManagerTab.test.tsx",
        "frontend/src/components/tabs/EPGManagerTab.tsx",
        "frontend/src/services/httpClient.test.ts",
        "frontend/src/services/httpClient.ts",
        "frontend/src/shared/common.css",
        "mcp-server/tools/normalization.py",
    }
)


CLOUD_BACKUP_PROVIDERS_DRIVE_ID_AND_UPLOAD_SESSIONS_ADDED_FILES = frozenset(
    {
        "backend/cloud_storage/gdrive_ids.py",
    }
)
CLOUD_BACKUP_PROVIDERS_DRIVE_ID_AND_UPLOAD_SESSIONS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/cloud_storage/dropbox_adapter.py",
        "backend/cloud_storage/factory.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/cloud_storage/upload_security.py",
        "backend/observability.py",
        "backend/routers/cloud_targets.py",
        "backend/tasks/dbas_backup.py",
        "frontend/src/components/settings/CloudTargetEditor.oneDriveFolder.test.tsx",
        "frontend/src/components/settings/CloudTargetEditor.test.tsx",
        "frontend/src/components/settings/CloudTargetEditor.tsx",
        "mcp-server/tools/cloud_targets.py",
    }
)


NON_ADMIN_LOGIN_NOTICE_SYNC_EXCLUSION_ROLLBACK_REFUSAL_AND_LOCKED_STREAM_PROFILES_ADDED_FILES = frozenset(
    {
        "backend/locked_stream_profiles.py",
        "mcp-server/tests/test_owwh7_locked_stream_profiles.py",
    }
)
NON_ADMIN_LOGIN_NOTICE_SYNC_EXCLUSION_ROLLBACK_REFUSAL_AND_LOCKED_STREAM_PROFILES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/channel_pipeline_engine.py",
        "backend/dispatcharr_client.py",
        "backend/routers/profiles.py",
        "backend/routers/settings.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/components/SettingsModal.liveStatus.test.tsx",
        "frontend/src/components/SettingsModal.tsx",
        "frontend/src/components/StreamProfilesListModal.test.tsx",
        "frontend/src/components/StreamProfilesListModal.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/services/api.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tests/test_0hjrk_rollback.py",
        "mcp-server/tests/test_hjtln19_rollback_incomplete_marker.py",
        "mcp-server/tools/channel_pipeline.py",
        "mcp-server/tools/profiles.py",
    }
)


DISPATCHARR_V019_FEATURES_BATCH5_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_event_window.py",
        "backend/channel_pipeline_executor.py",
        "backend/config.py",
        "backend/credential_sentinel.py",
        "backend/dispatcharr_feature_gates.py",
        "backend/models.py",
        "backend/routers/__init__.py",
        "backend/routers/channel_pipeline.py",
        "backend/stream_prober.py",
        "frontend/package-lock.json",
        "frontend/src/components/ChannelListItem.tsx",
        "frontend/src/components/HiddenChannelBadge.css",
        "frontend/src/components/HiddenChannelBadge.tsx",
        "frontend/src/components/channelPipeline/ActionEditor.test.tsx",
        "frontend/src/components/channelPipeline/ActionEditor.tsx",
        "frontend/src/components/channelPipeline/RuleBuilder.test.tsx",
        "frontend/src/components/channelPipeline/RuleBuilder.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/components/tabs/SettingsTab.sectionRail.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/services/api.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/__init__.py",
        "mcp-server/tools/_safety_policy.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)

DISPATCHARR_V019_FEATURES_BATCH5_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20270101_1200_0072_auto_hidden_channels.py",
        "backend/channel_health_visibility.py",
        "backend/routers/channel_health_visibility.py",
        "frontend/src/components/HiddenChannelBadge.vw2e3.test.tsx",
        "frontend/src/components/settings/AutoHideBrokenChannelsSection.css",
        "frontend/src/components/settings/AutoHideBrokenChannelsSection.test.tsx",
        "frontend/src/components/settings/AutoHideBrokenChannelsSection.tsx",
        "frontend/src/constants/autoHide.ts",
        "frontend/src/hooks/useAutoHiddenChannels.ts",
        "mcp-server/tests/test_njvjm_event_schedule.py",
        "mcp-server/tests/test_vw2e3_auto_hide.py",
        "mcp-server/tools/channel_health_visibility.py",
    }
)


def _before_dispatcharr_v019_features_batch5(manifest):
    key = "dispatcharr_v019_features_batch5"
    update = manifest[key]
    assert update["base_commit"] == "b7f4f5174a9fb541d4512c6156dd529cf2139a99"
    assert update["beads"] == [
        "enhancedchannelmanager-vw2e3",
        "enhancedchannelmanager-njvjm",
        "enhancedchannelmanager-kc67x",
        "enhancedchannelmanager-abvvq",
        "enhancedchannelmanager-vte6p",
    ]
    assert update["version"] == "0.19.0-0009"
    assert update["previous_manifest_sha256"] == (
        "60034bd91eb524267524311ef9c567bbf88611977e4a4e711496dcd9c705b62e"
    )
    assert set(update["added_files"]) == DISPATCHARR_V019_FEATURES_BATCH5_ADDED_FILES
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == DISPATCHARR_V019_FEATURES_BATCH5_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1378
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_v019_features_batch5_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_v019_features_batch5(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "dispatcharr_v019_features_batch5"
    assert result[key] == manifest[key]


DISPATCHARR_V019_BUGFIX_BATCH4_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_schema.py",
        "backend/config.py",
        "backend/dispatcharr_client.py",
        "backend/operator_time.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/epg.py",
        "backend/routers/stream_stats.py",
        "backend/stream_prober.py",
        "frontend/src/components/ChannelListItem.tsx",
        "frontend/src/components/channelPipeline/ActionEditor.test.tsx",
        "frontend/src/components/channelPipeline/ActionEditor.tsx",
        "frontend/src/components/tabs/GuideTab.tsx",
        "frontend/src/types/channelPipeline.ts",
        "frontend/src/types/index.ts",
        "mcp-server/tests/test_p2_streams.py",
        "mcp-server/tools/channel_pipeline.py",
        "mcp-server/tools/channels.py",
        "mcp-server/tools/streams.py",
    }
)

DISPATCHARR_V019_BUGFIX_BATCH4_ADDED_FILES = frozenset(
    {
        "backend/channel_pipeline_event_window.py",
        "frontend/src/components/HiddenChannel.7kawe.test.tsx",
        "frontend/src/components/HiddenChannelBadge.css",
        "frontend/src/components/HiddenChannelBadge.tsx",
        "frontend/src/components/channelPipeline/ActionEditor.epgSources.test.tsx",
        "mcp-server/tests/test_2eqie_event_date_window.py",
        "mcp-server/tests/test_7kawe_hidden_channels.py",
    }
)


def _before_dispatcharr_v019_bugfix_batch4(manifest):
    manifest = _before_dispatcharr_v019_features_batch5(manifest)
    key = "dispatcharr_v019_bugfix_batch4"
    update = manifest[key]
    assert update["base_commit"] == "f74449246b59a642f7d17573847a9ec7d625af3b"
    assert update["beads"] == [
        "enhancedchannelmanager-7kawe",
        "enhancedchannelmanager-qllls",
        "enhancedchannelmanager-2eqie",
        "enhancedchannelmanager-cbhb7",
    ]
    assert update["version"] == "0.19.0-0008"
    assert update["previous_manifest_sha256"] == (
        "aa87144c6b5d60ba67dfc68354d76b7cbfdb53d58095d049e00378f74c2b9621"
    )
    assert set(update["added_files"]) == DISPATCHARR_V019_BUGFIX_BATCH4_ADDED_FILES
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == DISPATCHARR_V019_BUGFIX_BATCH4_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1371
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_v019_bugfix_batch4_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_v019_bugfix_batch4(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "dispatcharr_v019_bugfix_batch4"
    assert result[key] == manifest[key]


DISPATCHARR_V019_FEATURES_BATCH3_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/placeholder_rebind.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/dbas/stream_matcher.py",
        "backend/dispatcharr_client.py",
        "backend/dispatcharr_feature_gates.py",
        "backend/m3u_locked_account.py",
        "backend/models.py",
        "backend/pytest.ini",
        "backend/routers/__init__.py",
        "backend/routers/channels.py",
        "backend/tasks/dbas_restore.py",
        "frontend/src/App.tsx",
        "frontend/src/components/DbasRestoreModal.tsx",
        "frontend/src/components/DbasRestoreSavedModal.tsx",
        "frontend/src/components/EditModeExitDialog.tsx",
        "frontend/src/components/settings/BackupRestoreSection.css",
        "frontend/src/components/settings/BackupRestoreSection.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/components/tabs/JournalTab.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/api.ts",
        "frontend/src/types/editMode.ts",
        "frontend/src/types/journal.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/__init__.py",
        "mcp-server/tools/_safety_policy.py",
        "mcp-server/tools/channels.py",
        "mcp-server/tools/epg.py",
    }
)

DISPATCHARR_V019_FEATURES_BATCH3_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261231_1200_0071_dispatcharr_backup_records.py",
        "backend/channel_profile_restore.py",
        "backend/dispatcharr_backups.py",
        "backend/routers/dispatcharr_backups.py",
        "frontend/src/components/DbasRestoreSavedModal.dispatcharrBackup.test.tsx",
        "frontend/src/components/DispatcharrBackupFailureNotice.tsx",
        "frontend/src/components/EditModeExitDialog.dispatcharrBackup.test.tsx",
        "frontend/src/components/settings/DispatcharrBackupsCard.test.tsx",
        "frontend/src/components/settings/DispatcharrBackupsCard.tsx",
        "frontend/src/hooks/useEditMode.dispatcharrBackup.test.ts",
        "frontend/src/utils/dispatcharrBackupFailure.test.ts",
        "frontend/src/utils/dispatcharrBackupFailure.ts",
        "mcp-server/tests/test_13dj6_epg_grid_channel_names.py",
        "mcp-server/tests/test_ppx8o_dispatcharr_backup_tools.py",
        "mcp-server/tools/dispatcharr_backups.py",
    }
)


def _before_dispatcharr_v019_features_batch3(manifest):
    manifest = _before_dispatcharr_v019_bugfix_batch4(manifest)
    key = "dispatcharr_v019_features_batch3"
    update = manifest[key]
    assert update["base_commit"] == "134d3687901cbef30d1df6b97e394a08785eaaef"
    assert update["beads"] == [
        "enhancedchannelmanager-ppx8o",
        "enhancedchannelmanager-najjh",
        "enhancedchannelmanager-13dj6",
        "enhancedchannelmanager-mkhk1",
        "enhancedchannelmanager-gdjeu",
    ]
    assert update["version"] == "0.19.0-0007"
    assert update["previous_manifest_sha256"] == (
        "12a3ebdd6eb60b51dea48283fcb280426bcec0310ee13576086390eb7d104c5f"
    )
    assert set(update["added_files"]) == DISPATCHARR_V019_FEATURES_BATCH3_ADDED_FILES
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == DISPATCHARR_V019_FEATURES_BATCH3_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1356
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_v019_features_batch3_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_v019_features_batch3(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "dispatcharr_v019_features_batch3"
    assert result[key] == manifest[key]


DISPATCHARR_V019_FEATURES_BATCH2_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/channel_group_reparent.py",
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/channel_pipeline_schema.py",
        "backend/dbas/dispatcharr_validation.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/importers/m3u_accounts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/dispatcharr_client.py",
        "backend/dispatcharr_feature_gates.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/m3u.py",
        "backend/routers/streams.py",
        "frontend/src/components/ChannelListItem.tsx",
        "frontend/src/components/ChannelsPane.css",
        "frontend/src/components/ChannelsPane.groupReorderCopy.test.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/EditChannelModal.tsx",
        "frontend/src/components/M3UAccountModal.css",
        "frontend/src/components/M3UAccountModal.tsx",
        "frontend/src/components/StreamListItem.tsx",
        "frontend/src/components/channelPipeline/ActionEditor.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/components/tabs/JournalTab.tsx",
        "frontend/src/components/tabs/ProvidersPanel.css",
        "frontend/src/components/tabs/ProvidersPanel.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/api.ts",
        "frontend/src/types/channelPipeline.ts",
        "frontend/src/types/index.ts",
        "frontend/src/types/journal.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/_safety_policy.py",
        "mcp-server/tools/channel_groups.py",
        "mcp-server/tools/channels.py",
        "mcp-server/tools/m3u.py",
        "mcp-server/tools/streams.py",
    }
)

DISPATCHARR_V019_FEATURES_BATCH2_ADDED_FILES = frozenset(
    {
        "backend/channel_group_custom.py",
        "backend/channel_group_order.py",
        "backend/channel_group_order_restore.py",
        "backend/channel_radio.py",
        "backend/services/m3u_account_info.py",
        "backend/services/m3u_hash_key.py",
        "frontend/src/components/ChannelsPane.customGroups.test.tsx",
        "frontend/src/components/ChannelsPane.groupOrder.test.tsx",
        "frontend/src/components/M3UAccountModal.hashKey.test.tsx",
        "frontend/src/components/RadioBadge.css",
        "frontend/src/components/RadioBadge.tsx",
        "frontend/src/components/RadioFlag.svpj0.test.tsx",
        "frontend/src/components/channelGroupCustom.ts",
        "frontend/src/components/channelGroupOrder.ts",
        "frontend/src/components/tabs/ProviderAccountInfoSection.test.tsx",
        "frontend/src/components/tabs/ProviderAccountInfoSection.tsx",
        "frontend/src/utils/radioFlag.ts",
        "mcp-server/tests/test_7bn6e_custom_channel_groups.py",
        "mcp-server/tests/test_cajrr_channel_group_order.py",
        "mcp-server/tests/test_h7xxj2_provider_account_info_tools.py",
        "mcp-server/tests/test_p85z2_m3u_hash_key_tool.py",
        "mcp-server/tests/test_svpj0_radio_flag.py",
    }
)


def _before_dispatcharr_v019_features_batch2(manifest):
    manifest = _before_dispatcharr_v019_features_batch3(manifest)
    key = "dispatcharr_v019_features_batch2"
    update = manifest[key]
    assert update["base_commit"] == "73b3ca84932d9f750668d56b515507362247a588"
    assert update["beads"] == [
        "enhancedchannelmanager-7bn6e",
        "enhancedchannelmanager-cajrr",
        "enhancedchannelmanager-svpj0",
        "enhancedchannelmanager-p85z2",
        "enhancedchannelmanager-h7xxj.2",
    ]
    assert update["version"] == "0.19.0-0006"
    assert update["previous_manifest_sha256"] == (
        "ebc5faabc5be4f39753b2e99751e2a4f950bf93657b8bedd502337972b5d793d"
    )
    assert set(update["added_files"]) == DISPATCHARR_V019_FEATURES_BATCH2_ADDED_FILES
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == DISPATCHARR_V019_FEATURES_BATCH2_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1334
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_v019_features_batch2_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_v019_features_batch2(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "dispatcharr_v019_features_batch2"
    assert result[key] == manifest[key]


M3U_DELETE_DIALOG_TYPE_SCALE_OWNER_CHANGED_FILES = frozenset(
    {"frontend/src/components/M3UAccountDeleteDialog.tsx"}
)


def _before_m3u_delete_dialog_type_scale_owner(manifest):
    manifest = _before_dispatcharr_v019_features_batch2(manifest)
    key = "m3u_delete_dialog_type_scale_owner"
    update = manifest[key]
    assert update["base_commit"] == "49ca06101dc062d87c1daa7513fe117e53d558b9"
    assert update["beads"] == ["enhancedchannelmanager-h7xxj.1"]
    assert update["version"] == "0.19.0-0005"
    assert update["previous_manifest_sha256"] == (
        "b4d2d9375cabb5aa0a717cf5d2e0b52739b16091f138edb6e7e8f4e27fffa90b"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == M3U_DELETE_DIALOG_TYPE_SCALE_OWNER_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1334
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_delete_dialog_type_scale_owner_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_delete_dialog_type_scale_owner(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "m3u_delete_dialog_type_scale_owner"
    assert result[key] == manifest[key]


DISPATCHARR_V019_FEATURES_BATCH1_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/config.py",
        "backend/credential_sentinel.py",
        "backend/dispatcharr_client.py",
        "backend/routers/__init__.py",
        "backend/routers/channel_groups.py",
        "backend/routers/epg.py",
        "backend/routers/m3u.py",
        "backend/routers/profiles.py",
        "backend/routers/stats.py",
        "frontend/src/a11y/modalOverlayManifest.ts",
        "frontend/src/a11y/modalOverlaySemantics.a11y.test.ts",
        "frontend/src/components/ChannelListItem.test.tsx",
        "frontend/src/components/ChannelListItem.tsx",
        "frontend/src/components/ChannelProfilesListModal.css",
        "frontend/src/components/ChannelProfilesListModal.http.test.tsx",
        "frontend/src/components/ChannelProfilesListModal.tsx",
        "frontend/src/components/ChannelsPane.css",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/components/tabs/GuideTab.css",
        "frontend/src/components/tabs/GuideTab.tsx",
        "frontend/src/components/tabs/JournalTab.tsx",
        "frontend/src/components/tabs/M3UManagerTab.adminAccess.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/components/tabs/StatsTab.css",
        "frontend/src/components/tabs/StatsTab.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/devHarness/dialogCatalog.ts",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/services/api.ts",
        "frontend/src/types/journal.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/__init__.py",
        "mcp-server/tools/_safety_policy.py",
        "mcp-server/tools/epg.py",
        "mcp-server/tools/m3u.py",
        "mcp-server/tools/profiles.py",
        "mcp-server/tools/stats.py",
    }
)

DISPATCHARR_V019_FEATURES_BATCH1_ADDED_FILES = frozenset(
    {
        "backend/dispatcharr_feature_gates.py",
        "backend/epg_grid_window.py",
        "backend/routers/stream_warning_exclusions.py",
        "backend/stream_control.py",
        "backend/stream_warning_exclusions.py",
        "frontend/src/components/ChannelProfilesListModal.startEmpty.test.tsx",
        "frontend/src/components/ChannelsPane.streamWarningExclusions.test.tsx",
        "frontend/src/components/M3UAccountDeleteDialog.test.tsx",
        "frontend/src/components/M3UAccountDeleteDialog.tsx",
        "frontend/src/components/settings/StreamWarningExclusionsSection.test.tsx",
        "frontend/src/components/settings/StreamWarningExclusionsSection.tsx",
        "frontend/src/components/tabs/ChannelStreamControls.test.tsx",
        "frontend/src/components/tabs/ChannelStreamControls.tsx",
        "frontend/src/components/tabs/GuideTab.window.test.tsx",
        "frontend/src/hooks/useStreamWarningExclusions.ts",
        "frontend/src/utils/guideWindow.ts",
        "frontend/src/utils/missingStreamsWarning.ts",
        "mcp-server/tests/test_2qhk4_create_channel_profile.py",
        "mcp-server/tests/test_g5leo_epg_grid_window.py",
        "mcp-server/tests/test_h7xxj1_delete_m3u_preview_count.py",
        "mcp-server/tests/test_hg8sd_live_stream_control.py",
        "mcp-server/tests/test_r8wd3_stream_warning_exclusions.py",
        "mcp-server/tools/stream_warning_exclusions.py",
    }
)


def _before_dispatcharr_v019_features_batch1(manifest):
    manifest = _before_m3u_delete_dialog_type_scale_owner(manifest)
    key = "dispatcharr_v019_features_batch1"
    update = manifest[key]
    assert update["base_commit"] == "5374fc1594c686c66376108b824d8f73b4cee94f"
    assert update["beads"] == [
        "enhancedchannelmanager-hg8sd",
        "enhancedchannelmanager-2qhk4",
        "enhancedchannelmanager-h7xxj.1",
        "enhancedchannelmanager-g5leo",
        "enhancedchannelmanager-r8wd3",
    ]
    assert update["version"] == "0.19.0-0005"
    assert update["previous_manifest_sha256"] == (
        "4afee100842cb27878da5d39370dee58bb265debf0e34380f6e85a36316b860b"
    )
    assert set(update["added_files"]) == DISPATCHARR_V019_FEATURES_BATCH1_ADDED_FILES
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == DISPATCHARR_V019_FEATURES_BATCH1_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_v019_features_batch1_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_v019_features_batch1(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "dispatcharr_v019_features_batch1"
    assert result[key] == manifest[key]


CODEQL_FULL_PR_ANALYSIS_AND_HARNESS_PIN_CHANGED_FILES = frozenset(
    VERSION_TOUCHPOINTS
)


def _before_codeql_full_pr_analysis_and_harness_pin(manifest):
    manifest = _before_dispatcharr_v019_features_batch1(manifest)
    key = "codeql_full_pr_analysis_and_harness_pin"
    update = manifest[key]
    assert update["base_commit"] == "ae43f1b13de7d1788bfcc9c396a2a492fea9675d"
    assert update["beads"] == [
        "enhancedchannelmanager-j14yr",
        "enhancedchannelmanager-h7xxj.3",
    ]
    assert update["version"] == "0.19.0-0004"
    assert update["previous_manifest_sha256"] == (
        "99c5df6450b3659d880525f5cee988fdf003a4eef8df8eaf6344425a707de725"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == CODEQL_FULL_PR_ANALYSIS_AND_HARNESS_PIN_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_codeql_full_pr_analysis_and_harness_pin_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_codeql_full_pr_analysis_and_harness_pin(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "codeql_full_pr_analysis_and_harness_pin"
    assert result[key] == manifest[key]


BOARD_PUBLISH_SCAN_AND_PR_SCAN_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_board_publish_scan_and_pr_scan(manifest):
    manifest = _before_codeql_full_pr_analysis_and_harness_pin(manifest)
    key = "board_publish_scan_and_pr_scan"
    update = manifest[key]
    assert update["base_commit"] == "13f5a765a3fb82fdc61f2f4c610b50460be52379"
    assert update["beads"] == [
        "enhancedchannelmanager-c0tw8",
        "enhancedchannelmanager-103my",
        "enhancedchannelmanager-f4ohc",
    ]
    assert update["version"] == "0.19.0-0003"
    assert update["previous_manifest_sha256"] == (
        "11c4589338d40432e00d00117bb11cc32aab2c9c29d979a6d81bd99ba25ad2b9"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == BOARD_PUBLISH_SCAN_AND_PR_SCAN_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_board_publish_scan_and_pr_scan_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_board_publish_scan_and_pr_scan(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "board_publish_scan_and_pr_scan"
    assert result[key] == manifest[key]


PROVIDER_HOSTNAME_COMMENT_SCRUB_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS) | {
    "backend/bandwidth_tracker.py",
    "backend/routers/stats.py",
    "frontend/src/components/M3UAccountModal.passwordHint.test.tsx",
    "frontend/src/components/tabs/StatsTab.test.tsx",
    "frontend/src/components/tabs/StatsTab.tsx",
    "frontend/src/types/index.ts",
}


def _before_provider_hostname_comment_scrub(manifest):
    manifest = _before_board_publish_scan_and_pr_scan(manifest)
    key = "provider_hostname_comment_scrub"
    update = manifest[key]
    assert update["base_commit"] == "9f7bd1e938ebcbf3202d2ca311dba680c335c8fa"
    assert update["beads"] == ["enhancedchannelmanager-ke3nf"]
    assert update["version"] == "0.19.0-0002"
    assert update["previous_manifest_sha256"] == (
        "a4429fcf5ebe9981b7dd830459945506f7d5e38da56433448292b01db8943027"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == PROVIDER_HOSTNAME_COMMENT_SCRUB_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_provider_hostname_comment_scrub_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_provider_hostname_comment_scrub(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "provider_hostname_comment_scrub"
    assert result[key] == manifest[key]


STATS_ROUTE_ERROR_TOAST_FIXTURE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_stats_route_error_toast_fixture(manifest):
    manifest = _before_provider_hostname_comment_scrub(manifest)
    key = "stats_route_error_toast_fixture"
    update = manifest[key]
    assert update["base_commit"] == "9496d27790359e3c9083bf8cd597568eb0068171"
    assert update["beads"] == ["enhancedchannelmanager-c4nd6"]
    assert update["version"] == "0.19.0-0001"
    assert update["previous_manifest_sha256"] == (
        "1773ccacbce66298f66f25be9b5bcc67f67bec8fcd2fdc3274cc3aca83b79439"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == STATS_ROUTE_ERROR_TOAST_FIXTURE_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stats_route_error_toast_fixture_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stats_route_error_toast_fixture(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "stats_route_error_toast_fixture"
    assert result[key] == manifest[key]


POST_RELEASE_0_18_2_BUILD_COUNTER_REOPEN_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_post_release_0_18_2_build_counter_reopen(manifest):
    manifest = _before_stats_route_error_toast_fixture(manifest)
    key = "post_release_0_18_2_build_counter_reopen"
    update = manifest[key]
    assert update["base_commit"] == "4f00536ed0c1a02787da969a3a1c9c5a872a7ca1"
    assert update["beads"] == ["enhancedchannelmanager-mbeah"]
    assert update["version"] == "0.19.0-0000"
    assert update["previous_manifest_sha256"] == (
        "e50868594639659a99935682d51b263c0940c7f351d3801d479eee17a53ee291"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == POST_RELEASE_0_18_2_BUILD_COUNTER_REOPEN_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_post_release_0_18_2_build_counter_reopen_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_post_release_0_18_2_build_counter_reopen(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "post_release_0_18_2_build_counter_reopen"
    assert result[key] == manifest[key]


RELEASE_0_18_2_VERSION_TOUCHPOINTS_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_release_0_18_2_version_touchpoints(manifest):
    manifest = _before_post_release_0_18_2_build_counter_reopen(manifest)
    key = "release_0_18_2_version_touchpoints"
    update = manifest[key]
    assert update["base_commit"] == "dc7f483779d9fa18ac7d61f4b84618618051f82d"
    assert update["beads"] == ["enhancedchannelmanager-mbeah"]
    assert update["version"] == "0.18.2"
    assert update["previous_manifest_sha256"] == (
        "29a0370bb3074f179e2362bc1d375b88b8d1ad4b0cb542536e6cd2843b57cbc0"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert set(update["changed_files"]) == RELEASE_0_18_2_VERSION_TOUCHPOINTS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_release_0_18_2_version_touchpoints_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_release_0_18_2_version_touchpoints(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "release_0_18_2_version_touchpoints"
    assert result[key] == manifest[key]


RELEASE_GATE_QUALITY_ALERT_SEVERITY_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_release_gate_quality_alert_severity(manifest):
    manifest = _before_release_0_18_2_version_touchpoints(manifest)
    key = "release_gate_quality_alert_severity"
    update = manifest[key]
    assert update["base_commit"] == "480d8198765df252200dfdbc1f460e13cdb6e451"
    assert update["beads"] == ["enhancedchannelmanager-n0ifn"]
    assert update["version"] == "0.18.2-0298"
    assert update["previous_manifest_sha256"] == (
        "4ecce24ec3e82e15a4f6feaa1b4b7c2589735a1703b032401046c519a6d4ac04"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == RELEASE_GATE_QUALITY_ALERT_SEVERITY_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_release_gate_quality_alert_severity_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_release_gate_quality_alert_severity(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "release_gate_quality_alert_severity"
    assert result[key] == manifest[key]


CONTRIBUTOR_GUIDANCE_TEST_DATA_RULE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_contributor_guidance_test_data_rule(manifest):
    manifest = _before_release_gate_quality_alert_severity(manifest)
    key = "contributor_guidance_test_data_rule"
    update = manifest[key]
    assert update["base_commit"] == "8b807344eb776f524e664445658b4a54f8f042d4"
    assert update["beads"] == ["enhancedchannelmanager-vc9zj"]
    assert update["version"] == "0.18.2-0297"
    assert update["previous_manifest_sha256"] == (
        "4cc36343226ee9e193d77ccda6de4c78524d0334bb6b23829a771fb017b4b64f"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == CONTRIBUTOR_GUIDANCE_TEST_DATA_RULE_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1311
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_contributor_guidance_test_data_rule_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_contributor_guidance_test_data_rule(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "contributor_guidance_test_data_rule"
    assert result[key] == manifest[key]


IMAGE_TEST_EXCLUSION_AND_FIXTURE_SCRUB_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)

IMAGE_TEST_EXCLUSION_AND_FIXTURE_SCRUB_ADDED_FILES = frozenset(
    {
        "mcp-server/.dockerignore",
    }
)


def _before_image_test_exclusion_and_fixture_scrub(manifest):
    manifest = _before_contributor_guidance_test_data_rule(manifest)
    key = "image_test_exclusion_and_fixture_scrub"
    update = manifest[key]
    assert update["base_commit"] == "3b640d4632a18def1d35e18c744b623bdbd1696b"
    assert update["beads"] == ["enhancedchannelmanager-9naez"]
    assert update["version"] == "0.18.2-0296"
    assert update["previous_manifest_sha256"] == (
        "ee187b5e5060984c448230b099ac7a1dac2436187736b6cbe62e003a9503ab07"
    )
    assert set(update["added_files"]) == IMAGE_TEST_EXCLUSION_AND_FIXTURE_SCRUB_ADDED_FILES
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == IMAGE_TEST_EXCLUSION_AND_FIXTURE_SCRUB_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1310
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_image_test_exclusion_and_fixture_scrub_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_image_test_exclusion_and_fixture_scrub(manifest)
    result = verifier.verify(ROOT, manifest)
    key = "image_test_exclusion_and_fixture_scrub"
    assert result[key] == manifest[key]


CLEANUP_ALREADY_DETACHED_CANCELLED_ROLLBACK_AND_XC_ID_SEGMENT_TESTS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_executor.py",
        "backend/services/event_sync_cleanup.py",
    }
)


def _before_cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests(
    manifest,
):
    manifest = _before_image_test_exclusion_and_fixture_scrub(manifest)
    key = "cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests"
    update = manifest[key]
    assert update["base_commit"] == "abcb8f4ccd19b7c2a0cfa93e0a0bbfca9cf21047"
    assert update["beads"] == [
        "enhancedchannelmanager-hgypa",
        "enhancedchannelmanager-fxcxk",
        "enhancedchannelmanager-oydgj",
    ]
    assert update["version"] == "0.18.2-0295"
    assert update["previous_manifest_sha256"] == (
        "e32391226d89e824708430ec6f313e816d32c407f52a405fe1737a3f93d01068"
    )
    assert update["added_files"] == []
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == CLEANUP_ALREADY_DETACHED_CANCELLED_ROLLBACK_AND_XC_ID_SEGMENT_TESTS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1310
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests"
    assert result[key] == manifest[key]


CLEANUP_UNCERTAIN_RESOLVE_TLS_SIDECAR_JOB_FORWARDING_APPLY_TIMEOUT_SESSION_SCOPE_GROUP_RENAME_STORED_CONFIG_TASKS_AND_PIN_COMMENTS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/dependencies.py",
        "backend/auth/mcp_capabilities.py",
        "backend/auth/routes.py",
        "backend/auth/tokens.py",
        "backend/channel_pipeline_engine.py",
        "backend/routers/channel_groups.py",
        "backend/routers/tasks.py",
        "backend/services/event_sync_cleanup.py",
        "backend/tls/subprocess_proxy.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/hooks/useChannelPipelineExecution.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/_safety_policy.py",
        "mcp-server/tools/channel_groups.py",
        "mcp-server/tools/channels.py",
        "mcp-server/tools/tasks.py",
    }
)

CLEANUP_UNCERTAIN_RESOLVE_TLS_SIDECAR_JOB_FORWARDING_APPLY_TIMEOUT_SESSION_SCOPE_GROUP_RENAME_STORED_CONFIG_TASKS_AND_PIN_COMMENTS_ADDED_FILES = frozenset(
    {
        "frontend/src/components/channelPipeline/ChannelPipelineTab.uncertainRollback.test.tsx",
        "mcp-server/tests/test_spdn1_rename_channel_group.py",
    }
)


def _before_cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments(
    manifest,
):
    manifest = _before_cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests(
        manifest
    )
    key = "cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments"
    update = manifest[key]
    assert update["base_commit"] == "d096f3aafb3c227400c777a52a9d2e41bc0c65f7"
    assert update["beads"] == [
        "enhancedchannelmanager-dhjgy",
        "enhancedchannelmanager-zj4jf",
        "enhancedchannelmanager-i98yv",
        "enhancedchannelmanager-ffarr",
        "enhancedchannelmanager-dpn7r",
        "enhancedchannelmanager-097r7",
        "enhancedchannelmanager-jzy5y",
        "enhancedchannelmanager-kx1z3",
        "enhancedchannelmanager-sn3la",
        "enhancedchannelmanager-uwwtp",
        "enhancedchannelmanager-spdn1",
        "enhancedchannelmanager-bof04",
        "enhancedchannelmanager-8mijk",
    ]
    assert update["version"] == "0.18.2-0294"
    assert update["previous_manifest_sha256"] == (
        "de30bb88a8683db563ea04675845deaf6a4e67049557bb2124ac02ed2b7ea7a7"
    )
    assert (
        set(update["added_files"])
        == CLEANUP_UNCERTAIN_RESOLVE_TLS_SIDECAR_JOB_FORWARDING_APPLY_TIMEOUT_SESSION_SCOPE_GROUP_RENAME_STORED_CONFIG_TASKS_AND_PIN_COMMENTS_ADDED_FILES
    )
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == CLEANUP_UNCERTAIN_RESOLVE_TLS_SIDECAR_JOB_FORWARDING_APPLY_TIMEOUT_SESSION_SCOPE_GROUP_RENAME_STORED_CONFIG_TASKS_AND_PIN_COMMENTS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1308
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments"
    assert result[key] == manifest[key]


TLS_PLAN_PAIR_FORWARDING_CLEANUP_ROLLBACK_RESUME_MCP_DIGEST_DELIVERY_SCOPE_AND_ACTION_PINS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/channel_pipeline_engine.py",
        "backend/models.py",
        "backend/routers/m3u_digest.py",
        "backend/services/event_sync_cleanup.py",
        "backend/tls/subprocess_proxy.py",
        "mcp-server/log_redaction.py",
        "mcp-server/tools/m3u.py",
        "mcp-server/tools/tasks.py",
    }
)

TLS_PLAN_PAIR_FORWARDING_CLEANUP_ROLLBACK_RESUME_MCP_DIGEST_DELIVERY_SCOPE_AND_ACTION_PINS_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_obyyh_http_client_logger_hierarchy.py"}
)


def _before_tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins(
    manifest,
):
    manifest = _before_cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments(
        manifest
    )
    key = "tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins"
    update = manifest[key]
    assert update["base_commit"] == "8b5a1a58277e3ab119fcdba7f8c5e1b16e3bcd1a"
    assert update["beads"] == [
        "enhancedchannelmanager-hjtln.28",
        "enhancedchannelmanager-hjtln.34",
        "enhancedchannelmanager-oqda9",
        "enhancedchannelmanager-obyyh",
        "enhancedchannelmanager-0wttx",
        "enhancedchannelmanager-00u4b",
        "enhancedchannelmanager-7dhkl",
        "enhancedchannelmanager-5oe0y",
    ]
    assert update["version"] == "0.18.2-0293"
    assert update["previous_manifest_sha256"] == (
        "761cec92c0697a48a57675bd3c0f273bd2be32114879e59678c62fefb097c487"
    )
    assert (
        set(update["added_files"])
        == TLS_PLAN_PAIR_FORWARDING_CLEANUP_ROLLBACK_RESUME_MCP_DIGEST_DELIVERY_SCOPE_AND_ACTION_PINS_ADDED_FILES
    )
    assert "changed_adaptation_reasons" not in update
    assert (
        set(update["changed_files"])
        == TLS_PLAN_PAIR_FORWARDING_CLEANUP_ROLLBACK_RESUME_MCP_DIGEST_DELIVERY_SCOPE_AND_ACTION_PINS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1307
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins"
    assert result[key] == manifest[key]


DATE_PLACEHOLDER_GLIBC_PARITY_HTTP_CLIENT_LOG_HIERARCHY_MCP_TASK_SCOPE_AND_MCP_DOCKERFILE_NOTE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "backend/date_placeholders.py",
        "backend/log_utils.py",
        "backend/routers/tasks.py",
        "backend/services/attribution_reconciler.py",
    }
)

MCP_DOCKERFILE_ADAPTATION_REASON = (
    "ADR-017 stable Alpine 3.24 release-qualified Python base alignment; later "
    "reviewed updates changed this file: pip_removal_update (0.18.2-0133) removes "
    "pip and the ensurepip seed wheel after the pip install, "
    "mcp_sqlite_floor_update (0.18.2-0186) adds the sqlite-libs floor, and "
    "alpine_vendor_fix_floors (0.18.2-0268) raises it to 3.54.1-r1 and adds the "
    "busybox 1.37.0-r35 floor"
)


def _before_date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note(
    manifest,
):
    manifest = _before_tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins(
        manifest
    )
    key = "date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note"
    update = manifest[key]
    assert update["base_commit"] == "50082ab2a626648e662d82aa825c9048b6b643bf"
    assert update["beads"] == [
        "enhancedchannelmanager-xvlbs",
        "enhancedchannelmanager-8wpwe",
        "enhancedchannelmanager-3gzsl",
        "enhancedchannelmanager-63yri",
        "enhancedchannelmanager-wmdcl",
        "enhancedchannelmanager-5i9kq",
        "enhancedchannelmanager-wf6dq.25",
        "enhancedchannelmanager-8mijk",
        "enhancedchannelmanager-560cv",
        "enhancedchannelmanager-2u1yb",
        "enhancedchannelmanager-l8f0j",
    ]
    assert update["version"] == "0.18.2-0292"
    assert update["previous_manifest_sha256"] == (
        "bbed88850b13117ed38dc25d9195882705998f48c1ed952f422e067a92c625c0"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == DATE_PLACEHOLDER_GLIBC_PARITY_HTTP_CLIENT_LOG_HIERARCHY_MCP_TASK_SCOPE_AND_MCP_DOCKERFILE_NOTE_CHANGED_FILES
    )
    # l8f0j corrects only the row's note; the Dockerfile's bytes are unchanged.
    assert set(update["changed_adaptation_reasons"]) == {"mcp-server/Dockerfile"}
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        prior_reason = update["changed_adaptation_reasons"].get(row["path"])
        if prior_reason is not None:
            assert row["adaptation_reason"] == MCP_DOCKERFILE_ADAPTATION_REASON
            assert prior_reason != row["adaptation_reason"]
            row = {**row, "adaptation_reason": prior_reason}
        previous["files"].append(row)
    assert len(previous["files"]) == 1307
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note"
    assert result[key] == manifest[key]


WEBDAV_MKCOL_FOLDERS_MCP_BULK_COMMIT_SCOPE_NOTIFICATION_ROUTE_M3U_CHANGES_AND_STATS_FOCUS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/__init__.py",
        "backend/auth/dependencies.py",
        "backend/auth/mcp_capabilities.py",
        "backend/cloud_storage/webdav_adapter.py",
        "backend/routers/channels.py",
        "backend/routers/notifications.py",
        "frontend/src/components/tabs/M3UChangesTab.css",
        "frontend/src/components/tabs/M3UChangesTab.test.tsx",
        "frontend/src/components/tabs/M3UChangesTab.tsx",
        "frontend/src/components/tabs/ProvidersPanel.tsx",
        "frontend/src/components/tabs/UserStatsPanel.tsx",
        "frontend/src/components/tabs/statsCharts.realRecharts.test.tsx",
        "mcp-server/tools/channels.py",
    }
)


def _before_webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus(
    manifest,
):
    manifest = _before_date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note(
        manifest
    )
    key = "webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus"
    update = manifest[key]
    assert update["base_commit"] == "245caaa23c599a4575d56e58ea1fdd88fdbdd931"
    assert update["beads"] == [
        "enhancedchannelmanager-45996",
        "enhancedchannelmanager-dfq2g",
        "enhancedchannelmanager-f2a14",
        "enhancedchannelmanager-met8h",
        "enhancedchannelmanager-pwx2l",
        "enhancedchannelmanager-2zyrk",
        "enhancedchannelmanager-ejh3k",
        "enhancedchannelmanager-rltz8",
        "enhancedchannelmanager-vs444",
        "enhancedchannelmanager-t1r7d",
        "enhancedchannelmanager-x4mom",
        "enhancedchannelmanager-dis93",
    ]
    assert update["version"] == "0.18.2-0291"
    assert update["previous_manifest_sha256"] == (
        "0788e3fdbc20e008b2f9cadb778e8adf11c7bef2138daffb1196a9aab1a6abb5"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == WEBDAV_MKCOL_FOLDERS_MCP_BULK_COMMIT_SCOPE_NOTIFICATION_ROUTE_M3U_CHANGES_AND_STATS_FOCUS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1307
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus"
    assert result[key] == manifest[key]


RESTART_GATE_BULK_COMMIT_REFUSAL_OPEN_FILE_CHECKSUM_REAL_WEBDAV_AND_IGNORED_BUILD_OUTPUT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/scripts/verify_test_deps.py",
        "backend/tasks/dbas_backup.py",
        "frontend/src/components/NotificationCenter.test.tsx",
        "frontend/src/components/NotificationCenter.tsx",
    }
)


def _before_restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output(
    manifest,
):
    manifest = _before_webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus(
        manifest
    )
    key = "restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output"
    update = manifest[key]
    assert update["base_commit"] == "95b5043a45b99a64239773542161da6ba09fcfcb"
    assert update["beads"] == [
        "enhancedchannelmanager-xv81s",
        "enhancedchannelmanager-e0hxz",
        "enhancedchannelmanager-zj5gx",
        "enhancedchannelmanager-uuwxd",
        "enhancedchannelmanager-eh1s2",
        "enhancedchannelmanager-ojsw3",
        "enhancedchannelmanager-jf9m3",
        "enhancedchannelmanager-c0fmc",
        "enhancedchannelmanager-qo0uj",
    ]
    assert update["version"] == "0.18.2-0290"
    assert update["previous_manifest_sha256"] == (
        "17af7f39dc4030e9b585e78e6304c7b3ddeaf078c5d1cde924918643dc8f00b0"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == RESTART_GATE_BULK_COMMIT_REFUSAL_OPEN_FILE_CHECKSUM_REAL_WEBDAV_AND_IGNORED_BUILD_OUTPUT_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1307
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output"
    assert result[key] == manifest[key]


PROBE_GATE_NOTICE_NAMES_ABORT_LOG_DOWNLOAD_REFUSALS_RESTORE_IDENTITY_SYNC_LOOKUP_OPEN_FILE_UPLOADS_AND_HARD_LINKS_ADDED_FILES = frozenset(
    {
        "frontend/src/components/ChannelsPane.probeNonAdmin.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.38uza.test.tsx",
        "frontend/src/services/api.savedBackupDownload.test.ts",
        "frontend/src/services/httpClient.abort.test.ts",
    }
)
PROBE_GATE_NOTICE_NAMES_ABORT_LOG_DOWNLOAD_REFUSALS_RESTORE_IDENTITY_SYNC_LOOKUP_OPEN_FILE_UPLOADS_AND_HARD_LINKS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/cloud_storage/dropbox_adapter.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/cloud_storage/s3_adapter.py",
        "backend/cloud_storage/types.py",
        "backend/cloud_storage/webdav_adapter.py",
        "backend/dbas/importers/ecm_settings.py",
        "backend/dbas/restore_contracts.py",
        "backend/routers/settings.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_sync_client.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/App.bulkCreateStaging.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelListItem.test.tsx",
        "frontend/src/components/ChannelListItem.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.test.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/components/SelectionActionBar.test.tsx",
        "frontend/src/components/SelectionActionBar.tsx",
        "frontend/src/components/StreamListItem.test.tsx",
        "frontend/src/components/StreamListItem.tsx",
        "frontend/src/components/settings/BackupRestoreSection.test.tsx",
        "frontend/src/components/settings/BackupRestoreSection.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/hooks/useCreatedChannelProfiles.test.ts",
        "frontend/src/hooks/useCreatedChannelProfiles.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/api.ts",
        "frontend/src/services/createdChannelProfiles.ts",
        "frontend/src/services/httpClient.ts",
        "frontend/src/types/editMode.ts",
    }
)


def _before_probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links(
    manifest,
):
    manifest = _before_restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output(
        manifest
    )
    key ="probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links"
    update = manifest[key]
    assert update["base_commit"] == "685e53b79a581e7dca702e50c63027af28693f01"
    assert update["beads"] == [
        "enhancedchannelmanager-n9vo6",
        "enhancedchannelmanager-6wmh5",
        "enhancedchannelmanager-4x5c9",
        "enhancedchannelmanager-iyl5r",
        "enhancedchannelmanager-38uza",
        "enhancedchannelmanager-b3rb4",
        "enhancedchannelmanager-wepg0",
        "enhancedchannelmanager-dn77m",
        "enhancedchannelmanager-qbk4t",
        "enhancedchannelmanager-yii02",
    ]
    assert update["version"] == "0.18.2-0289"
    assert update["previous_manifest_sha256"] == (
        "2971bcbd51f08e2cae7895155e3d61c6fad02b3f0bc6f6de1790f66a7dca2dc1"
    )
    assert (
        set(update["added_files"])
        == PROBE_GATE_NOTICE_NAMES_ABORT_LOG_DOWNLOAD_REFUSALS_RESTORE_IDENTITY_SYNC_LOOKUP_OPEN_FILE_UPLOADS_AND_HARD_LINKS_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == PROBE_GATE_NOTICE_NAMES_ABORT_LOG_DOWNLOAD_REFUSALS_RESTORE_IDENTITY_SYNC_LOOKUP_OPEN_FILE_UPLOADS_AND_HARD_LINKS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1303
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links"
    assert result[key] == manifest[key]


NON_ADMIN_CONTROLS_RESTORE_REFUSALS_UPSTREAM_STATUS_ONEDRIVE_PATCH_AND_M3U_URL_LOGIN_ADDED_FILES = frozenset(
    {
        "frontend/src/components/tabs/SettingsTab.probeControlsGate.test.tsx",
        "mcp-server/tests/test_ew4p6_restore_group_left_in_place.py",
    }
)
NON_ADMIN_CONTROLS_RESTORE_REFUSALS_UPSTREAM_STATUS_ONEDRIVE_PATCH_AND_M3U_URL_LOGIN_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/dbas/m3u_account_profiles.py",
        "backend/dispatcharr_client.py",
        "backend/m3u_pattern_credentials.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/cloud_targets.py",
        "backend/services/m3u_account_read.py",
        "frontend/src/App.tsx",
        "frontend/src/components/NotificationCenter.css",
        "frontend/src/components/NotificationCenter.test.tsx",
        "frontend/src/components/NotificationCenter.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login(
    manifest,
):
    manifest = _before_probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links(
        manifest
    )
    key = "non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login"
    update = manifest[key]
    assert update["base_commit"] == "627b9d5fdb17829f30a9be13a8b97b798712b531"
    assert update["beads"] == [
        "enhancedchannelmanager-er4mm",
        "enhancedchannelmanager-zczwm",
        "enhancedchannelmanager-ew4p6",
        "enhancedchannelmanager-6qem7",
        "enhancedchannelmanager-9bnrd",
        "enhancedchannelmanager-4upwh",
        "enhancedchannelmanager-xwmtp",
    ]
    assert update["version"] == "0.18.2-0288"
    assert update["previous_manifest_sha256"] == (
        "3e0f510301ff25ce63f719f7a06f6f8abcbe56493ff5f98ec06945576a5567e9"
    )
    assert (
        set(update["added_files"])
        == NON_ADMIN_CONTROLS_RESTORE_REFUSALS_UPSTREAM_STATUS_ONEDRIVE_PATCH_AND_M3U_URL_LOGIN_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == NON_ADMIN_CONTROLS_RESTORE_REFUSALS_UPSTREAM_STATUS_ONEDRIVE_PATCH_AND_M3U_URL_LOGIN_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1301
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login"
    assert result[key] == manifest[key]


def _before_non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles(
    manifest,
):
    manifest = _before_non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login(
        manifest
    )
    key = "non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles"
    update = manifest[key]
    assert update["base_commit"] == "7b522ee17195231e4d71acf25b7bc051edf3eac2"
    assert update["beads"] == [
        "enhancedchannelmanager-lkckr",
        "enhancedchannelmanager-saalv",
        "enhancedchannelmanager-3smia",
        "enhancedchannelmanager-owwh7",
    ]
    assert update["version"] == "0.18.2-0287"
    assert update["previous_manifest_sha256"] == (
        "295014b50d7d1eb650a2e82ceb097eebfba29f8cb77931ce643e986506dc78c7"
    )
    assert (
        set(update["added_files"])
        == NON_ADMIN_LOGIN_NOTICE_SYNC_EXCLUSION_ROLLBACK_REFUSAL_AND_LOCKED_STREAM_PROFILES_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == NON_ADMIN_LOGIN_NOTICE_SYNC_EXCLUSION_ROLLBACK_REFUSAL_AND_LOCKED_STREAM_PROFILES_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1299
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    key = "non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles"
    assert result[key] == manifest[key]


def _before_cloud_backup_providers_drive_id_and_upload_sessions(manifest):
    manifest = _before_non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles(
        manifest
    )
    key = "cloud_backup_providers_drive_id_and_upload_sessions"
    update = manifest[key]
    assert update["base_commit"] == "885f79a178c12ad7e8ac05b54221d3f290fba7ab"
    assert update["beads"] == [
        "enhancedchannelmanager-9buo8",
        "enhancedchannelmanager-td9iy",
        "enhancedchannelmanager-hqn9c",
        "enhancedchannelmanager-0mr9t",
        "enhancedchannelmanager-nponj",
    ]
    assert update["version"] == "0.18.2-0286"
    assert update["previous_manifest_sha256"] == (
        "bb28a70216fac2eaf6860587c08c50fd53da73e773c9988f306b8556ec8c665d"
    )
    assert (
        set(update["added_files"])
        == CLOUD_BACKUP_PROVIDERS_DRIVE_ID_AND_UPLOAD_SESSIONS_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == CLOUD_BACKUP_PROVIDERS_DRIVE_ID_AND_UPLOAD_SESSIONS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1298
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cloud_backup_providers_drive_id_and_upload_sessions_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cloud_backup_providers_drive_id_and_upload_sessions(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["cloud_backup_providers_drive_id_and_upload_sessions"]
        == manifest["cloud_backup_providers_drive_id_and_upload_sessions"]
    )


def _before_compound_conditions_download_links_user_profile_remap_and_admin_writes(
    manifest,
):
    manifest = _before_cloud_backup_providers_drive_id_and_upload_sessions(manifest)
    key = "compound_conditions_download_links_user_profile_remap_and_admin_writes"
    update = manifest[key]
    assert update["base_commit"] == "fe4934b7d9134dbdb37f8a763ce4ec1fda11143a"
    assert update["beads"] == [
        "enhancedchannelmanager-zduak",
        "enhancedchannelmanager-jv882",
        "enhancedchannelmanager-z3dju",
        "enhancedchannelmanager-v24bg",
        "enhancedchannelmanager-5k016",
    ]
    assert update["version"] == "0.18.2-0285"
    assert update["previous_manifest_sha256"] == (
        "3ec3c790b834402aad9ca1c7c9e21e822e959f79d74a4ffef030f50098fbfbbf"
    )
    assert (
        set(update["added_files"])
        == COMPOUND_CONDITIONS_DOWNLOAD_LINKS_USER_PROFILE_REMAP_AND_ADMIN_WRITES_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == COMPOUND_CONDITIONS_DOWNLOAD_LINKS_USER_PROFILE_REMAP_AND_ADMIN_WRITES_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1294
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_compound_conditions_download_links_user_profile_remap_and_admin_writes_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_compound_conditions_download_links_user_profile_remap_and_admin_writes(
        manifest
    )
    result = verifier.verify(ROOT, manifest)
    assert (
        result["compound_conditions_download_links_user_profile_remap_and_admin_writes"]
        == manifest["compound_conditions_download_links_user_profile_remap_and_admin_writes"]
    )


DISPATCHARR_035_ADMIN_WRITES_AND_PROFILE_RESTORE_ADDED_FILES = frozenset(
    {
        "backend/dbas/dispatcharr_validation.py",
        "backend/dbas/m3u_account_profiles.py",
        "backend/group_delete_refusals.py",
        "backend/logo_upload_errors.py",
        "backend/m3u_locked_account.py",
        "backend/m3u_pattern_credentials.py",
        "frontend/src/components/RestoreCompleteSummary.56kbr.test.tsx",
        "frontend/src/components/ScheduledTasksSection.nonAdmin.test.tsx",
        "frontend/src/utils/logoUpload.test.ts",
        "frontend/src/utils/logoUpload.ts",
    }
)
DISPATCHARR_035_ADMIN_WRITES_AND_PROFILE_RESTORE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/__init__.py",
        "backend/auth/dependencies.py",
        "backend/channel_group_delete.py",
        "backend/channel_pipeline_executor.py",
        "backend/credential_sentinel.py",
        "backend/dbas/importers/groups_profiles.py",
        "backend/dbas/importers/logos.py",
        "backend/dbas/importers/m3u_accounts.py",
        "backend/dbas/importers/settings_agents.py",
        "backend/dbas/importers/users.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/dbas/retention.py",
        "backend/dispatcharr_client.py",
        "backend/log_utils.py",
        "backend/routers/__init__.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channels.py",
        "backend/routers/epg.py",
        "backend/routers/event_sync_aliases.py",
        "backend/routers/m3u.py",
        "backend/routers/profiles.py",
        "backend/routers/stats.py",
        "backend/routers/stream_stats.py",
        "backend/routers/tasks.py",
        "backend/safe_regex.py",
        "backend/services/profile_reconcile.py",
        "backend/tasks/yaml_backup.py",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/LogoModal.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/components/ScheduledTasksSection.tsx",
        "frontend/src/components/TaskEditorModal.dataRetention.test.tsx",
        "frontend/src/components/TaskEditorModal.tsx",
        "frontend/src/components/settings/EventSyncTeamAliasesSection.test.tsx",
        "frontend/src/components/settings/EventSyncTeamAliasesSection.tsx",
        "frontend/src/components/tabs/EPGManagerTab.test.tsx",
        "frontend/src/components/tabs/EPGManagerTab.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/components/tabs/StatsTab.test.tsx",
        "frontend/src/components/tabs/StatsTab.tsx",
        "frontend/src/services/api.ts",
        "mcp-server/log_redaction.py",
    }
)


def _before_dispatcharr_035_admin_writes_and_profile_restore(manifest):
    manifest = _before_compound_conditions_download_links_user_profile_remap_and_admin_writes(
        manifest
    )
    key = "dispatcharr_035_admin_writes_and_profile_restore"
    update = manifest[key]
    assert update["base_commit"] == "06957e67ee37201330fd3b273704433648a1f67c"
    assert update["beads"] == [
        "enhancedchannelmanager-gb50p",
        "enhancedchannelmanager-shx57",
        "enhancedchannelmanager-vo5br",
        "enhancedchannelmanager-56kbr",
        "enhancedchannelmanager-pge24",
        "enhancedchannelmanager-dfg1k",
        "enhancedchannelmanager-c69c5",
        "enhancedchannelmanager-wh220",
        "enhancedchannelmanager-iu79c",
        "enhancedchannelmanager-a0ifh",
        "enhancedchannelmanager-suwcv",
        "enhancedchannelmanager-j15fw",
        "enhancedchannelmanager-vrjwg",
        "enhancedchannelmanager-ke9lo",
        "enhancedchannelmanager-vgbwm",
        "enhancedchannelmanager-otahr",
    ]
    assert update["version"] == "0.18.2-0284"
    assert update["previous_manifest_sha256"] == (
        "47605b8dd27cf229bcbf87b8cdbbbf95ce5492cba9baea18bf8ebfdd88156167"
    )
    assert set(update["added_files"]) == DISPATCHARR_035_ADMIN_WRITES_AND_PROFILE_RESTORE_ADDED_FILES
    assert (
        set(update["changed_files"])
        == DISPATCHARR_035_ADMIN_WRITES_AND_PROFILE_RESTORE_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1284
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_035_admin_writes_and_profile_restore_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_035_admin_writes_and_profile_restore(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["dispatcharr_035_admin_writes_and_profile_restore"]
        == manifest["dispatcharr_035_admin_writes_and_profile_restore"]
    )


SETTINGS_ADMIN_GATE_BACKUP_SIDECARS_AND_UPSTREAM_STATUS_ADDED_FILES = frozenset(
    {
        "backend/settings_field_labels.py",
        "frontend/src/components/tabs/SettingsTab.adminOnlySettings.test.tsx",
        "mcp-server/tests/test_69z37_m3u_priority_refusal.py",
    }
)
SETTINGS_ADMIN_GATE_BACKUP_SIDECARS_AND_UPSTREAM_STATUS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_webhook.py",
        "backend/channel_pipeline_executor.py",
        "backend/dbas/importers/logos.py",
        "backend/dbas/retention.py",
        "backend/dispatcharr_client.py",
        "backend/log_utils.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/settings.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/dbas_sync_client.py",
        "frontend/src/components/ProfileConflictReviewModal.css",
        "frontend/src/components/StickySectionNav.test.tsx",
        "frontend/src/components/StickySectionNav.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/components/tabs/M3UManagerTab.tsx",
        "frontend/src/components/tabs/SettingsTab.timezoneControl.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/hooks/useChannelPipelineExecution.test.ts",
        "frontend/src/hooks/useChannelPipelineExecution.ts",
        "frontend/src/services/channelPipelineApi.ts",
        "mcp-server/log_redaction.py",
        "mcp-server/tools/m3u.py",
    }
)


def _before_settings_admin_gate_backup_sidecars_and_upstream_status(manifest):
    manifest = _before_dispatcharr_035_admin_writes_and_profile_restore(manifest)
    key = "settings_admin_gate_backup_sidecars_and_upstream_status"
    update = manifest[key]
    assert update["base_commit"] == "a60857ad5af0edb602173c49f2ca82f2a305f902"
    assert update["beads"] == [
        "enhancedchannelmanager-73rsh",
        "enhancedchannelmanager-rd8k1",
        "enhancedchannelmanager-r7glh",
        "enhancedchannelmanager-xgp4y",
        "enhancedchannelmanager-pdkke",
        "enhancedchannelmanager-70yrj",
        "enhancedchannelmanager-7vyvv",
        "enhancedchannelmanager-rfi5g",
        "enhancedchannelmanager-eskiw",
        "enhancedchannelmanager-joe9v",
        "enhancedchannelmanager-wmmrm",
        "enhancedchannelmanager-69z37",
        "enhancedchannelmanager-bx56s",
        "enhancedchannelmanager-x2hdi",
    ]
    assert update["version"] == "0.18.2-0283"
    assert update["previous_manifest_sha256"] == (
        "dccd07b6b7a5074b0af80c1ec79bd21b9b77b48c334ada4794677b92b026e44c"
    )
    assert (
        set(update["added_files"])
        == SETTINGS_ADMIN_GATE_BACKUP_SIDECARS_AND_UPSTREAM_STATUS_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == SETTINGS_ADMIN_GATE_BACKUP_SIDECARS_AND_UPSTREAM_STATUS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1281
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_settings_admin_gate_backup_sidecars_and_upstream_status_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_settings_admin_gate_backup_sidecars_and_upstream_status(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["settings_admin_gate_backup_sidecars_and_upstream_status"]
        == manifest["settings_admin_gate_backup_sidecars_and_upstream_status"]
    )


CLOUD_LISTING_REDACTION_PARITY_AND_TIMING_GUARDS_ADDED_FILES = frozenset(
    {
        "frontend/src/components/settings/DigestPatternList.test.tsx",
        "mcp-server/tests/test_f88y3_41_registered_store.py",
    }
)
CLOUD_LISTING_REDACTION_PARITY_AND_TIMING_GUARDS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_webhook.py",
        "backend/auth/routes.py",
        "backend/channel_pipeline_executor.py",
        "backend/cloud_storage/dropbox_adapter.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/credential_sentinel.py",
        "backend/dbas/preflight.py",
        "backend/dbas/retention.py",
        "backend/log_utils.py",
        "backend/obfuscate.py",
        "backend/regex_lint.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/tasks.py",
        "backend/safe_regex.py",
        "backend/task_engine.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/m3u_digest.py",
        "backend/tls/acme_client.py",
        "backend/tls/storage.py",
        "frontend/src/components/StreamDedupModal.test.tsx",
        "frontend/src/components/StreamDedupModal.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/settings/AlertMethodModal.test.tsx",
        "frontend/src/components/settings/AlertMethodModal.tsx",
        "frontend/src/components/settings/DigestPatternList.tsx",
        "frontend/src/utils/regexEscape.ts",
        "mcp-server/log_redaction.py",
    }
)


def _before_cloud_listing_redaction_parity_and_timing_guards(manifest):
    manifest = _before_settings_admin_gate_backup_sidecars_and_upstream_status(manifest)
    key = "cloud_listing_redaction_parity_and_timing_guards"
    update = manifest[key]
    assert update["base_commit"] == "1e64e56cb140327ce9b4669c057ce309f61a7341"
    assert update["beads"] == [
        "enhancedchannelmanager-0o3kq",
        "enhancedchannelmanager-ine6c",
        "enhancedchannelmanager-vqnrh",
        "enhancedchannelmanager-bc8fz",
        "enhancedchannelmanager-poaft",
        "enhancedchannelmanager-f88y3.39",
        "enhancedchannelmanager-f88y3.41",
        "enhancedchannelmanager-f88y3.18",
        "enhancedchannelmanager-f88y3.25",
        "enhancedchannelmanager-0m06f.7.3",
        "enhancedchannelmanager-wf6dq.16",
        "enhancedchannelmanager-bov0q",
        "enhancedchannelmanager-h6iu8.2",
        "enhancedchannelmanager-i3pzd",
        "enhancedchannelmanager-bkhf7",
        "enhancedchannelmanager-ip0eg",
        "enhancedchannelmanager-ka3qx",
    ]
    assert update["version"] == "0.18.2-0282"
    assert update["previous_manifest_sha256"] == (
        "6119ec638e813f343a87024aed3df298e7144433436e77d5b2aa2229ee2f6219"
    )
    assert (
        set(update["added_files"])
        == CLOUD_LISTING_REDACTION_PARITY_AND_TIMING_GUARDS_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == CLOUD_LISTING_REDACTION_PARITY_AND_TIMING_GUARDS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1279
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cloud_listing_redaction_parity_and_timing_guards_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cloud_listing_redaction_parity_and_timing_guards(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["cloud_listing_redaction_parity_and_timing_guards"]
        == manifest["cloud_listing_redaction_parity_and_timing_guards"]
    )


CLOUD_RETENTION_LOG_MASKING_SETTINGS_GATE_AND_SMTP_EHLO_ADDED_FILES = frozenset(
    {
        "frontend/src/components/SettingsModal.loadRace.test.tsx",
        "mcp-server/tests/test_vphun_cloud_target_write_refusal.py",
    }
)
CLOUD_RETENTION_LOG_MASKING_SETTINGS_GATE_AND_SMTP_EHLO_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/routes.py",
        "backend/cloud_storage/dropbox_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/cloud_storage/s3_adapter.py",
        "backend/cloud_storage/upload_security.py",
        "backend/dbas/retention.py",
        "backend/exit_diagnostics.py",
        "backend/log_utils.py",
        "backend/obfuscate.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/settings.py",
        "backend/security/smtp_outbound.py",
        "backend/security/ssrf.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_sync.py",
        "frontend/src/components/SettingsModal.css",
        "frontend/src/components/SettingsModal.tsx",
        "frontend/src/components/StreamDedupModal.test.tsx",
        "frontend/src/components/StreamDedupModal.tsx",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
        "frontend/src/components/settings/mcpToolCategories.test.ts",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "mcp-server/log_redaction.py",
        "mcp-server/tools/cloud_targets.py",
    }
)


def _before_cloud_retention_log_masking_settings_gate_and_smtp_ehlo(manifest):
    manifest = _before_cloud_listing_redaction_parity_and_timing_guards(manifest)
    key = "cloud_retention_log_masking_settings_gate_and_smtp_ehlo"
    update = manifest[key]
    assert update["base_commit"] == "e945e3df44ee431c0a0f0cfe7109bddd1ee6eece"
    assert update["beads"] == [
        "enhancedchannelmanager-txqxu",
        "enhancedchannelmanager-n8c5i",
        "enhancedchannelmanager-jg3qf",
        "enhancedchannelmanager-3nwcs",
        "enhancedchannelmanager-wntmc",
        "enhancedchannelmanager-umbcx",
        "enhancedchannelmanager-fp9p1",
        "enhancedchannelmanager-uue87",
        "enhancedchannelmanager-vphun",
        "enhancedchannelmanager-tkqg0",
        "enhancedchannelmanager-3an9o",
        "enhancedchannelmanager-f88y3.38",
        "enhancedchannelmanager-f88y3.40",
        "enhancedchannelmanager-f88y3.36",
        "enhancedchannelmanager-fa44h",
        "enhancedchannelmanager-phnto",
        "enhancedchannelmanager-b423d",
        "enhancedchannelmanager-bad4o",
        "enhancedchannelmanager-ytst7",
        "enhancedchannelmanager-bfj0o",
    ]
    assert update["version"] == "0.18.2-0281"
    assert update["previous_manifest_sha256"] == (
        "bcb0b1ce4a7c3245808cdf70b5857d000afc5cb0ea4b7a0dbebd221e6943b8dc"
    )
    assert (
        set(update["added_files"])
        == CLOUD_RETENTION_LOG_MASKING_SETTINGS_GATE_AND_SMTP_EHLO_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == CLOUD_RETENTION_LOG_MASKING_SETTINGS_GATE_AND_SMTP_EHLO_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1277
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cloud_retention_log_masking_settings_gate_and_smtp_ehlo_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cloud_retention_log_masking_settings_gate_and_smtp_ehlo(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["cloud_retention_log_masking_settings_gate_and_smtp_ehlo"]
        == manifest["cloud_retention_log_masking_settings_gate_and_smtp_ehlo"]
    )


M3U_HISTORY_SMTP_CLOSE_SYNC_REBIND_AND_BACKUP_PATHS_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261225_1300_0070_m3u_account_baseline_server_changed.py",
        "backend/cloud_storage/remote_path.py",
        "frontend/src/components/DummyEPGProfileModal.test.tsx",
        "frontend/src/components/DummyEPGSourceModal.test.tsx",
        "frontend/src/hooks/useResetWhenChanged.test.tsx",
        "frontend/src/hooks/useResetWhenChanged.ts",
        "frontend/src/test/utils/dialogOpenRace.ts",
        "mcp-server/tests/test_so7fl_sync_target_write_refusal.py",
        "mcp-server/tools/_mcp_refusal.py",
    }
)
M3U_HISTORY_SMTP_CLOSE_SYNC_REBIND_AND_BACKUP_PATHS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_smtp.py",
        "backend/auth/routes.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/config.py",
        "backend/credential_sentinel.py",
        "backend/m3u_change_detector.py",
        "backend/models.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/m3u.py",
        "backend/routers/settings.py",
        "backend/routers/sync_targets.py",
        "backend/security/smtp_outbound.py",
        "backend/tasks/cleanup.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/dbas_sync_engine.py",
        "backend/tasks/m3u_digest.py",
        "backend/tasks/m3u_refresh.py",
        "frontend/src/components/DummyEPGProfileModal.tsx",
        "frontend/src/components/DummyEPGSourceModal.tsx",
        "frontend/src/components/ProfileConflictReviewModal.test.tsx",
        "frontend/src/components/ProfileConflictReviewModal.tsx",
        "frontend/src/components/settings/CloudTargetEditor.test.tsx",
        "frontend/src/components/settings/CloudTargetEditor.tsx",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
        "frontend/src/components/settings/mcpToolCategories.test.ts",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/components/tabs/EPGManagerTab.test.tsx",
        "frontend/src/components/tabs/EPGManagerTab.tsx",
        "mcp-server/tests/test_g1aw4_sync_target_base_url_redaction.py",
        "mcp-server/tools/m3u.py",
        "mcp-server/tools/sync_targets.py",
    }
)


def _before_m3u_history_smtp_close_sync_rebind_and_backup_paths(manifest):
    manifest = _before_cloud_retention_log_masking_settings_gate_and_smtp_ehlo(manifest)
    key = "m3u_history_smtp_close_sync_rebind_and_backup_paths"
    update = manifest[key]
    assert update["base_commit"] == "33d3c7156777287624fd4671197d213f47335976"
    assert update["beads"] == [
        "enhancedchannelmanager-s9k0z",
        "enhancedchannelmanager-rcp3k",
        "enhancedchannelmanager-c6e0u",
        "enhancedchannelmanager-kvrpd",
        "enhancedchannelmanager-v6i92",
        "enhancedchannelmanager-t68y7",
        "enhancedchannelmanager-so7fl",
        "enhancedchannelmanager-veo8w",
        "enhancedchannelmanager-05lmu",
        "enhancedchannelmanager-zq888",
        "enhancedchannelmanager-v3h1u",
        "enhancedchannelmanager-rd8id",
        "enhancedchannelmanager-uzoii",
        "enhancedchannelmanager-nk7se",
        "enhancedchannelmanager-e5inp",
    ]
    assert update["version"] == "0.18.2-0280"
    assert update["previous_manifest_sha256"] == (
        "775aa22f9be18ec78f999296aa30aaa5ad9b68b9a8618a2c260a53d7b03df243"
    )
    assert (
        set(update["added_files"])
        == M3U_HISTORY_SMTP_CLOSE_SYNC_REBIND_AND_BACKUP_PATHS_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == M3U_HISTORY_SMTP_CLOSE_SYNC_REBIND_AND_BACKUP_PATHS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1268
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_history_smtp_close_sync_rebind_and_backup_paths_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_history_smtp_close_sync_rebind_and_backup_paths(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["m3u_history_smtp_close_sync_rebind_and_backup_paths"]
        == manifest["m3u_history_smtp_close_sync_rebind_and_backup_paths"]
    )


OUTBOUND_RANGES_LOG_SCRUB_SYNC_MOVE_AND_RESTORE_REPORT_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261225_1200_0069_sync_target_destination_unconfirmed.py",
        "mcp-server/tests/test_lpx5d_sync_target_move_confirmation.py",
        "mcp-server/tests/test_naqpa_m3u_create_delete_refusal.py",
    }
)
OUTBOUND_RANGES_LOG_SCRUB_SYNC_MOVE_AND_RESTORE_REPORT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_smtp.py",
        "backend/auth/routes.py",
        "backend/channel_stats_subscriber.py",
        "backend/cloud_storage/dropbox_adapter.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/cloud_storage/s3_adapter.py",
        "backend/cloud_storage/upload_security.py",
        "backend/cloud_storage/webdav_adapter.py",
        "backend/credential_sentinel.py",
        "backend/dbas/destination_read.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/importers/ecm_settings.py",
        "backend/dbas/importers/m3u_accounts.py",
        "backend/dbas/placeholder_rebind.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/dispatcharr_client.py",
        "backend/emby_client.py",
        "backend/export_models.py",
        "backend/jellyfin_client.py",
        "backend/media_connection_errors.py",
        "backend/obfuscate.py",
        "backend/plex_client.py",
        "backend/routers/settings.py",
        "backend/routers/sync_targets.py",
        "backend/security/ssrf.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync.py",
        "frontend/src/components/DbasRestoreModal.test.tsx",
        "frontend/src/components/DbasRestoreSavedModal.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.kuul9.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/components/settings/SyncTargetsCard.css",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
        "frontend/src/components/settings/mcpToolCategories.test.ts",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/services/api.ts",
        "frontend/src/utils/restorePreview.test.ts",
        "frontend/src/utils/restorePreview.ts",
        "mcp-server/tools/m3u.py",
        "mcp-server/tools/sync_targets.py",
    }
)


def _before_outbound_ranges_log_scrub_sync_move_and_restore_report(manifest):
    manifest = _before_m3u_history_smtp_close_sync_rebind_and_backup_paths(manifest)
    key = "outbound_ranges_log_scrub_sync_move_and_restore_report"
    update = manifest[key]
    assert update["base_commit"] == "2c8878e35d51cf2e8b4a6213509b6477aab8780e"
    assert update["beads"] == [
        "enhancedchannelmanager-xvtb4",
        "enhancedchannelmanager-ws3fa",
        "enhancedchannelmanager-ptzqs",
        "enhancedchannelmanager-73dgw",
        "enhancedchannelmanager-uhk8o",
        "enhancedchannelmanager-ezpzc",
        "enhancedchannelmanager-nv4c0",
        "enhancedchannelmanager-mqxyj",
        "enhancedchannelmanager-wgxmj",
        "enhancedchannelmanager-iuq84",
        "enhancedchannelmanager-lpx5d",
        "enhancedchannelmanager-naqpa",
        "enhancedchannelmanager-9bspb",
    ]
    assert update["version"] == "0.18.2-0279"
    assert update["previous_manifest_sha256"] == (
        "f334a2f966d590fc0eb1e1326ee0f7c1a636a83116d1868ca182e6657106eb4f"
    )
    assert (
        set(update["added_files"])
        == OUTBOUND_RANGES_LOG_SCRUB_SYNC_MOVE_AND_RESTORE_REPORT_ADDED_FILES
    )
    assert (
        set(update["changed_files"])
        == OUTBOUND_RANGES_LOG_SCRUB_SYNC_MOVE_AND_RESTORE_REPORT_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1265
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_outbound_ranges_log_scrub_sync_move_and_restore_report_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_outbound_ranges_log_scrub_sync_move_and_restore_report(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["outbound_ranges_log_scrub_sync_move_and_restore_report"]
        == manifest["outbound_ranges_log_scrub_sync_move_and_restore_report"]
    )


M3U_URL_MASK_MCP_SHAPE_AND_GUIDES_ADDED_FILES = frozenset(
    {
        "frontend/src/components/M3UAccountModal.serverUrlHint.test.tsx",
        "mcp-server/tests/test_lp8jp_update_m3u_account_contract.py",
    }
)
M3U_URL_MASK_MCP_SHAPE_AND_GUIDES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/m3u.py",
        "backend/services/m3u_account_read.py",
        "frontend/src/components/M3UAccountModal.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/types/index.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/m3u.py",
    }
)


def _before_m3u_url_mask_mcp_shape_and_guides(manifest):
    manifest = _before_outbound_ranges_log_scrub_sync_move_and_restore_report(manifest)
    key = "m3u_url_mask_mcp_shape_and_guides"
    update = manifest[key]
    assert update["base_commit"] == "c94c2e98e2169f76fd237531a250d28a0959c669"
    assert update["beads"] == [
        "enhancedchannelmanager-nlea5",
        "enhancedchannelmanager-5ke10",
        "enhancedchannelmanager-lp8jp",
        "enhancedchannelmanager-4uyrg",
    ]
    assert update["version"] == "0.18.2-0278"
    assert update["previous_manifest_sha256"] == (
        "484c01b0b03622db490e0f8bb5b84a581b549026ddfc45b7e15367805214aa67"
    )
    assert set(update["added_files"]) == M3U_URL_MASK_MCP_SHAPE_AND_GUIDES_ADDED_FILES
    assert (
        set(update["changed_files"]) == M3U_URL_MASK_MCP_SHAPE_AND_GUIDES_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1263
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_url_mask_mcp_shape_and_guides_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_url_mask_mcp_shape_and_guides(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["m3u_url_mask_mcp_shape_and_guides"]
        == manifest["m3u_url_mask_mcp_shape_and_guides"]
    )


def _before_outbound_upload_hardening(manifest):
    manifest = _before_m3u_url_mask_mcp_shape_and_guides(manifest)
    key = "outbound_upload_hardening"
    update = manifest[key]
    assert update["base_commit"] == "12af28e9513848e86cca83c62b3c8b647f15ca41"
    assert update["beads"] == [
        "enhancedchannelmanager-nnqqz",
        "enhancedchannelmanager-313r6",
        "enhancedchannelmanager-w6nrx",
        "enhancedchannelmanager-hdhms",
    ]
    assert update["version"] == "0.18.2-0277"
    assert update["previous_manifest_sha256"] == (
        "0d59ffba094be6f65c3a615f4910f186f45e47ef4e978a7f8d1017e8223132de"
    )
    assert set(update["added_files"]) == OUTBOUND_UPLOAD_HARDENING_ADDED_FILES
    assert set(update["changed_files"]) == OUTBOUND_UPLOAD_HARDENING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1262
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_outbound_upload_hardening_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_outbound_upload_hardening(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["outbound_upload_hardening"] == manifest["outbound_upload_hardening"]


RESTORE_WORDING_AND_REFUSAL_TEXT_ADDED_FILES = frozenset(
    {
        "backend/safe_detail.py",
        "frontend/src/components/RestoreCompleteSummary.0276.test.tsx",
    }
)
RESTORE_WORDING_AND_REFUSAL_TEXT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_ntfy.py",
        "backend/alert_methods_webhook.py",
        "backend/cloud_storage/gdrive_adapter.py",
        "backend/cloud_storage/s3_adapter.py",
        "backend/cloud_storage/upload_security.py",
        "backend/cloud_storage/webdav_adapter.py",
        "backend/credential_sentinel.py",
        "backend/dbas/importers/alert_methods.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/placeholder_rebind.py",
        "backend/dbas/preflight.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/routers/settings.py",
        "backend/security/ssrf.py",
        "backend/stream_prober.py",
        "backend/stream_user_agent.py",
        "backend/tasks/black_screen_scan.py",
        "backend/tasks/playback_probe.py",
        "frontend/src/components/CredentialReentryNotice.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/services/api.ts",
    }
)


def _before_restore_wording_and_refusal_text(manifest):
    manifest = _before_outbound_upload_hardening(manifest)
    key = "restore_wording_and_refusal_text"
    update = manifest[key]
    assert update["base_commit"] == "ecb238900cc3fba3720bcfa5d5026c650c8a1f16"
    assert update["beads"] == [
        "enhancedchannelmanager-5z0l7",
        "enhancedchannelmanager-dyxdz",
        "enhancedchannelmanager-lbkez",
        "enhancedchannelmanager-54kos",
    ]
    assert update["version"] == "0.18.2-0276"
    assert update["previous_manifest_sha256"] == (
        "a16513aa027195a8cc029ee59d74c7fbf2f78b7c06625da50c734ab1e782ca96"
    )
    assert set(update["added_files"]) == RESTORE_WORDING_AND_REFUSAL_TEXT_ADDED_FILES
    assert set(update["changed_files"]) == RESTORE_WORDING_AND_REFUSAL_TEXT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1260
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restore_wording_and_refusal_text_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restore_wording_and_refusal_text(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["restore_wording_and_refusal_text"]
        == manifest["restore_wording_and_refusal_text"]
    )


OPERATOR_TEXT_AND_LOG_HYGIENE_ADDED_FILES = frozenset(
    {
        "backend/credential_echo.py",
        "mcp-server/tests/test_evoj1_http_client_log_redaction.py",
    }
)
OPERATOR_TEXT_AND_LOG_HYGIENE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/log_utils.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/sync_targets.py",
        "backend/security/ssrf.py",
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
        "backend/tasks/black_screen_scan.py",
        "backend/tasks/playback_probe.py",
        "mcp-server/log_redaction.py",
        "mcp-server/tools/cloud_targets.py",
    }
)


def _before_operator_text_and_log_hygiene(manifest):
    manifest = _before_restore_wording_and_refusal_text(manifest)
    key = "operator_text_and_log_hygiene"
    update = manifest[key]
    assert update["base_commit"] == "fc8edd75e05895dbfd1e82cbf7dbdef2f34c2ae0"
    assert update["beads"] == [
        "enhancedchannelmanager-sfmql",
        "enhancedchannelmanager-evoj1",
        "enhancedchannelmanager-bj3ns",
        "enhancedchannelmanager-2vnvb",
    ]
    assert update["version"] == "0.18.2-0275"
    assert update["previous_manifest_sha256"] == (
        "571d45a1c44b460b4fa44088f85870de949b938782f04be4bce6b506987e745b"
    )
    assert set(update["added_files"]) == OPERATOR_TEXT_AND_LOG_HYGIENE_ADDED_FILES
    assert set(update["changed_files"]) == OPERATOR_TEXT_AND_LOG_HYGIENE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1258
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_operator_text_and_log_hygiene_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_operator_text_and_log_hygiene(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["operator_text_and_log_hygiene"]
        == manifest["operator_text_and_log_hygiene"]
    )


OUTBOUND_DESTINATION_VALIDATION_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_er5p5_sync_target_base_url_backslash.py"}
)
OUTBOUND_DESTINATION_VALIDATION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_ntfy.py",
        "backend/config.py",
        "backend/dbas/importers/epg_sources.py",
        "backend/dbas/restore_contracts.py",
        "backend/routers/sync_targets.py",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
        "frontend/src/services/api.ts",
        "mcp-server/tools/sync_targets.py",
    }
)


def _before_outbound_destination_validation(manifest):
    manifest = _before_operator_text_and_log_hygiene(manifest)
    key = "outbound_destination_validation"
    update = manifest[key]
    assert update["base_commit"] == "e83c31601dd707c2a48153e5c31d238b0d42b984"
    assert update["beads"] == [
        "enhancedchannelmanager-tr6mh",
        "enhancedchannelmanager-nnvl1",
        "enhancedchannelmanager-er5p5",
        "enhancedchannelmanager-5zt83",
    ]
    assert update["version"] == "0.18.2-0274"
    assert update["previous_manifest_sha256"] == (
        "65a90d0ea1ebbf6eb52fb971ef9c8a98f1c2c5a31b63ea029fcf4f38e240297f"
    )
    assert set(update["added_files"]) == OUTBOUND_DESTINATION_VALIDATION_ADDED_FILES
    assert set(update["changed_files"]) == OUTBOUND_DESTINATION_VALIDATION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1257
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_outbound_destination_validation_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_outbound_destination_validation(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["outbound_destination_validation"]
        == manifest["outbound_destination_validation"]
    )


M3U_BASELINE_AND_DELETED_ACCOUNT_SNAPSHOTS_ADDED_FILES = frozenset(
    {"backend/alembic/versions/20261224_1200_0068_m3u_account_baselines.py"}
)
M3U_BASELINE_AND_DELETED_ACCOUNT_SNAPSHOTS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/m3u_change_detector.py",
        "backend/models.py",
        "backend/operator_names.py",
        "backend/routers/m3u.py",
        "backend/routers/settings.py",
        "backend/tasks/cleanup.py",
        "backend/tasks/m3u_refresh.py",
    }
)


def _before_m3u_baseline_and_deleted_account_snapshots(manifest):
    manifest = _before_outbound_destination_validation(manifest)
    key = "m3u_baseline_and_deleted_account_snapshots"
    update = manifest[key]
    assert update["base_commit"] == "31c485e36495bf3738811b1994dea8962a4f66b5"
    assert update["beads"] == [
        "enhancedchannelmanager-eq3sx",
        "enhancedchannelmanager-e75e9",
    ]
    assert update["version"] == "0.18.2-0273"
    assert update["previous_manifest_sha256"] == (
        "6220ed71aa8ef4c4e875f8dd9a06b20ac8d7ffcf35343da49a28639934f8cde1"
    )
    assert set(update["added_files"]) == M3U_BASELINE_AND_DELETED_ACCOUNT_SNAPSHOTS_ADDED_FILES
    assert (
        set(update["changed_files"])
        == M3U_BASELINE_AND_DELETED_ACCOUNT_SNAPSHOTS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1256
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_baseline_and_deleted_account_snapshots_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_baseline_and_deleted_account_snapshots(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["m3u_baseline_and_deleted_account_snapshots"]
        == manifest["m3u_baseline_and_deleted_account_snapshots"]
    )


M3U_ACCOUNT_READ_SHAPE_ADDED_FILES = frozenset(
    {
        "backend/services/m3u_account_read.py",
        "mcp-server/tests/test_nqob0_m3u_account_output.py",
    }
)
M3U_ACCOUNT_READ_SHAPE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/__init__.py",
        "backend/auth/dependencies.py",
        "backend/routers/m3u.py",
        "backend/routers/streams.py",
        "frontend/src/components/M3UAccountModal.passwordHint.test.tsx",
        "frontend/src/components/M3UAccountModal.tsx",
        "frontend/src/components/tabs/M3UManagerTab.adminAccess.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.refreshAllToast.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.test.tsx",
        "frontend/src/devHarness/stubData.ts",
        "frontend/src/types/index.ts",
        "mcp-server/tools/m3u.py",
    }
)


def _before_m3u_account_read_shape(manifest):
    manifest = _before_m3u_baseline_and_deleted_account_snapshots(manifest)
    key = "m3u_account_read_shape"
    update = manifest[key]
    assert update["base_commit"] == "aa484e765b3e9972bc2e0f9fbb2e4d7cf7081d19"
    assert update["beads"] == ["enhancedchannelmanager-nqob0"]
    assert update["version"] == "0.18.2-0272"
    assert update["previous_manifest_sha256"] == (
        "354df26460feadd8285b027a225262b56ba86c913c028fdd199e5e139f21708c"
    )
    assert set(update["added_files"]) == M3U_ACCOUNT_READ_SHAPE_ADDED_FILES
    assert set(update["changed_files"]) == M3U_ACCOUNT_READ_SHAPE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1254
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_account_read_shape_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_account_read_shape(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["m3u_account_read_shape"] == manifest["m3u_account_read_shape"]


OUTBOUND_LAN_BAND_RULES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_webhook.py",
        "backend/auth/dependencies.py",
        "backend/routers/settings.py",
        "backend/routers/stream_preview.py",
        "backend/security/ssrf.py",
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
        "frontend/src/components/settings/OutboundPolicyCard.test.tsx",
        "frontend/src/components/settings/OutboundPolicyCard.tsx",
    }
)


def _before_outbound_lan_band_rules(manifest):
    manifest = _before_m3u_account_read_shape(manifest)
    key = "outbound_lan_band_rules"
    update = manifest[key]
    assert update["base_commit"] == "74f25c06ee691801347dd033ee731507b600a03f"
    assert update["beads"] == [
        "enhancedchannelmanager-cwa39",
        "enhancedchannelmanager-m1s9w",
    ]
    assert update["version"] == "0.18.2-0271"
    assert update["previous_manifest_sha256"] == (
        "668eff525c27ddcd3e17c7d0453e16cffd708a82a20582ae27aa208d68b93c8d"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == OUTBOUND_LAN_BAND_RULES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1254
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_outbound_lan_band_rules_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_outbound_lan_band_rules(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["outbound_lan_band_rules"] == manifest["outbound_lan_band_rules"]


DESTINATION_AND_LOGIN_FIXES_ADDED_FILES = frozenset(
    {
        "mcp-server/tests/test_g1aw4_sync_target_base_url_redaction.py",
    }
)
DESTINATION_AND_LOGIN_FIXES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/providers/dispatcharr.py",
        "backend/routers/m3u.py",
        "backend/routers/settings.py",
        "backend/routers/sync_targets.py",
        "frontend/src/components/M3UAccountModal.passwordHint.test.tsx",
        "frontend/src/components/M3UAccountModal.tsx",
        "frontend/src/components/tabs/SettingsTab.secretDestination.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "mcp-server/tools/sync_targets.py",
    }
)


def _before_destination_and_login_fixes(manifest):
    manifest = _before_outbound_lan_band_rules(manifest)
    key = "destination_and_login_fixes"
    update = manifest[key]
    assert update["base_commit"] == "37f214d2ab48306287c5dfb872277bdb0ed23c6a"
    assert update["beads"] == [
        "enhancedchannelmanager-ekmum",
        "enhancedchannelmanager-g1aw4",
        "enhancedchannelmanager-mzsi9",
        "enhancedchannelmanager-sx6mj",
    ]
    assert update["version"] == "0.18.2-0270"
    assert update["previous_manifest_sha256"] == (
        "bfbc5448620a76486d540214f42501939eb5522dde5b6eae82de4670815a9a97"
    )
    assert set(update["added_files"]) == DESTINATION_AND_LOGIN_FIXES_ADDED_FILES
    assert set(update["changed_files"]) == DESTINATION_AND_LOGIN_FIXES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1253
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_destination_and_login_fixes_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_destination_and_login_fixes(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["destination_and_login_fixes"]
        == manifest["destination_and_login_fixes"]
    )


OPERATOR_TEXT_FIXES_ADDED_FILES = frozenset(
    {
        "frontend/src/components/RestoreCompleteSummary.kuul9.test.tsx",
        "frontend/src/components/SettingsModal.blankKey.test.tsx",
        "frontend/src/components/VideoPlayer.refusalDetail.test.tsx",
        "frontend/src/cssAudits/formHintBlock.audit.test.ts",
        "frontend/src/services/httpClient.refusalDetail.test.ts",
    }
)
OPERATOR_TEXT_FIXES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/importers/m3u_accounts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/routers/settings.py",
        "frontend/src/components/CredentialReentryNotice.css",
        "frontend/src/components/CredentialReentryNotice.tsx",
        "frontend/src/components/RestoreCompleteSummary.css",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/components/SettingsModal.tsx",
        "frontend/src/components/TaskEditorModal.css",
        "frontend/src/components/VideoPlayer.tsx",
        "frontend/src/services/httpClient.ts",
        "frontend/src/shared/common.css",
    }
)


def _before_operator_text_fixes(manifest):
    manifest = _before_destination_and_login_fixes(manifest)
    key = "operator_text_fixes"
    update = manifest[key]
    assert update["base_commit"] == "00117474860cd9127158bcbac101c202e809a628"
    assert update["beads"] == [
        "enhancedchannelmanager-3if4m",
        "enhancedchannelmanager-6z7ws",
        "enhancedchannelmanager-i9kqa",
        "enhancedchannelmanager-kuul9",
    ]
    assert update["version"] == "0.18.2-0269"
    assert update["previous_manifest_sha256"] == (
        "2687e0d7b9be22460bcebbeca2686f3080fd446c18b80b955ca9db76cd5fde83"
    )
    assert set(update["added_files"]) == OPERATOR_TEXT_FIXES_ADDED_FILES
    assert set(update["changed_files"]) == OPERATOR_TEXT_FIXES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1248
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_operator_text_fixes_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_operator_text_fixes(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["operator_text_fixes"] == manifest["operator_text_fixes"]


ALPINE_VENDOR_FIX_FLOORS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "mcp-server/Dockerfile",
    }
)


def _before_alpine_vendor_fix_floors(manifest):
    manifest = _before_operator_text_fixes(manifest)
    key = "alpine_vendor_fix_floors"
    update = manifest[key]
    assert update["base_commit"] == "207e81f3cb67e6f5c330a40267a3dfdb7a306bf0"
    assert update["beads"] == [
        "enhancedchannelmanager-4izbc",
        "enhancedchannelmanager-4izbc.3",
        "enhancedchannelmanager-yoq8i",
    ]
    assert update["version"] == "0.18.2-0268"
    assert update["previous_manifest_sha256"] == (
        "26a6d177db447c2fca0ea5d320bc1b16499914de98a43509a62e1663f49aefac"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == ALPINE_VENDOR_FIX_FLOORS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1248
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_alpine_vendor_fix_floors_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_alpine_vendor_fix_floors(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["alpine_vendor_fix_floors"] == manifest["alpine_vendor_fix_floors"]


STREAM_LAN_REDIRECT_METADATA_DENY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/stream_preview.py",
        "backend/security/ssrf.py",
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
    }
)


def _before_stream_lan_redirect_metadata_deny(manifest):
    manifest = _before_alpine_vendor_fix_floors(manifest)
    key = "stream_lan_redirect_metadata_deny"
    update = manifest[key]
    assert update["base_commit"] == "913695373b9ca5209fc74daa775c2512008e8cd0"
    assert update["beads"] == [
        "enhancedchannelmanager-5bjhu",
        "enhancedchannelmanager-6u5la",
        "enhancedchannelmanager-7zp2t",
        "enhancedchannelmanager-v4ed6",
    ]
    assert update["version"] == "0.18.2-0267"
    assert update["previous_manifest_sha256"] == (
        "92b3d3b337421985e3374acbc7a59a92b5a3365b2284aff2da67933d751ea560"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == STREAM_LAN_REDIRECT_METADATA_DENY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1248
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stream_lan_redirect_metadata_deny_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stream_lan_redirect_metadata_deny(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["stream_lan_redirect_metadata_deny"]
        == manifest["stream_lan_redirect_metadata_deny"]
    )


M3U_EPG_FETCH_OUTBOUND_PIN_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/epg.py",
        "backend/routers/m3u.py",
        "backend/security/ssrf.py",
        "backend/security/stream_outbound.py",
        "frontend/src/components/settings/OutboundPolicyCard.test.tsx",
        "frontend/src/components/settings/OutboundPolicyCard.tsx",
    }
)


def _before_m3u_epg_fetch_outbound_pin(manifest):
    manifest = _before_stream_lan_redirect_metadata_deny(manifest)
    key = "m3u_epg_fetch_outbound_pin"
    update = manifest[key]
    assert update["base_commit"] == "352f65f75bdbd3680d6fff73cdfe0756681272a3"
    assert update["beads"] == [
        "enhancedchannelmanager-40t4k",
        "enhancedchannelmanager-eyjxn",
        "enhancedchannelmanager-nhwb1",
    ]
    assert update["version"] == "0.18.2-0266"
    assert update["previous_manifest_sha256"] == (
        "bc3517e9582fa16c64bc6b1fedcb2b682f2d2531a43f5922ef18a543cbd472e6"
    )
    assert update["added_files"] == ["backend/services/bounded_body.py"]
    assert set(update["changed_files"]) == M3U_EPG_FETCH_OUTBOUND_PIN_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1247
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_epg_fetch_outbound_pin_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_epg_fetch_outbound_pin(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["m3u_epg_fetch_outbound_pin"] == manifest["m3u_epg_fetch_outbound_pin"]


DISPATCHARR_CLIENT_OUTBOUND_PIN_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/providers/dispatcharr.py",
        "backend/channel_stats_subscriber.py",
        "backend/config.py",
        "backend/dispatcharr_client.py",
        "backend/media_connection_errors.py",
        "backend/routers/health.py",
        "backend/routers/settings.py",
        "backend/security/ssrf.py",
        "backend/security/stream_outbound.py",
        "backend/services/pipeline_write_plan.py",
        "frontend/src/components/settings/OutboundPolicyCard.test.tsx",
        "frontend/src/components/settings/OutboundPolicyCard.tsx",
    }
)


def _before_dispatcharr_client_outbound_pin(manifest):
    manifest = _before_m3u_epg_fetch_outbound_pin(manifest)
    key = "dispatcharr_client_outbound_pin"
    update = manifest[key]
    assert update["base_commit"] == "15bad384630d1cc1d927e17e18dceb3281d4d0df"
    assert update["beads"] == ["enhancedchannelmanager-8mpbh"]
    assert update["version"] == "0.18.2-0265"
    assert update["previous_manifest_sha256"] == (
        "e4768d5bb38453a57c732fa919ac7599ddc6ec6cfbc0d78b50b7a31c35cf59a3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DISPATCHARR_CLIENT_OUTBOUND_PIN_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1247
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dispatcharr_client_outbound_pin_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dispatcharr_client_outbound_pin(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["dispatcharr_client_outbound_pin"] == manifest["dispatcharr_client_outbound_pin"]


SYNC_TARGET_DESTINATION_MOVE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/settings.py",
        "backend/routers/sync_targets.py",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
        "frontend/src/utils/outboundBaseUrl.test.ts",
        "frontend/src/utils/outboundBaseUrl.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tests/test_jcj0f_cloud_sync_targets.py",
        "mcp-server/tools/sync_targets.py",
    }
)


def _before_sync_target_destination_move(manifest):
    manifest = _before_dispatcharr_client_outbound_pin(manifest)
    key = "sync_target_destination_move"
    update = manifest[key]
    assert update["base_commit"] == "f9e18af5097ee50e236bb162dd4e7c0358d12e96"
    assert update["beads"] == [
        "enhancedchannelmanager-ev1y8",
        "enhancedchannelmanager-ispab",
        "enhancedchannelmanager-ojpre",
    ]
    assert update["version"] == "0.18.2-0264"
    assert update["previous_manifest_sha256"] == (
        "39715298e1cef0d848ddc3952f2c1f304310d14de43067ce8e153184d7083500"
    )
    assert update["added_files"] == ["frontend/src/utils/syncTargetBaseUrlVectors.json"]
    assert set(update["changed_files"]) == SYNC_TARGET_DESTINATION_MOVE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1246
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_sync_target_destination_move_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_sync_target_destination_move(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["sync_target_destination_move"] == manifest["sync_target_destination_move"]


MEDIA_CLIENT_OUTBOUND_PIN_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/emby_client.py",
        "backend/jellyfin_client.py",
        "backend/media_connection_errors.py",
        "backend/plex_client.py",
        "backend/routers/emby.py",
        "backend/routers/settings.py",
        "backend/security/ssrf.py",
    }
)


def _before_media_client_outbound_pin(manifest):
    manifest = _before_sync_target_destination_move(manifest)
    key = "media_client_outbound_pin"
    update = manifest[key]
    assert update["base_commit"] == "e8267ea7fea6eed328eaf7efddd73e8339829001"
    assert update["beads"] == ["enhancedchannelmanager-cl8z5"]
    assert update["version"] == "0.18.2-0263"
    assert update["previous_manifest_sha256"] == (
        "c373b009ac4030b3eb94dd77a74c8efd0be0fe361c06922d2097565791b113cf"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == MEDIA_CLIENT_OUTBOUND_PIN_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1246
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_media_client_outbound_pin_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_media_client_outbound_pin(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["media_client_outbound_pin"] == manifest["media_client_outbound_pin"]


RESTORE_OUTBOUND_URL_CHECK_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/importers/ecm_settings.py",
        "backend/routers/settings.py",
    }
)


def _before_restore_outbound_url_check(manifest):
    manifest = _before_media_client_outbound_pin(manifest)
    key = "restore_outbound_url_check"
    update = manifest[key]
    assert update["base_commit"] == "116a792ba991778869cc0dc8b205797eac236b3b"
    assert update["beads"] == ["enhancedchannelmanager-1pqgo"]
    assert update["version"] == "0.18.2-0262"
    assert update["previous_manifest_sha256"] == (
        "3180231e526ab0200d74d4c6c67a79cf5f04748187d1dbb2c28d9eaa397761e8"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RESTORE_OUTBOUND_URL_CHECK_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1246
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restore_outbound_url_check_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restore_outbound_url_check(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["restore_outbound_url_check"] == manifest["restore_outbound_url_check"]


RESTORE_ADDRESS_CHANGE_CLEAR_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/importers/ecm_settings.py",
        "backend/routers/settings.py",
    }
)


def _before_restore_address_change_clear(manifest):
    manifest = _before_restore_outbound_url_check(manifest)
    key = "restore_address_change_clear"
    update = manifest[key]
    assert update["base_commit"] == "d044050bb0a44cd35c89ea830c4af134bae4c9a5"
    assert update["beads"] == ["enhancedchannelmanager-vbbhy"]
    assert update["version"] == "0.18.2-0261"
    assert update["previous_manifest_sha256"] == (
        "866be1a70ba6f96fc3bf5634cdca8c82401943ec1c5bd7d83d1b2da87206b30a"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RESTORE_ADDRESS_CHANGE_CLEAR_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1246
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restore_address_change_clear_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restore_address_change_clear(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["restore_address_change_clear"] == manifest["restore_address_change_clear"]


ADDRESS_CHANGE_REENTRY_ADDED_FILES = frozenset(
    {
        "frontend/src/components/tabs/SettingsTab.secretDestination.test.tsx",
        "frontend/src/utils/outboundBaseUrl.test.ts",
        "frontend/src/utils/outboundBaseUrl.ts",
        "frontend/src/utils/outboundBaseUrlVectors.json",
    }
)
ADDRESS_CHANGE_REENTRY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/settings.py",
        "frontend/src/components/settings/EmbyIntegrationSection.test.tsx",
        "frontend/src/components/settings/JellyfinIntegrationSection.test.tsx",
        "frontend/src/components/settings/PlexIntegrationSection.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/services/api.ts",
    }
)


def _before_address_change_reentry(manifest):
    manifest = _before_restore_address_change_clear(manifest)
    key = "address_change_reentry"
    update = manifest[key]
    assert update["base_commit"] == "00675ffcb4243f63a4f676d986ecb18ef2454b91"
    assert update["beads"] == ["enhancedchannelmanager-ivxuv"]
    assert update["version"] == "0.18.2-0260"
    assert update["previous_manifest_sha256"] == (
        "309cf95af76d99998d4fc2527075712f8ae12c6763ab430ac526184f530c63a6"
    )
    assert set(update["added_files"]) == ADDRESS_CHANGE_REENTRY_ADDED_FILES
    assert set(update["changed_files"]) == ADDRESS_CHANGE_REENTRY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1242
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_address_change_reentry_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_address_change_reentry(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["address_change_reentry"] == manifest["address_change_reentry"]


UPLOAD_ADMISSION_BEFORE_BODY_READ_ADDED_FILES = frozenset({"backend/upload_intake.py"})
UPLOAD_ADMISSION_BEFORE_BODY_READ_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/m3u.py",
        "backend/tls/routes.py",
    }
)


def _before_upload_admission_before_body_read(manifest):
    manifest = _before_address_change_reentry(manifest)
    key = "upload_admission_before_body_read"
    update = manifest[key]
    assert update["base_commit"] == "7c50f0c8d9de22dd0d0b00b2972c8aae80889413"
    assert update["beads"] == ["enhancedchannelmanager-73cht"]
    assert update["version"] == "0.18.2-0259"
    assert update["previous_manifest_sha256"] == (
        "fe6f575ab07ec63860ee9058aed4aadabf5db664dbfacfbba070cabf984f01bd"
    )
    assert set(update["added_files"]) == UPLOAD_ADMISSION_BEFORE_BODY_READ_ADDED_FILES
    assert set(update["changed_files"]) == UPLOAD_ADMISSION_BEFORE_BODY_READ_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1241
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_upload_admission_before_body_read_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_upload_admission_before_body_read(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["upload_admission_before_body_read"]
        == manifest["upload_admission_before_body_read"]
    )


BACKUP_TEMP_SWEEP_AND_RESTORE_SPACE_CHANGED_FILES = frozenset(
    {*VERSION_TOUCHPOINTS, "backend/tasks/dbas_restore.py"}
)


def _before_backup_temp_sweep_and_restore_space(manifest):
    manifest = _before_upload_admission_before_body_read(manifest)
    key = "backup_temp_sweep_and_restore_space"
    update = manifest[key]
    assert update["base_commit"] == "fb5f6543267a50a46a2eae6f5322a58a057837e3"
    assert update["beads"] == [
        "enhancedchannelmanager-4khr9",
        "enhancedchannelmanager-ju784",
        "enhancedchannelmanager-52tym",
    ]
    assert update["version"] == "0.18.2-0258"
    assert update["previous_manifest_sha256"] == (
        "13300ff8559cf1d77b0aea8f0ba76a2cf43619d2413cced12c2474522c94eef5"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BACKUP_TEMP_SWEEP_AND_RESTORE_SPACE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1241
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_backup_temp_sweep_and_restore_space_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_backup_temp_sweep_and_restore_space(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["backup_temp_sweep_and_restore_space"]
        == manifest["backup_temp_sweep_and_restore_space"]
    )


SETTINGS_PARTIAL_SAVE_ADDED_FILES = frozenset(
    {"frontend/src/components/SettingsModal.apiKeyUrlChange.test.tsx"}
)
SETTINGS_PARTIAL_SAVE_CHANGED_FILES = frozenset(
    {*VERSION_TOUCHPOINTS, "backend/routers/settings.py"}
)


def _before_settings_partial_save(manifest):
    manifest = _before_backup_temp_sweep_and_restore_space(manifest)
    key = "settings_partial_save"
    update = manifest[key]
    assert update["base_commit"] == "c52784d9111b9694b86fcad401e9f79276a8b5db"
    assert update["beads"] == ["enhancedchannelmanager-xb9i7"]
    assert update["version"] == "0.18.2-0257"
    assert update["previous_manifest_sha256"] == (
        "632b7447ba6b464a921cf49b65feb5eb015a43c42eb9c7df93204e16118fd168"
    )
    assert set(update["added_files"]) == SETTINGS_PARTIAL_SAVE_ADDED_FILES
    assert set(update["changed_files"]) == SETTINGS_PARTIAL_SAVE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1240
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_settings_partial_save_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_settings_partial_save(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["settings_partial_save"] == manifest["settings_partial_save"]


APKINDEX_SPLIT_LIST_FIELDS_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_apkindex_split_list_fields(manifest):
    manifest = _before_settings_partial_save(manifest)
    key = "apkindex_split_list_fields"
    update = manifest[key]
    assert update["base_commit"] == "f8d73a0a92de139b1c57f81e57a9bf6b0e64acd6"
    assert update["beads"] == ["enhancedchannelmanager-jsimz"]
    assert update["version"] == "0.18.2-0256"
    assert update["previous_manifest_sha256"] == (
        "c95fe02ead8f7a9fce5762150fe664d0a6e59fae69546233a48f94a29d1f9080"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == APKINDEX_SPLIT_LIST_FIELDS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1240
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_apkindex_split_list_fields_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_apkindex_split_list_fields(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["apkindex_split_list_fields"] == manifest["apkindex_split_list_fields"]


BACKUP_SCRUB_PEAK_JOURNAL_OFF_CHANGED_FILES = frozenset(
    {*VERSION_TOUCHPOINTS, "backend/database.py"}
)


def _before_backup_scrub_peak_journal_off(manifest):
    manifest = _before_apkindex_split_list_fields(manifest)
    key = "backup_scrub_peak_journal_off"
    update = manifest[key]
    assert update["base_commit"] == "15f1d29f960818f6b9e09e20de4f362925b2d234"
    assert update["beads"] == ["enhancedchannelmanager-5wbii"]
    assert update["version"] == "0.18.2-0255"
    assert update["previous_manifest_sha256"] == (
        "3dc9d1e33383f2e9fc39c91459fe6ceed05ef8b4eaeff193c6c0361aa80960f0"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BACKUP_SCRUB_PEAK_JOURNAL_OFF_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1240
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_backup_scrub_peak_journal_off_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_backup_scrub_peak_journal_off(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["backup_scrub_peak_journal_off"]
        == manifest["backup_scrub_peak_journal_off"]
    )


LOG_SCRUB_WEBHOOK_SHAPES_PARITY_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_f88y3_34_37_log_redaction_shapes.py"}
)
LOG_SCRUB_WEBHOOK_SHAPES_PARITY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/obfuscate.py",
        "mcp-server/log_redaction.py",
    }
)


def _before_log_scrub_webhook_shapes_parity(manifest):
    manifest = _before_backup_scrub_peak_journal_off(manifest)
    key = "log_scrub_webhook_shapes_parity"
    update = manifest[key]
    assert update["base_commit"] == "2641e510fc75e8473e2d17037a5ba7f378984998"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.34",
        "enhancedchannelmanager-f88y3.35",
        "enhancedchannelmanager-f88y3.37",
    ]
    assert update["version"] == "0.18.2-0254"
    assert update["previous_manifest_sha256"] == (
        "1bfa808b22f56217e1631840c46130c516fb12e3b254403d0b7d534ee02f9920"
    )
    assert set(update["added_files"]) == LOG_SCRUB_WEBHOOK_SHAPES_PARITY_ADDED_FILES
    assert set(update["changed_files"]) == LOG_SCRUB_WEBHOOK_SHAPES_PARITY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1239
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_log_scrub_webhook_shapes_parity_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_log_scrub_webhook_shapes_parity(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["log_scrub_webhook_shapes_parity"]
        == manifest["log_scrub_webhook_shapes_parity"]
    )


M3U_SNAPSHOT_KEEP_NEWEST_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/"
        "20261223_1200_0067_m3u_change_log_snapshot_index.py"
    }
)
M3U_SNAPSHOT_KEEP_NEWEST_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/models.py",
        "backend/routers/m3u.py",
        "backend/tasks/cleanup.py",
        "frontend/src/components/CleanupSettingsRetentionFields.tsx",
    }
)


def _before_m3u_snapshot_keep_newest(manifest):
    manifest = _before_log_scrub_webhook_shapes_parity(manifest)
    key = "m3u_snapshot_keep_newest"
    update = manifest[key]
    assert update["base_commit"] == "4278e7889ed43c524360901a45dbdb49a14342c4"
    assert update["beads"] == ["enhancedchannelmanager-qbd8j"]
    assert update["version"] == "0.18.2-0253"
    assert update["previous_manifest_sha256"] == (
        "43b632d267adbb778816a4ec4bbb5813cdc69ee31c9220c45a6acd4fce4901dc"
    )
    assert set(update["added_files"]) == M3U_SNAPSHOT_KEEP_NEWEST_ADDED_FILES
    assert set(update["changed_files"]) == M3U_SNAPSHOT_KEEP_NEWEST_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1238
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_snapshot_keep_newest_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_snapshot_keep_newest(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["m3u_snapshot_keep_newest"]
        == manifest["m3u_snapshot_keep_newest"]
    )


LOG_SCRUB_CRASH_HOOKS_MCP_ADDED_FILES = frozenset(
    {
        "mcp-server/log_redaction.py",
        "mcp-server/tests/test_f88y3_32_log_redaction.py",
    }
)
LOG_SCRUB_CRASH_HOOKS_MCP_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods.py",
        "backend/alert_methods_smtp.py",
        "backend/exit_diagnostics.py",
        "backend/services/notification_service.py",
        "backend/tasks/m3u_digest.py",
        "mcp-server/config.py",
        "mcp-server/server.py",
    }
)


def _before_log_scrub_crash_hooks_mcp(manifest):
    manifest = _before_m3u_snapshot_keep_newest(manifest)
    key = "log_scrub_crash_hooks_mcp"
    update = manifest[key]
    assert update["base_commit"] == "d2a0e8e5088385b15b1ce200dc2f55f3d2f36b6f"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.31",
        "enhancedchannelmanager-f88y3.32",
        "enhancedchannelmanager-f88y3.30",
    ]
    assert update["version"] == "0.18.2-0252"
    assert update["previous_manifest_sha256"] == (
        "0744a89feaa4179019ca32ac4b4e73f884d8285623c83551128a97f35e883eae"
    )
    assert set(update["added_files"]) == LOG_SCRUB_CRASH_HOOKS_MCP_ADDED_FILES
    assert set(update["changed_files"]) == LOG_SCRUB_CRASH_HOOKS_MCP_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1236
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_log_scrub_crash_hooks_mcp_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_log_scrub_crash_hooks_mcp(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["log_scrub_crash_hooks_mcp"]
        == manifest["log_scrub_crash_hooks_mcp"]
    )


CLEANUP_SETTINGS_RETENTION_UI_ADDED_FILES = frozenset(
    {
        "frontend/src/components/CleanupSettingsRetentionFields.tsx",
        "frontend/src/components/TaskEditorModal.dataRetention.test.tsx",
        "frontend/src/utils/retentionInput.test.ts",
        "frontend/src/utils/retentionInput.ts",
    }
)
CLEANUP_SETTINGS_RETENTION_UI_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/config.py",
        "backend/routers/settings.py",
        "backend/tasks/cleanup.py",
        "frontend/src/components/BackupRetentionFields.tsx",
        "frontend/src/components/TaskEditorModal.tsx",
        "frontend/src/components/settings/ChannelPipelineSafetyCap.test.tsx",
        "frontend/src/components/settings/DeduplicationSettingsSection.test.tsx",
        "frontend/src/components/settings/EmbyIntegrationSection.test.tsx",
        "frontend/src/components/settings/JellyfinIntegrationSection.test.tsx",
        "frontend/src/components/settings/MultiProviderAutoSyncToggle.test.tsx",
        "frontend/src/components/settings/PlexIntegrationSection.test.tsx",
        "frontend/src/components/settings/SmartSortCustomStreamsCriterion.test.tsx",
        "frontend/src/components/tabs/SettingsTab.alertMethodGate.test.tsx",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.digestError.test.tsx",
        "frontend/src/components/tabs/SettingsTab.notificationRedaction.test.tsx",
        "frontend/src/components/tabs/SettingsTab.timezoneControl.test.tsx",
        "frontend/src/components/tabs/SettingsTab.timezoneGate.test.tsx",
        "frontend/src/services/api.ts",
        "frontend/src/test/mocks/settings.ts",
    }
)


def _before_cleanup_settings_retention_ui(manifest):
    manifest = _before_log_scrub_crash_hooks_mcp(manifest)
    key = "cleanup_settings_retention_ui"
    update = manifest[key]
    assert update["base_commit"] == "5f1180e4598c5eb9ef57fedefb3d34197f7e4244"
    assert update["beads"] == ["enhancedchannelmanager-zbnw7"]
    assert update["version"] == "0.18.2-0251"
    assert update["previous_manifest_sha256"] == (
        "10d38b9ef5ccc1488d54f2bf618cebfbc830e78b763977aecc350bd62fcb72f3"
    )
    assert set(update["added_files"]) == CLEANUP_SETTINGS_RETENTION_UI_ADDED_FILES
    assert set(update["changed_files"]) == CLEANUP_SETTINGS_RETENTION_UI_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1232
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cleanup_settings_retention_ui_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cleanup_settings_retention_ui(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["cleanup_settings_retention_ui"]
        == manifest["cleanup_settings_retention_ui"]
    )


BACKUP_FREE_SPACE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/database.py",
        "backend/tasks/dbas_backup.py",
    }
)


def _before_backup_free_space(manifest):
    manifest = _before_cleanup_settings_retention_ui(manifest)
    key = "backup_free_space"
    update = manifest[key]
    assert update["base_commit"] == "34e5ebee22d6989a88f553f6fb5373bd7a0e95e7"
    assert update["beads"] == ["enhancedchannelmanager-nh5gb"]
    assert update["version"] == "0.18.2-0250"
    assert update["previous_manifest_sha256"] == (
        "7b984ae5d64c7d7329d3ac8ad2b865691af2380748eeded92c0ae9c10af0a251"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BACKUP_FREE_SPACE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1232
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_backup_free_space_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_backup_free_space(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["backup_free_space"] == manifest["backup_free_space"]


VACUUM_FREE_SPACE_AND_SETTINGS_CARRY_OVER_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/config.py",
        "backend/database.py",
        "backend/observability.py",
        "backend/routers/settings.py",
        "backend/tasks/cleanup.py",
    }
)


def _before_vacuum_free_space_and_settings_carry_over(manifest):
    manifest = _before_backup_free_space(manifest)
    key = "vacuum_free_space_and_settings_carry_over"
    update = manifest[key]
    assert update["base_commit"] == "08972a4f046d545b0497a8a66017ab1984764f10"
    assert update["beads"] == [
        "enhancedchannelmanager-ykq87",
        "enhancedchannelmanager-mowyv",
    ]
    assert update["version"] == "0.18.2-0249"
    assert update["previous_manifest_sha256"] == (
        "1f1fc93f1c7cad55b240e9cf6b7fbf27e163c9aabea1637f1d2d9fae7cd428b1"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == VACUUM_FREE_SPACE_AND_SETTINGS_CARRY_OVER_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1232
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_vacuum_free_space_and_settings_carry_over_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_vacuum_free_space_and_settings_carry_over(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["vacuum_free_space_and_settings_carry_over"]
        == manifest["vacuum_free_space_and_settings_carry_over"]
    )


STREAM_USAGE_PARTIAL_TOP_WATCHED_INDEX_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/"
        "20261222_1200_0066_session_telemetry_top_watched_indexes.py"
    }
)
STREAM_USAGE_PARTIAL_TOP_WATCHED_INDEX_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/models.py",
        "backend/routers/stats.py",
        "frontend/src/components/tabs/ProviderStreamUsagePanel.css",
        "frontend/src/components/tabs/ProviderStreamUsagePanel.test.tsx",
        "frontend/src/components/tabs/ProviderStreamUsagePanel.tsx",
        "frontend/src/types/index.ts",
    }
)


def _before_stream_usage_partial_top_watched_index(manifest):
    manifest = _before_vacuum_free_space_and_settings_carry_over(manifest)
    key = "stream_usage_partial_top_watched_index"
    update = manifest[key]
    assert update["base_commit"] == "e4c7ff321ac56eb05706eac6a2d98b9477ff6cc4"
    assert update["beads"] == [
        "enhancedchannelmanager-pwrjw",
        "enhancedchannelmanager-90qu1",
    ]
    assert update["version"] == "0.18.2-0248"
    assert update["previous_manifest_sha256"] == (
        "feae52bf769b8ca39f4dd3c045e8eb094eb7ad57493a514462a3b8483987ae3c"
    )
    assert set(update["added_files"]) == STREAM_USAGE_PARTIAL_TOP_WATCHED_INDEX_ADDED_FILES
    assert set(update["changed_files"]) == STREAM_USAGE_PARTIAL_TOP_WATCHED_INDEX_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1231
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stream_usage_partial_top_watched_index_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stream_usage_partial_top_watched_index(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["stream_usage_partial_top_watched_index"]
        == manifest["stream_usage_partial_top_watched_index"]
    )


ONEDRIVE_FOLDER_PATH_ADDED_FILES = frozenset(
    {"frontend/src/components/settings/CloudTargetEditor.oneDriveFolder.test.tsx"}
)
ONEDRIVE_FOLDER_PATH_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/cloud_storage/onedrive_adapter.py",
        "frontend/src/components/settings/CloudTargetEditor.tsx",
    }
)


def _before_onedrive_folder_path(manifest):
    manifest = _before_stream_usage_partial_top_watched_index(manifest)
    key = "onedrive_folder_path"
    update = manifest[key]
    assert update["base_commit"] == "97e8db08fe8e9265ee00cbf37a860ace8d179c74"
    assert update["beads"] == ["enhancedchannelmanager-hn5pn"]
    assert update["version"] == "0.18.2-0247"
    assert update["previous_manifest_sha256"] == (
        "4a73474066b818c55f641a3b6c3a94837b81dacf69ffb3012d1e4ee634a914bc"
    )
    assert set(update["added_files"]) == ONEDRIVE_FOLDER_PATH_ADDED_FILES
    assert set(update["changed_files"]) == ONEDRIVE_FOLDER_PATH_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1230
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_onedrive_folder_path_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_onedrive_folder_path(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["onedrive_folder_path"] == manifest["onedrive_folder_path"]


LOG_SINK_SCRUB_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/log_utils.py",
        "backend/observability.py",
    }
)


def _before_log_sink_scrub(manifest):
    manifest = _before_onedrive_folder_path(manifest)
    key = "log_sink_scrub"
    update = manifest[key]
    assert update["base_commit"] == "4682601e21d6290699d5d2d95626338f7040b8c2"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.29",
        "enhancedchannelmanager-0jxpb",
    ]
    assert update["version"] == "0.18.2-0246"
    assert update["previous_manifest_sha256"] == (
        "2f3aeec9f48d23cf7640d4ad8e8fc7eb233509f8a57a6cb6cb4e53e53e21925e"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == LOG_SINK_SCRUB_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1230
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_log_sink_scrub_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_log_sink_scrub(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["log_sink_scrub"] == manifest["log_sink_scrub"]


NOTIFICATION_FAILURE_LOG_SCRUB_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_telegram.py",
        "backend/tasks/m3u_digest.py",
    }
)


def _before_notification_failure_log_scrub(manifest):
    manifest = _before_log_sink_scrub(manifest)
    key = "notification_failure_log_scrub"
    update = manifest[key]
    assert update["base_commit"] == "e9fcbe36432a713e1c59b2e4760edaebc9f073a6"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.27",
        "enhancedchannelmanager-f88y3.28",
    ]
    assert update["version"] == "0.18.2-0245"
    assert update["previous_manifest_sha256"] == (
        "78159e8acd72f064e398190399d881ac7502b68b79822fabac51759ffb829437"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == NOTIFICATION_FAILURE_LOG_SCRUB_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1230
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_notification_failure_log_scrub_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_notification_failure_log_scrub(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["notification_failure_log_scrub"]
        == manifest["notification_failure_log_scrub"]
    )


GITLAB_ARCHIVE_REBUILD_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_gitlab_archive_rebuild(manifest):
    manifest = _before_notification_failure_log_scrub(manifest)
    key = "gitlab_archive_rebuild"
    update = manifest[key]
    assert update["base_commit"] == "4a94669446719ceee27ea2a42e39425ffd7867ea"
    assert update["beads"] == ["enhancedchannelmanager-k0fcq"]
    assert update["version"] == "0.18.2-0244"
    assert update["previous_manifest_sha256"] == (
        "b0846e334d592e8781649a0d7b615789c7625c26cb62e31a68155a1b232479cf"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == GITLAB_ARCHIVE_REBUILD_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1230
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_gitlab_archive_rebuild_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_gitlab_archive_rebuild(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["gitlab_archive_rebuild"] == manifest["gitlab_archive_rebuild"]


PARALLEL_BACKEND_TEST_TOOLS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/requirements.in",
        "backend/requirements.txt",
    }
)


def _before_parallel_backend_test_tools(manifest):
    manifest = _before_gitlab_archive_rebuild(manifest)
    key = "parallel_backend_test_tools"
    update = manifest[key]
    assert update["base_commit"] == "a2881191d6cf82f9158959280be53806e815cc32"
    assert update["beads"] == ["enhancedchannelmanager-xo5o3"]
    assert update["version"] == "0.18.2-0243"
    assert update["previous_manifest_sha256"] == (
        "a1822b218b7817236470a4e3a1eed4920731056c1a536153b3676a9180d45179"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PARALLEL_BACKEND_TEST_TOOLS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1230
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_parallel_backend_test_tools_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_parallel_backend_test_tools(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["parallel_backend_test_tools"] == manifest["parallel_backend_test_tools"]


STREAM_USAGE_CONCURRENCY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/provider_stream_scan.py",
        "backend/routers/stats.py",
        "backend/routers/streams.py",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/tabs/ProviderStreamUsagePanel.tsx",
        "frontend/src/services/api.test.ts",
        "frontend/src/services/api.ts",
        "frontend/src/services/httpClient.ts",
    }
)
STREAM_USAGE_CONCURRENCY_ADDED_FILES = [
    "frontend/src/components/tabs/ProviderStreamUsagePanel.retry.test.tsx",
    "frontend/src/services/httpClient.retry503.test.ts",
]


def _before_stream_usage_concurrency(manifest):
    manifest = _before_parallel_backend_test_tools(manifest)
    key = "stream_usage_concurrency"
    update = manifest[key]
    assert update["base_commit"] == "e48799f5333adf5da660099cbdfa80e3d4c3b81d"
    assert update["beads"] == ["enhancedchannelmanager-3s8xh.2"]
    assert update["version"] == "0.18.2-0242"
    assert update["previous_manifest_sha256"] == (
        "9a02d45aec564b947330d5944711fee0bfd6860463d5ab8f0084df2916f580d7"
    )
    assert update["added_files"] == STREAM_USAGE_CONCURRENCY_ADDED_FILES
    assert set(update["changed_files"]) == STREAM_USAGE_CONCURRENCY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1228
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stream_usage_concurrency_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stream_usage_concurrency(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["stream_usage_concurrency"] == manifest["stream_usage_concurrency"]


SOURCE_FETCH_RETRIES_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_source_fetch_retries(manifest):
    manifest = _before_stream_usage_concurrency(manifest)
    key = "source_fetch_retries"
    update = manifest[key]
    assert update["base_commit"] == "243453e17611c7201c5f4eef4ab27a0ed35ae8f5"
    assert update["beads"] == ["enhancedchannelmanager-ljqo4"]
    assert update["version"] == "0.18.2-0241"
    assert update["previous_manifest_sha256"] == (
        "7fefa464d0be3a06c1ea63a37c1338f937b9710cbca88dadfdbd1c41f1635d58"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == SOURCE_FETCH_RETRIES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1228
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_source_fetch_retries_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_source_fetch_retries(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["source_fetch_retries"] == manifest["source_fetch_retries"]


STALE_STREAM_SCAN_CACHE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/epg.py",
        "backend/routers/stream_stats.py",
        "backend/routers/streams.py",
    }
)


def _before_stale_stream_scan_cache(manifest):
    manifest = _before_source_fetch_retries(manifest)
    key = "stale_stream_scan_cache"
    update = manifest[key]
    assert update["base_commit"] == "4459593fedaca4544122d2dcaf8e19ffe36cb4b1"
    assert update["beads"] == ["enhancedchannelmanager-3s8xh.1"]
    assert update["version"] == "0.18.2-0240"
    assert update["previous_manifest_sha256"] == (
        "f8af7a9d988c82aa0fa7ecac5e1824035bd731794fed81dcc5923def86d42bc7"
    )
    assert update["added_files"] == ["backend/provider_stream_scan.py"]
    assert set(update["changed_files"]) == STALE_STREAM_SCAN_CACHE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1227
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stale_stream_scan_cache_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stale_stream_scan_cache(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["stale_stream_scan_cache"] == manifest["stale_stream_scan_cache"]


ALPINE_PYTHON_TIME_LIMIT_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_alpine_python_time_limit(manifest):
    manifest = _before_stale_stream_scan_cache(manifest)
    key = "alpine_python_time_limit"
    update = manifest[key]
    assert update["base_commit"] == "0741ac174510b69928ef9658211a7ee46715f9cf"
    assert update["beads"] == ["enhancedchannelmanager-khe2e"]
    assert update["version"] == "0.18.2-0239"
    assert update["previous_manifest_sha256"] == (
        "fde6e33d4766528e96f668816cc547a912cbcbcb62c0498aa0f52301efecbdd6"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == ALPINE_PYTHON_TIME_LIMIT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1227
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_alpine_python_time_limit_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_alpine_python_time_limit(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["alpine_python_time_limit"] == manifest["alpine_python_time_limit"]


PUBLISH_COMPARE_FAILURE_FAILS_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_publish_compare_failure_fails(manifest):
    manifest = _before_alpine_python_time_limit(manifest)
    key = "publish_compare_failure_fails"
    update = manifest[key]
    assert update["base_commit"] == "28c75ce48cc2ec85b713d7e6969b8c628822bed3"
    assert update["beads"] == ["enhancedchannelmanager-748v0"]
    assert update["version"] == "0.18.2-0238"
    assert update["previous_manifest_sha256"] == (
        "98c2161304bba96f5869e866c6d84f7cbf52bcf3cd8d34db18406eec769b918d"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PUBLISH_COMPARE_FAILURE_FAILS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1227
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_publish_compare_failure_fails_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_publish_compare_failure_fails(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["publish_compare_failure_fails"]
        == manifest["publish_compare_failure_fails"]
    )


PUBLISH_PAST_DOCS_ONLY_COMMITS_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_publish_past_docs_only_commits(manifest):
    manifest = _before_publish_compare_failure_fails(manifest)
    key = "publish_past_docs_only_commits"
    update = manifest[key]
    assert update["base_commit"] == "d2c98dcf05e6459276463e1ff58fbb9345a3d8d9"
    assert update["beads"] == ["enhancedchannelmanager-fapr2"]
    assert update["version"] == "0.18.2-0237"
    assert update["previous_manifest_sha256"] == (
        "9f2b7bcbe5d3322a149375f9849a05aba4a65f273dca35292ecf49b04e549372"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PUBLISH_PAST_DOCS_ONLY_COMMITS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1227
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_publish_past_docs_only_commits_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_publish_past_docs_only_commits(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["publish_past_docs_only_commits"]
        == manifest["publish_past_docs_only_commits"]
    )


VISUALLY_HIDDEN_SIZE_FLOORS_ADDED_FILES = frozenset(
    {"frontend/src/cssAudits/visuallyHiddenSizeFloors.audit.test.ts"}
)
VISUALLY_HIDDEN_SIZE_FLOORS_CHANGED_FILES = frozenset(
    set(VERSION_TOUCHPOINTS) | {"frontend/src/shared/common.css"}
)


def _before_visually_hidden_size_floors(manifest):
    manifest = _before_publish_past_docs_only_commits(manifest)
    key = "visually_hidden_size_floors"
    update = manifest[key]
    assert update["base_commit"] == "f69a67876093878febf45d332b31fca5e26cd3e6"
    assert update["beads"] == ["enhancedchannelmanager-3bxzn"]
    assert update["version"] == "0.18.2-0236"
    assert update["previous_manifest_sha256"] == (
        "3e252fcd6cd032068745892a2d23c85276a93da9949e6954faa8129542a750cd"
    )
    assert set(update["added_files"]) == VISUALLY_HIDDEN_SIZE_FLOORS_ADDED_FILES
    assert set(update["changed_files"]) == VISUALLY_HIDDEN_SIZE_FLOORS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_visually_hidden_size_floors_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_visually_hidden_size_floors(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["visually_hidden_size_floors"] == manifest["visually_hidden_size_floors"]


CLASSIFIER_ACQUISITION_FIX_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_classifier_acquisition_fix(manifest):
    manifest = _before_visually_hidden_size_floors(manifest)
    key = "classifier_acquisition_fix"
    update = manifest[key]
    assert update["base_commit"] == "ed4cb19611d3edbe7c84d9d1b1b8e4019427483c"
    assert update["beads"] == ["enhancedchannelmanager-nd06f"]
    assert update["version"] == "0.18.2-0235"
    assert update["previous_manifest_sha256"] == (
        "880c33b073c426f6925fcd0a490927ce6159055365619ed45ac2cec25bd16d6b"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CLASSIFIER_ACQUISITION_FIX_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_classifier_acquisition_fix_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_classifier_acquisition_fix(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["classifier_acquisition_fix"] == manifest["classifier_acquisition_fix"]


BROWSER_SPECS_CI_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_browser_specs_ci(manifest):
    manifest = _before_classifier_acquisition_fix(manifest)
    key = "browser_specs_ci"
    update = manifest[key]
    assert update["base_commit"] == "d324a5d2e7218d5947c7465620460a14e3eae93f"
    assert update["beads"] == ["enhancedchannelmanager-wf6dq.31"]
    assert update["version"] == "0.18.2-0234"
    assert update["previous_manifest_sha256"] == (
        "d53eb07669704c05b504866c33d5d3da797e77bc376d4611cd256be83bae8d59"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BROWSER_SPECS_CI_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_browser_specs_ci_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_browser_specs_ci(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["browser_specs_ci"] == manifest["browser_specs_ci"]


DOCS_ONLY_LANE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_docs_only_lane(manifest):
    manifest = _before_browser_specs_ci(manifest)
    key = "docs_only_lane"
    update = manifest[key]
    assert update["base_commit"] == "3322cd4ae6d53831e4484ace9481d2d032a731d1"
    assert update["beads"] == ["enhancedchannelmanager-wf6dq.29"]
    assert update["version"] == "0.18.2-0233"
    assert update["previous_manifest_sha256"] == (
        "cf9331863a101e4c7e031db0cccafd9285a77832f86f022199c4cd73a8a7384c"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DOCS_ONLY_LANE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_docs_only_lane_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_docs_only_lane(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["docs_only_lane"] == manifest["docs_only_lane"]


CANDIDATE_DOWNLOAD_RETRY_AND_ECM_CACHE_DROP_CHANGED_FILES = frozenset(
    VERSION_TOUCHPOINTS
)


def _before_candidate_download_retry_and_ecm_cache_drop(manifest):
    manifest = _before_docs_only_lane(manifest)
    key = "candidate_download_retry_and_ecm_cache_drop"
    update = manifest[key]
    assert update["base_commit"] == "3af7214e75ad2fd8c0335d14e1bdcba133e885db"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.26",
        "enhancedchannelmanager-wf6dq.30",
    ]
    assert update["version"] == "0.18.2-0232"
    assert update["previous_manifest_sha256"] == (
        "84b72cb6c26b9a63e63d9334c6a68b06e4bc6ab32d71e518d88c926edf1346c3"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == CANDIDATE_DOWNLOAD_RETRY_AND_ECM_CACHE_DROP_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_candidate_download_retry_and_ecm_cache_drop_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_candidate_download_retry_and_ecm_cache_drop(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["candidate_download_retry_and_ecm_cache_drop"]
        == manifest["candidate_download_retry_and_ecm_cache_drop"]
    )


TRANSIENT_RERUN_ALPINE_PYTHON_AND_NAMED_CI_CHECKS_CHANGED_FILES = frozenset(
    VERSION_TOUCHPOINTS
)


def _before_transient_rerun_alpine_python_and_named_ci_checks(manifest):
    manifest = _before_candidate_download_retry_and_ecm_cache_drop(manifest)
    key = "transient_rerun_alpine_python_and_named_ci_checks"
    update = manifest[key]
    assert update["base_commit"] == "6c77c81a8ee6fc710b984cfa9b2e245c565a6231"
    assert update["beads"] == [
        "enhancedchannelmanager-hxxd9",
        "enhancedchannelmanager-rwcno",
    ]
    assert update["version"] == "0.18.2-0231"
    assert update["previous_manifest_sha256"] == (
        "59fa76be2b8b25b8fb4b86f7b7a1191050e63617417540b20514b1d9d85924f3"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == TRANSIENT_RERUN_ALPINE_PYTHON_AND_NAMED_CI_CHECKS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_transient_rerun_alpine_python_and_named_ci_checks_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_transient_rerun_alpine_python_and_named_ci_checks(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["transient_rerun_alpine_python_and_named_ci_checks"]
        == manifest["transient_rerun_alpine_python_and_named_ci_checks"]
    )


BOOT_SCHEMA_QUIET_AND_CHECKPOINT_REVERT_REPORTS_CHANGED_FILES = frozenset(
    set(VERSION_TOUCHPOINTS)
    | {
        "backend/database.py",
        "frontend/src/App.editModeCheckpoint.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/hooks/useEditMode.savePoints.test.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/types/editMode.ts",
    }
)


def _before_boot_schema_quiet_and_checkpoint_revert_reports(manifest):
    manifest = _before_transient_rerun_alpine_python_and_named_ci_checks(manifest)
    key = "boot_schema_quiet_and_checkpoint_revert_reports"
    update = manifest[key]
    assert update["base_commit"] == "397414e1632a2d84406e9d9696248ece68f4ae69"
    assert update["beads"] == [
        "enhancedchannelmanager-0m06f.3.5",
        "enhancedchannelmanager-lqfds.7",
    ]
    assert update["version"] == "0.18.2-0230"
    assert update["previous_manifest_sha256"] == (
        "cab399a2736809bf874a10ffa5f7fd5b5a543c772074d60026fb59f111197842"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == BOOT_SCHEMA_QUIET_AND_CHECKPOINT_REVERT_REPORTS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_boot_schema_quiet_and_checkpoint_revert_reports_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_boot_schema_quiet_and_checkpoint_revert_reports(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["boot_schema_quiet_and_checkpoint_revert_reports"]
        == manifest["boot_schema_quiet_and_checkpoint_revert_reports"]
    )


PIN_RETIREMENT_AND_MIRROR_OUTAGE_FALLTHROUGH_CHANGED_FILES = frozenset(
    VERSION_TOUCHPOINTS
)


def _before_pin_retirement_and_mirror_outage_fallthrough(manifest):
    manifest = _before_boot_schema_quiet_and_checkpoint_revert_reports(manifest)
    key = "pin_retirement_and_mirror_outage_fallthrough"
    update = manifest[key]
    assert update["base_commit"] == "b59ba61a931920e0c1605403e4dab2bef1230adb"
    assert update["beads"] == [
        "enhancedchannelmanager-zazmk.10",
        "enhancedchannelmanager-zazmk.7",
        "enhancedchannelmanager-zazmk.9",
    ]
    assert update["version"] == "0.18.2-0229"
    assert update["previous_manifest_sha256"] == (
        "c3aecf86f489f9e360d636ca96055c8a38a457fcd83238353f6edbb7cd2af9df"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == PIN_RETIREMENT_AND_MIRROR_OUTAGE_FALLTHROUGH_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_pin_retirement_and_mirror_outage_fallthrough_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_pin_retirement_and_mirror_outage_fallthrough(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["pin_retirement_and_mirror_outage_fallthrough"]
        == manifest["pin_retirement_and_mirror_outage_fallthrough"]
    )


CI_REFUSAL_MESSAGES_AND_LOCKFILE_GUARD_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_ci_refusal_messages_and_lockfile_guard(manifest):
    manifest = _before_pin_retirement_and_mirror_outage_fallthrough(manifest)
    key = "ci_refusal_messages_and_lockfile_guard"
    update = manifest[key]
    assert update["base_commit"] == "a90b4f01ce8fbee8078514067cd6bcaf06e72379"
    assert update["beads"] == [
        "enhancedchannelmanager-53frc",
        "enhancedchannelmanager-h52sw",
        "enhancedchannelmanager-myc81",
        "enhancedchannelmanager-rmna4",
    ]
    assert update["version"] == "0.18.2-0228"
    assert update["previous_manifest_sha256"] == (
        "1e23535fc063eacbad1b94eccb26f9d556497586b75b2bf0aee806dcb720ccee"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == CI_REFUSAL_MESSAGES_AND_LOCKFILE_GUARD_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ci_refusal_messages_and_lockfile_guard_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ci_refusal_messages_and_lockfile_guard(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["ci_refusal_messages_and_lockfile_guard"]
        == manifest["ci_refusal_messages_and_lockfile_guard"]
    )


VITE_DEV_SERVER_ADVISORY_CHANGED_FILES = frozenset(
    {*VERSION_TOUCHPOINTS, "frontend/package-lock.json"}
)


def _before_vite_dev_server_advisory(manifest):
    manifest = _before_ci_refusal_messages_and_lockfile_guard(manifest)
    key = "vite_dev_server_advisory_update"
    update = manifest[key]
    assert update["base_commit"] == "0bb0d40b3818637fe8402dfeb0a116df660834ca"
    assert update["beads"] == ["enhancedchannelmanager-tm9uc"]
    assert update["version"] == "0.18.2-0227"
    assert update["previous_manifest_sha256"] == (
        "4da778a32652c509c1eefcad2a1699cbb8eb9802c29bffee30f3c4baca3aac19"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == VITE_DEV_SERVER_ADVISORY_CHANGED_FILES
    # The record names the advisory it clears.
    assert "GHSA-p4f5-76q4-ffq7" in update["scope"]
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_vite_dev_server_advisory_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_vite_dev_server_advisory(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["vite_dev_server_advisory_update"]
        == manifest["vite_dev_server_advisory_update"]
    )


UPSTREAM_FALLBACK_AND_STALE_PUBLISH_SKIP_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_upstream_fallback_and_stale_publish_skip(manifest):
    manifest = _before_vite_dev_server_advisory(manifest)
    key = "upstream_fallback_and_stale_publish_skip"
    update = manifest[key]
    assert update["base_commit"] == "104969ab940a8f73ae5e80248be268bd6e1f0a47"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.32",
        "enhancedchannelmanager-zazmk.8",
    ]
    assert update["version"] == "0.18.2-0226"
    assert update["previous_manifest_sha256"] == (
        "ddb6d9dcfc1d414bdb5e33755e4b5138d2b7d50bbc4f3aad8dcbf88fe0e354f6"
    )
    assert update["added_files"] == []
    assert (
        set(update["changed_files"])
        == UPSTREAM_FALLBACK_AND_STALE_PUBLISH_SKIP_CHANGED_FILES
    )
    # The record describes the shipped redirect policy, allowlist included.
    assert "UPSTREAM_FALLBACK_REDIRECTS" in update["scope"]
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1226
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_upstream_fallback_and_stale_publish_skip_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_upstream_fallback_and_stale_publish_skip(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["upstream_fallback_and_stale_publish_skip"]
        == manifest["upstream_fallback_and_stale_publish_skip"]
    )


SCHEMA_CASE_AND_BACKUP_WORDING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/database.py",
        "frontend/src/components/settings/BackupRestoreSection.test.tsx",
        "frontend/src/components/settings/BackupRestoreSection.tsx",
        "frontend/src/components/settings/mcpToolCategories.test.ts",
        "frontend/src/components/settings/mcpToolCategories.ts",
        "frontend/src/services/api.ts",
        "mcp-server/tools/system.py",
    }
)
SCHEMA_CASE_AND_BACKUP_WORDING_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_lqfds5_saved_backup_tool_docs.py"}
)


def _before_schema_case_and_backup_wording(manifest):
    manifest = _before_upstream_fallback_and_stale_publish_skip(manifest)
    key = "schema_case_and_backup_wording"
    update = manifest[key]
    assert update["base_commit"] == "889cb6380a04c145112a1be35daf53c33f77ed9b"
    assert update["beads"] == [
        "enhancedchannelmanager-lqfds.2",
        "enhancedchannelmanager-lqfds.3",
        "enhancedchannelmanager-lqfds.4",
        "enhancedchannelmanager-lqfds.5",
        "enhancedchannelmanager-lqfds.6",
        "enhancedchannelmanager-lqfds.8",
    ]
    assert update["version"] == "0.18.2-0225"
    assert update["previous_manifest_sha256"] == (
        "0474d7b72698be5ffa2dd8ff23432a98f4b71a222a050eb8392261a0065a5253"
    )
    assert set(update["added_files"]) == SCHEMA_CASE_AND_BACKUP_WORDING_ADDED_FILES
    assert set(update["changed_files"]) == SCHEMA_CASE_AND_BACKUP_WORDING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1225
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_schema_case_and_backup_wording_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_schema_case_and_backup_wording(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["schema_case_and_backup_wording"]
        == manifest["schema_case_and_backup_wording"]
    )


LEGACY_FULL_RESTORE_ROUND_TRIP_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/database.py",
        "frontend/src/components/settings/BackupRestoreSection.test.tsx",
        "frontend/src/components/settings/BackupRestoreSection.tsx",
        "frontend/src/services/api.ts",
    }
)
LEGACY_FULL_RESTORE_ROUND_TRIP_ADDED_FILES = frozenset(
    {"frontend/src/services/api.legacyRestoreError.test.ts"}
)


def _before_legacy_full_restore_round_trip(manifest):
    manifest = _before_schema_case_and_backup_wording(manifest)
    key = "legacy_full_restore_round_trip"
    update = manifest[key]
    assert update["base_commit"] == "cff0d30697fa05382c3ba11dd35f48055b2cdb26"
    assert update["beads"] == ["enhancedchannelmanager-lqfds.1"]
    assert update["version"] == "0.18.2-0224"
    assert update["previous_manifest_sha256"] == (
        "24e49f887773e617c666f3616e3c6e6d5f407288e59663f479fb94a158a0d067"
    )
    assert set(update["added_files"]) == LEGACY_FULL_RESTORE_ROUND_TRIP_ADDED_FILES
    assert set(update["changed_files"]) == LEGACY_FULL_RESTORE_ROUND_TRIP_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1224
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_legacy_full_restore_round_trip_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_legacy_full_restore_round_trip(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["legacy_full_restore_round_trip"]
        == manifest["legacy_full_restore_round_trip"]
    )


OUTBOUND_REDIRECT_REFUSAL_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_discord.py",
        "backend/alert_methods_telegram.py",
        "backend/notification_validation.py",
        "backend/routers/settings.py",
        "backend/tasks/m3u_digest.py",
    }
)


def _before_outbound_redirect_refusal(manifest):
    manifest = _before_legacy_full_restore_round_trip(manifest)
    key = "outbound_redirect_refusal"
    update = manifest[key]
    assert update["base_commit"] == "bb5de42a43956e6834796c7cafadfa9c4a19d2b8"
    assert update["beads"] == ["enhancedchannelmanager-04c0u.18"]
    assert update["version"] == "0.18.2-0223"
    assert update["previous_manifest_sha256"] == (
        "025bc4e55d91704babe5419270ad9dc17b26a6d58c9cf2f31bbcc49960951ed4"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == OUTBOUND_REDIRECT_REFUSAL_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1224
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_outbound_redirect_refusal_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_outbound_redirect_refusal(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["outbound_redirect_refusal"] == manifest["outbound_redirect_refusal"]


SIDECAR_ALLOW_LIST_SCOPE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/dependencies.py",
        "backend/auth/mcp_capabilities.py",
        "backend/route_resolution.py",
    }
)


def _before_sidecar_allow_list_scope(manifest):
    manifest = _before_outbound_redirect_refusal(manifest)
    key = "sidecar_allow_list_scope"
    update = manifest[key]
    assert update["base_commit"] == "1d52ab4bdf1e01ef728f0c24617dfc8dd800c794"
    assert update["beads"] == ["enhancedchannelmanager-04c0u.17"]
    assert update["version"] == "0.18.2-0222"
    assert update["previous_manifest_sha256"] == (
        "c60b5a3c326dcc8c3c66236b866e67a026d6e8399740a3eae7a772928dc9f04c"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == SIDECAR_ALLOW_LIST_SCOPE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1224
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_sidecar_allow_list_scope_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_sidecar_allow_list_scope(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["sidecar_allow_list_scope"] == manifest["sidecar_allow_list_scope"]


SIDECAR_IDENTITY_SCOPE_AND_BACKUP_ROW_LABELS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/mcp_capabilities.py",
        "frontend/src/components/settings/BackupRestoreSection.test.tsx",
        "frontend/src/components/settings/BackupRestoreSection.tsx",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
    }
)


def _before_sidecar_identity_scope_and_backup_row_labels(manifest):
    manifest = _before_sidecar_allow_list_scope(manifest)
    key = "sidecar_identity_scope_and_backup_row_labels"
    update = manifest[key]
    assert update["base_commit"] == "0cbb8323a1196a3a2992970d2b25bb83d4272fe1"
    assert update["beads"] == [
        "enhancedchannelmanager-04c0u.16",
        "enhancedchannelmanager-04c0u.12.5",
    ]
    assert update["version"] == "0.18.2-0221"
    assert update["previous_manifest_sha256"] == (
        "20736fa62e01360eb4cdb8fa761af71c6ff7c5da6d749fe0cf46ff7c74250d40"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        SIDECAR_IDENTITY_SCOPE_AND_BACKUP_ROW_LABELS_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1224
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_sidecar_identity_scope_and_backup_row_labels_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_sidecar_identity_scope_and_backup_row_labels(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["sidecar_identity_scope_and_backup_row_labels"]
        == manifest["sidecar_identity_scope_and_backup_row_labels"]
    )


SECURITY_CONFIRMATIONS_AND_SIDECAR_SCOPE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/dependencies.py",
        "backend/auth/mcp_capabilities.py",
        "backend/auth/routes.py",
        "backend/routers/settings.py",
        "frontend/src/a11y/modalOverlayManifest.ts",
        "frontend/src/a11y/modalOverlaySemantics.a11y.test.ts",
        "frontend/src/components/DbasRestoreModal.tsx",
        "frontend/src/components/DbasRestoreSavedModal.tsx",
        "frontend/src/components/settings/AuthSettingsSection.test.tsx",
        "frontend/src/components/settings/AuthSettingsSection.tsx",
        "frontend/src/components/settings/BackupRestoreSection.test.tsx",
        "frontend/src/components/settings/BackupRestoreSection.tsx",
        "frontend/src/components/settings/CloudTargetsCard.backupPrompt.test.tsx",
        "frontend/src/components/settings/CloudTargetsCard.tsx",
        "frontend/src/components/settings/ConfigurationBackupCard.tsx",
        "frontend/src/components/settings/MCPSettingsSection.test.tsx",
        "frontend/src/components/settings/MCPSettingsSection.tsx",
        "frontend/src/components/settings/SyncTargetsCard.css",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.tsx",
        "frontend/src/components/settings/TLSSettingsSection.tsx",
        "frontend/src/components/settings/UserManagementSection.tsx",
        "frontend/src/cssAudits/modalResponsiveBreakpoints.audit.test.ts",
        "frontend/src/devHarness/dialogCatalog.ts",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/services/api.test.ts",
        "frontend/src/services/api.ts",
        "frontend/src/types/index.ts",
    }
)
SECURITY_CONFIRMATIONS_AND_SIDECAR_SCOPE_ADDED_FILES = frozenset(
    {
        "backend/auth/confirmations.py",
        "frontend/src/components/DbasRestoreModal.keyboard.test.tsx",
        "frontend/src/components/settings/TLSSettingsSection.deleteCertificate.test.tsx",
        "frontend/src/components/settings/UserManagementSection.test.tsx",
        "frontend/src/constants/typedConfirmations.ts",
    }
)


def _before_security_confirmations_and_sidecar_scope(manifest):
    manifest = _before_sidecar_identity_scope_and_backup_row_labels(manifest)
    key = "security_confirmations_and_sidecar_scope"
    update = manifest[key]
    assert update["base_commit"] == "65c1fb8bc68f87cacb6c1f67f9f005cf8130af77"
    assert update["beads"] == [
        "enhancedchannelmanager-04c0u.12.1",
        "enhancedchannelmanager-04c0u.15",
        "enhancedchannelmanager-04c0u.12.2",
        "enhancedchannelmanager-04c0u.12.3",
        "enhancedchannelmanager-04c0u.12.4",
        "enhancedchannelmanager-04c0u.12",
    ]
    assert update["version"] == "0.18.2-0220"
    assert update["previous_manifest_sha256"] == (
        "6a47a10b16708464acf752679036ee19276a187a5fb4b65d5b6e7e05d9092580"
    )
    assert set(update["added_files"]) == SECURITY_CONFIRMATIONS_AND_SIDECAR_SCOPE_ADDED_FILES
    assert set(update["changed_files"]) == (
        SECURITY_CONFIRMATIONS_AND_SIDECAR_SCOPE_CHANGED_FILES
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1219
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_security_confirmations_and_sidecar_scope_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_security_confirmations_and_sidecar_scope(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["security_confirmations_and_sidecar_scope"]
        == manifest["security_confirmations_and_sidecar_scope"]
    )


VERIFY_SAVED_BACKUP_DOCS_CHANGED_FILES = frozenset({*VERSION_TOUCHPOINTS})


def _before_verify_saved_backup_docs(manifest):
    manifest = _before_security_confirmations_and_sidecar_scope(manifest)
    key = "verify_saved_backup_docs_update"
    update = manifest[key]
    assert update["base_commit"] == "a9a72ac6ce2f4c705a22e708ad04ea9ef19356dc"
    assert update["beads"] == ["enhancedchannelmanager-wd2av"]
    assert update["version"] == "0.18.2-0219"
    assert update["previous_manifest_sha256"] == (
        "bc2520068d9a1b0b1cd2f5b2cdc016ac550472302dbe0c82f8468d690f9b65a3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == VERIFY_SAVED_BACKUP_DOCS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1219
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_verify_saved_backup_docs_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_verify_saved_backup_docs(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["verify_saved_backup_docs_update"]
        == manifest["verify_saved_backup_docs_update"]
    )


EPG_RELINK_SCHEDULES_DIRECT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/archive_keys.py",
        "backend/dbas/channel_reattach.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/importers/epg_sources.py",
        "backend/dbas/restore_contracts.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/services/api.ts",
    }
)


def _before_epg_relink_schedules_direct(manifest):
    manifest = _before_verify_saved_backup_docs(manifest)
    key = "epg_relink_schedules_direct_update"
    update = manifest[key]
    assert update["base_commit"] == "0712c2db54c79daaed52c64e8303d0b726daba68"
    assert update["beads"] == [
        "enhancedchannelmanager-bt3p3",
        "enhancedchannelmanager-b2ass",
        "enhancedchannelmanager-f5a5j.1",
        "enhancedchannelmanager-04c0u.12",
    ]
    assert update["version"] == "0.18.2-0218"
    assert update["previous_manifest_sha256"] == (
        "95c4fd41119618e7c6c43d6f5331fbb2fd71627355d275a5963a61c8e650ae84"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == EPG_RELINK_SCHEDULES_DIRECT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1219
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_epg_relink_schedules_direct_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_epg_relink_schedules_direct(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["epg_relink_schedules_direct_update"]
        == manifest["epg_relink_schedules_direct_update"]
    )


FASTAPI_ROUTE_RESOLUTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/requirements.in",
        "backend/requirements.txt",
        "mcp-server/requirements.in",
        "mcp-server/requirements.txt",
    }
)
FASTAPI_ROUTE_RESOLUTION_ADDED_FILES = frozenset({"backend/route_resolution.py"})


def _before_fastapi_route_resolution(manifest):
    manifest = _before_epg_relink_schedules_direct(manifest)
    key = "fastapi_route_resolution_update"
    update = manifest[key]
    assert update["base_commit"] == "cf3dbffe94335ee4ec942f1706d29da06aaf6a84"
    assert update["beads"] == [
        "enhancedchannelmanager-g4pnh",
        "enhancedchannelmanager-gflo5.1",
        "enhancedchannelmanager-wf6dq.24",
        "enhancedchannelmanager-da8kc",
        "enhancedchannelmanager-r7dww",
        "enhancedchannelmanager-uzt5e",
        "enhancedchannelmanager-wfz8z",
    ]
    assert update["version"] == "0.18.2-0217"
    assert update["previous_manifest_sha256"] == (
        "7009c92610d000d853c1af868e1d4344168bcc0f34352c47e4d7b6e288161640"
    )
    assert set(update["added_files"]) == FASTAPI_ROUTE_RESOLUTION_ADDED_FILES
    assert set(update["changed_files"]) == FASTAPI_ROUTE_RESOLUTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1218
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_fastapi_route_resolution_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_fastapi_route_resolution(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["fastapi_route_resolution_update"]
        == manifest["fastapi_route_resolution_update"]
    )


DOCS_CREDS_SMALL_FIXES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/date_placeholders.py",
        "backend/dbas/importers/epg_sources.py",
        "backend/entrypoint.sh",
        "backend/routers/cloud_targets.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/components/settings/CloudTargetEditor.credentialEdit.test.tsx",
        "frontend/src/components/settings/CloudTargetEditor.tsx",
        "mcp-server/tools/cloud_targets.py",
    }
)


def _before_docs_creds_small_fixes(manifest):
    manifest = _before_fastapi_route_resolution(manifest)
    key = "docs_creds_small_fixes_update"
    update = manifest[key]
    assert update["base_commit"] == "854f5629d391ac24801f5a4a4b2502c85500fdf8"
    assert update["beads"] == [
        "enhancedchannelmanager-ybr3u",
        "enhancedchannelmanager-v7d37",
        "enhancedchannelmanager-qq0na",
        "enhancedchannelmanager-7iblv",
        "enhancedchannelmanager-mevqr",
        "enhancedchannelmanager-63lik",
        "enhancedchannelmanager-w8vei",
        "enhancedchannelmanager-om12r",
        "enhancedchannelmanager-2ixgf.4",
    ]
    assert update["version"] == "0.18.2-0216"
    assert update["previous_manifest_sha256"] == (
        "436182fe97df3e39539e67c085589f4880bf08d73ae77dac850882174e1fa283"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DOCS_CREDS_SMALL_FIXES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1218
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_docs_creds_small_fixes_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_docs_creds_small_fixes(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["docs_creds_small_fixes_update"]
        == manifest["docs_creds_small_fixes_update"]
    )


NUMBERING_ANSWER_KEPT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/components/NumberingConflictDialog.tsx",
    }
)

NUMBERING_ANSWER_KEPT_ADDED_FILES = frozenset(
    {"frontend/src/components/NumberingConflictDialog.test.tsx"}
)


def _before_numbering_answer_kept(manifest):
    manifest = _before_docs_creds_small_fixes(manifest)
    key = "numbering_answer_kept_update"
    update = manifest[key]
    assert update["base_commit"] == "1acf45bea67833a489eb5240b4249519dd3f15bb"
    assert update["beads"] == ["enhancedchannelmanager-h2b95"]
    assert update["version"] == "0.18.2-0215"
    assert update["previous_manifest_sha256"] == (
        "2ce849fd4e7e43e6df359d476545ddf5b53f1e48853790df52dd84d1f07eef8f"
    )
    assert set(update["added_files"]) == NUMBERING_ANSWER_KEPT_ADDED_FILES
    assert set(update["changed_files"]) == NUMBERING_ANSWER_KEPT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1217
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_numbering_answer_kept_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_numbering_answer_kept(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["numbering_answer_kept_update"]
        == manifest["numbering_answer_kept_update"]
    )


CI_TRANSIENT_RERUN_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_ci_transient_rerun(manifest):
    manifest = _before_numbering_answer_kept(manifest)
    key = "ci_transient_rerun_update"
    update = manifest[key]
    assert update["base_commit"] == "bae8c48d2a1c4b4aa69b05bd47b5e39f1605f594"
    assert update["beads"] == ["enhancedchannelmanager-yhxx7"]
    assert update["version"] == "0.18.2-0214"
    assert update["previous_manifest_sha256"] == (
        "e968e36b24fa4fc22f19f4b2335139e053c2114ddd82977c9821988fd4de7811"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CI_TRANSIENT_RERUN_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1217
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ci_transient_rerun_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ci_transient_rerun(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ci_transient_rerun_update"] == manifest["ci_transient_rerun_update"]


CLEAN_STOP_BREAKER_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/entrypoint.sh",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/task_engine.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tls/https_server.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/hooks/useChannelPipelineExecution.test.ts",
        "frontend/src/hooks/useChannelPipelineExecution.ts",
        "frontend/src/test/mocks/handlers.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tests/test_hjtln20_rollback_in_progress.py",
        "mcp-server/tests/test_y3m6o1_pipeline_terminal_status.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)

CLEAN_STOP_BREAKER_ADDED_FILES = frozenset(
    {"backend/clean_shutdown.py", "backend/run_on_refresh_breaker.py"}
)


def _before_clean_stop_breaker(manifest):
    manifest = _before_ci_transient_rerun(manifest)
    key = "clean_stop_breaker_update"
    update = manifest[key]
    assert update["base_commit"] == "ff58df955593e7efafa82e90b76da9774da470ae"
    assert update["beads"] == ["enhancedchannelmanager-hzhg3"]
    assert update["version"] == "0.18.2-0213"
    assert update["previous_manifest_sha256"] == (
        "1adda20624241a53a789c7768ae2aa6910c48166d1de9f73d521aa01a985f072"
    )
    assert set(update["added_files"]) == CLEAN_STOP_BREAKER_ADDED_FILES
    assert set(update["changed_files"]) == CLEAN_STOP_BREAKER_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1215
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_clean_stop_breaker_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_clean_stop_breaker(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["clean_stop_breaker_update"] == manifest["clean_stop_breaker_update"]


EDGE_DISTFILES_FALLBACK_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_edge_distfiles_fallback(manifest):
    manifest = _before_clean_stop_breaker(manifest)
    key = "edge_distfiles_fallback_update"
    update = manifest[key]
    assert update["base_commit"] == "5e64001586d5ba0feaf3d02ead6cda87903ca4c8"
    assert update["beads"] == ["enhancedchannelmanager-rxnn5"]
    assert update["version"] == "0.18.2-0212"
    assert update["previous_manifest_sha256"] == (
        "8ed65c392fe1f26e50e25d636abfe2294ec9ac2e577faa8ceb26c0a812972be6"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == EDGE_DISTFILES_FALLBACK_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1215
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_edge_distfiles_fallback_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_edge_distfiles_fallback(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["edge_distfiles_fallback_update"]
        == manifest["edge_distfiles_fallback_update"]
    )


TEST_ORDER_ISOLATION_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_test_order_isolation(manifest):
    manifest = _before_edge_distfiles_fallback(manifest)
    key = "test_order_isolation_update"
    update = manifest[key]
    assert update["base_commit"] == "14a7593d4bb9b6a80a2887910c31de86d7dcaea2"
    assert update["beads"] == ["enhancedchannelmanager-q0xgi"]
    assert update["version"] == "0.18.2-0211"
    assert update["previous_manifest_sha256"] == (
        "76444da460fb324a97005cad79a033d9e97112d57d9a2cd719164c158dd472fb"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == TEST_ORDER_ISOLATION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1215
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_test_order_isolation_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_test_order_isolation(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["test_order_isolation_update"]
        == manifest["test_order_isolation_update"]
    )


TEST_EVENT_LOOP_ISOLATION_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_test_event_loop_isolation(manifest):
    manifest = _before_test_order_isolation(manifest)
    key = "test_event_loop_isolation_update"
    update = manifest[key]
    assert update["base_commit"] == "1b6911f4ef71f9a2a80f1736aba180921dc0d253"
    assert update["beads"] == ["enhancedchannelmanager-9lwaq"]
    assert update["version"] == "0.18.2-0210"
    assert update["previous_manifest_sha256"] == (
        "ac56e547252bc57ed4d16bd44f393ac39bc377acc19f4d8206f4d79ac0b85726"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == TEST_EVENT_LOOP_ISOLATION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1215
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_test_event_loop_isolation_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_test_event_loop_isolation(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["test_event_loop_isolation_update"]
        == manifest["test_event_loop_isolation_update"]
    )


FRONTEND_ID_TEXT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/App.bulkCreateStaging.test.tsx",
        "frontend/src/components/ChannelsPane.stagedSideEffects.test.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.test.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.tsx",
        "frontend/src/components/MergeChannelsModal.test.tsx",
        "frontend/src/components/MergeChannelsModal.tsx",
        "frontend/src/hooks/dedupMergeStaging.test.ts",
        "frontend/src/hooks/useAddStreamDedup.ts",
        "frontend/src/hooks/useDedupOnDrop.ts",
        "frontend/src/utils/stagedLedgerStorage.test.ts",
        "frontend/src/utils/stagedLedgerStorage.ts",
    }
)


def _before_frontend_id_text(manifest):
    manifest = _before_test_event_loop_isolation(manifest)
    key = "frontend_id_text_update"
    update = manifest[key]
    assert update["base_commit"] == "1615d4147b87566c159b35674ed621907c4672d5"
    assert update["beads"] == ["enhancedchannelmanager-qths6"]
    assert update["version"] == "0.18.2-0209"
    assert update["previous_manifest_sha256"] == (
        "8d479525dcba11557844a63bfa662eb5c72fceee72999949e854f737cbe70db3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == FRONTEND_ID_TEXT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1215
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_frontend_id_text_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_frontend_id_text(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["frontend_id_text_update"] == manifest["frontend_id_text_update"]


NULL_NAME_AND_ID_TEXT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_evaluator.py",
        "backend/channel_pipeline_executor.py",
        "backend/routers/channels.py",
        "frontend/src/components/tabs/M3UChangesTab.test.tsx",
        "frontend/src/components/tabs/M3UChangesTab.tsx",
        "frontend/src/hooks/useEditMode.groupDeletePreflight.test.ts",
        "frontend/src/hooks/useEditMode.stagedGroups.test.ts",
        "frontend/src/hooks/useEditMode.ts",
    }
)


def _before_null_name_and_id_text(manifest):
    manifest = _before_frontend_id_text(manifest)
    key = "null_name_and_id_text_update"
    update = manifest[key]
    assert update["base_commit"] == "70f001e92a77d35c8de37dbae44931ee00d0cb88"
    assert update["beads"] == [
        "enhancedchannelmanager-nojvr",
        "enhancedchannelmanager-dlcay",
    ]
    assert update["version"] == "0.18.2-0208"
    assert update["previous_manifest_sha256"] == (
        "b25f5cdfc0eb5b4a6c1d61a54dc3ef82ae272a53ffeeb2ca02f2210abbe3e2fd"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == NULL_NAME_AND_ID_TEXT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1215
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_null_name_and_id_text_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_null_name_and_id_text(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["null_name_and_id_text_update"]
        == manifest["null_name_and_id_text_update"]
    )


OPERATOR_NAMES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_group_delete.py",
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/m3u_digest_template.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/epg.py",
        "backend/routers/m3u.py",
        "backend/services/event_sync_preflight.py",
        "backend/services/profile_conflict_review.py",
        "backend/stream_prober.py",
        "backend/tasks/dummy_epg_refresh.py",
        "backend/tasks/epg_refresh.py",
        "backend/tasks/m3u_digest.py",
        "backend/tasks/m3u_refresh.py",
    }
)

OPERATOR_NAMES_ADDED_FILES = frozenset({"backend/operator_names.py"})


def _before_operator_names(manifest):
    manifest = _before_null_name_and_id_text(manifest)
    key = "operator_names_update"
    update = manifest[key]
    assert update["base_commit"] == "7cf10a6ac36873002804e68aef5b0be95545f516"
    assert update["beads"] == ["enhancedchannelmanager-ly1ns"]
    assert update["version"] == "0.18.2-0207"
    assert update["previous_manifest_sha256"] == (
        "2c51e68c006a0de1a9ade2d2d2ff325e59bf1c8aaa73541c8d9be9b47806f72e"
    )
    assert set(update["added_files"]) == OPERATOR_NAMES_ADDED_FILES
    assert set(update["changed_files"]) == OPERATOR_NAMES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1214
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_operator_names_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_operator_names(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["operator_names_update"] == manifest["operator_names_update"]


COLLISION_SPEED_TEST_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_collision_speed_test(manifest):
    manifest = _before_operator_names(manifest)
    key = "collision_speed_test_update"
    update = manifest[key]
    assert update["base_commit"] == "0bed4e1d2d5883d20099f9729fc4bf9fef5bf074"
    assert update["beads"] == ["enhancedchannelmanager-dxxob"]
    assert update["version"] == "0.18.2-0206"
    assert update["previous_manifest_sha256"] == (
        "cdbd3d32527a110aaa78e979b80de1123a7bfd0dbe122aea78c1df7981abee11"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == COLLISION_SPEED_TEST_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1214
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_collision_speed_test_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_collision_speed_test(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["collision_speed_test_update"]
        == manifest["collision_speed_test_update"]
    )


LIVE_STATUS_BLOCKED_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/bandwidth_tracker.py",
        "backend/dispatcharr_client.py",
        "backend/routers/settings.py",
        "backend/stream_prober.py",
        "backend/tasks/failed_stream_reprobe.py",
        "backend/tasks/stream_probe.py",
        "frontend/src/components/SettingsModal.tsx",
        "frontend/src/services/api.ts",
    }
)

LIVE_STATUS_BLOCKED_ADDED_FILES = frozenset(
    {"frontend/src/components/SettingsModal.liveStatus.test.tsx"}
)


def _before_live_status_blocked(manifest):
    manifest = _before_collision_speed_test(manifest)
    key = "live_status_blocked_update"
    update = manifest[key]
    assert update["base_commit"] == "d6e8822b80e01def81d1b19b9a1cc73d92947028"
    assert update["beads"] == [
        "enhancedchannelmanager-f2pw9",
        "enhancedchannelmanager-nz3y8",
    ]
    assert update["version"] == "0.18.2-0205"
    assert update["previous_manifest_sha256"] == (
        "ea440fc72fd1e2e21205eb45cba8a25403c43359801b748c16eba2ca2c500996"
    )
    assert set(update["added_files"]) == LIVE_STATUS_BLOCKED_ADDED_FILES
    assert set(update["changed_files"]) == LIVE_STATUS_BLOCKED_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_live_status_blocked_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_live_status_blocked(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["live_status_blocked_update"] == manifest["live_status_blocked_update"]


def _before_m3u_request_validation_names(manifest):
    manifest = _before_live_status_blocked(manifest)
    key = "m3u_request_validation_names_update"
    update = manifest[key]
    assert update["base_commit"] == "9f2534b57e5ad0d6b4764d377e36df9690adf1ed"
    assert update["beads"] == [
        "enhancedchannelmanager-78qyx",
        "enhancedchannelmanager-j0be1",
    ]
    assert update["version"] == "0.18.2-0204"
    assert update["previous_manifest_sha256"] == (
        "81458924a6b696cf765052a9ad5694449fbd4a50f62b3a9b57154e6073bbb07f"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == M3U_REQUEST_VALIDATION_NAMES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_request_validation_names_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_request_validation_names(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["m3u_request_validation_names_update"]
        == manifest["m3u_request_validation_names_update"]
    )


DEBUG_BUNDLE_EXPIRY_TEST_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_debug_bundle_expiry_test(manifest):
    manifest = _before_m3u_request_validation_names(manifest)
    key = "debug_bundle_expiry_test_update"
    update = manifest[key]
    assert update["base_commit"] == "50aa39789d8085f171b6b4e27bf64ff2c2d65730"
    assert update["beads"] == ["enhancedchannelmanager-d8rhw"]
    assert update["version"] == "0.18.2-0203"
    assert update["previous_manifest_sha256"] == (
        "aa6b9c0a0c0a445f9afbdec9f8e14216fb9bbf3a9285f6ea187b87ec62c10f14"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DEBUG_BUNDLE_EXPIRY_TEST_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_debug_bundle_expiry_test_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_debug_bundle_expiry_test(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["debug_bundle_expiry_test_update"]
        == manifest["debug_bundle_expiry_test_update"]
    )


SU_EXEC_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/entrypoint.sh",
    }
)


def _before_su_exec(manifest):
    manifest = _before_debug_bundle_expiry_test(manifest)
    key = "su_exec_update"
    update = manifest[key]
    assert update["base_commit"] == "f60c715529019bc9bb0d7a7147f88e3301eff39a"
    assert update["beads"] == ["enhancedchannelmanager-zazmk.2"]
    assert update["version"] == "0.18.2-0202"
    assert update["previous_manifest_sha256"] == (
        "d8eb0a0d899b1debdded5d3e119194e2fdd28bb8f84657cb9bba22f23d5f1c2c"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == SU_EXEC_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_su_exec_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_su_exec(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["su_exec_update"] == manifest["su_exec_update"]


M3U_UPSTREAM_ERRORS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dispatcharr_client.py",
        "backend/routers/m3u.py",
    }
)


def _before_m3u_upstream_errors(manifest):
    manifest = _before_su_exec(manifest)
    key = "m3u_upstream_errors_update"
    update = manifest[key]
    assert update["base_commit"] == "9b591055ef7d6dc6dcfbd00392874cc005c9901e"
    assert update["beads"] == [
        "enhancedchannelmanager-2vqp5",
        "enhancedchannelmanager-ooli5",
        "enhancedchannelmanager-r8noe",
        "enhancedchannelmanager-s2ti6",
        "enhancedchannelmanager-tkx0i",
    ]
    assert update["version"] == "0.18.2-0201"
    assert update["previous_manifest_sha256"] == (
        "e4466464e361656bf58e0598e973567b5eb33efb1c7a55e134b87b790f4ff1f3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == M3U_UPSTREAM_ERRORS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_upstream_errors_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_upstream_errors(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["m3u_upstream_errors_update"] == manifest["m3u_upstream_errors_update"]


GOSU_GO_1_26_12_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_gosu_go_1_26_12(manifest):
    manifest = _before_m3u_upstream_errors(manifest)
    key = "gosu_go_1_26_12_update"
    update = manifest[key]
    assert update["base_commit"] == "f7e924c86bd809bfb329f1d8c9437ff6779c3911"
    assert update["beads"] == ["enhancedchannelmanager-zazmk.5"]
    assert update["version"] == "0.18.2-0200"
    assert update["previous_manifest_sha256"] == (
        "b368c7cec5b39b853ecf1c4ac6a45571e571d18dc28d1ee67ea4c06f4861007f"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == GOSU_GO_1_26_12_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_gosu_go_1_26_12_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_gosu_go_1_26_12(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["gosu_go_1_26_12_update"] == manifest["gosu_go_1_26_12_update"]


BUSYBOX_ALPINE_PACKAGE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_busybox_alpine_package(manifest):
    manifest = _before_gosu_go_1_26_12(manifest)
    key = "busybox_alpine_package_update"
    update = manifest[key]
    assert update["base_commit"] == "90c23b39f201faa76643da0654b434f0bb739cc8"
    assert update["beads"] == ["enhancedchannelmanager-zazmk.1"]
    assert update["version"] == "0.18.2-0199"
    assert update["previous_manifest_sha256"] == (
        "05991234a71acb2de12969589c113e0eee8aa3b54919e68f1ed58a36ca7e35c3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BUSYBOX_ALPINE_PACKAGE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_busybox_alpine_package_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_busybox_alpine_package(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["busybox_alpine_package_update"] == manifest["busybox_alpine_package_update"]


LIBRSVG_REMOVAL_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_librsvg_removal(manifest):
    manifest = _before_busybox_alpine_package(manifest)
    key = "librsvg_removal_update"
    update = manifest[key]
    assert update["base_commit"] == "f29252f98bd368118f601f0438f3271476efdd64"
    assert update["beads"] == ["enhancedchannelmanager-zazmk.3"]
    assert update["version"] == "0.18.2-0198"
    assert update["previous_manifest_sha256"] == (
        "a78a3cafe9814b5f70168fe25a54c646b32e27bca94d24985000f9efe45f3c94"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == LIBRSVG_REMOVAL_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_librsvg_removal_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_librsvg_removal(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["librsvg_removal_update"] == manifest["librsvg_removal_update"]


FFMPEG_GATE_HARDENING_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_ffmpeg_gate_hardening(manifest):
    manifest = _before_librsvg_removal(manifest)
    key = "ffmpeg_gate_hardening_update"
    update = manifest[key]
    assert update["base_commit"] == "d1ba81d79860c4880a2dac7348e7d85f47854c1e"
    assert update["beads"] == ["enhancedchannelmanager-zazmk.4"]
    assert update["version"] == "0.18.2-0197"
    assert update["previous_manifest_sha256"] == (
        "75c0c5066164d74d81582e0d2a66b58f2acef49e14d62bb593c02d71fa8f1c80"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == FFMPEG_GATE_HARDENING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ffmpeg_gate_hardening_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ffmpeg_gate_hardening(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ffmpeg_gate_hardening_update"] == manifest["ffmpeg_gate_hardening_update"]


ALPINE_FFMPEG_PACKAGE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_alpine_ffmpeg_package(manifest):
    manifest = _before_ffmpeg_gate_hardening(manifest)
    key = "alpine_ffmpeg_package_update"
    update = manifest[key]
    assert update["base_commit"] == "24597b067f7f1683b660e59c18fd9d186c5707ff"
    assert update["beads"] == ["enhancedchannelmanager-fvbx4"]
    assert update["version"] == "0.18.2-0196"
    assert update["previous_manifest_sha256"] == (
        "6e4e3ad429a6a47465d54dc5938ba2542a7fe7d2eca781bcd834b41f9d5b047b"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == ALPINE_FFMPEG_PACKAGE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_alpine_ffmpeg_package_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_alpine_ffmpeg_package(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["alpine_ffmpeg_package_update"]
        == manifest["alpine_ffmpeg_package_update"]
    )


LIBXML2_PACKAGE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_libxml2_package(manifest):
    manifest = _before_alpine_ffmpeg_package(manifest)
    key = "libxml2_package_update"
    update = manifest[key]
    assert update["base_commit"] == "dcd1901b07753b4408f5a87c963bb7f4301883b0"
    assert update["beads"] == ["enhancedchannelmanager-m8m42"]
    assert update["version"] == "0.18.2-0195"
    assert update["previous_manifest_sha256"] == (
        "ca116a71af3d7c80931cda372d9f989e7e009866bbf006bfba4d65f94dc9711a"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == LIBXML2_PACKAGE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1213
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_libxml2_package_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_libxml2_package(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["libxml2_package_update"] == manifest["libxml2_package_update"]


def _before_clear_all_groups(manifest):
    manifest = _before_libxml2_package(manifest)
    key = "clear_all_groups_update"
    update = manifest[key]
    assert update["base_commit"] == "0527e0b2551dd0bd879e4efd6b20a7362488d266"
    assert update["beads"] == ["enhancedchannelmanager-0m06f.8.4"]
    assert update["version"] == "0.18.2-0194"
    assert update["previous_manifest_sha256"] == (
        "b8e6bbc3d87d4ca4b714a581edf0f7900802861cb918428c8047c70b9e3ffe37"
    )
    assert set(update["added_files"]) == CLEAR_ALL_GROUPS_ADDED_FILES
    assert set(update["changed_files"]) == CLEAR_ALL_GROUPS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1212
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_clear_all_groups_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_clear_all_groups(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["clear_all_groups_update"] == manifest["clear_all_groups_update"]


def _before_libffi_source_route(manifest):
    manifest = _before_clear_all_groups(manifest)
    key = "libffi_source_route_update"
    update = manifest[key]
    assert update["base_commit"] == "557df69f79bca9fbcd4be5bbb7256adacfdaa50f"
    assert update["beads"] == ["enhancedchannelmanager-9cmkx"]
    assert update["version"] == "0.18.2-0193"
    assert update["previous_manifest_sha256"] == (
        "93e3b6ddb82069b21048d182d8c269ceffe7019b596f3abf1e40bc3f57b8f8e2"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == LIBFFI_SOURCE_ROUTE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1212
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_libffi_source_route_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_libffi_source_route(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["libffi_source_route_update"] == manifest[
        "libffi_source_route_update"
    ]


BUNDLE_GROUPS_PREVIEW_ABORT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/restore_contracts.py",
        "backend/routers/channel_groups.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/services/api.ts",
    }
)


def _before_bundle_groups_preview_abort(manifest):
    manifest = _before_libffi_source_route(manifest)
    key = "bundle_groups_preview_abort_update"
    update = manifest[key]
    assert update["base_commit"] == "e6b7ae879fc6b541c6e2d255c340d86165d87967"
    assert update["beads"] == [
        "enhancedchannelmanager-0la8g",
        "enhancedchannelmanager-xyfdv",
    ]
    assert update["version"] == "0.18.2-0192"
    assert update["previous_manifest_sha256"] == (
        "11b97cbc8f6a091a39e9dc4c0ac31f4f9ce464a38a62ae854d1d5b1f54770cf8"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BUNDLE_GROUPS_PREVIEW_ABORT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1212
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_bundle_groups_preview_abort_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_bundle_groups_preview_abort(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result[
        "bundle_groups_preview_abort_update"
    ] == manifest["bundle_groups_preview_abort_update"]


MCP_TOOL_GRID_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/components/settings/MCPSettingsSection.css",
        "frontend/src/components/settings/MCPSettingsSection.test.tsx",
        "frontend/src/components/settings/MCPSettingsSection.tsx",
        "frontend/src/components/settings/mcpToolCategories.ts",
    }
)

MCP_TOOL_GRID_ADDED_FILES = frozenset(
    {"frontend/src/components/settings/mcpToolCategories.test.ts"}
)


def _before_mcp_tool_grid(manifest):
    manifest = _before_bundle_groups_preview_abort(manifest)
    key = "mcp_tool_grid_inventory_update"
    update = manifest[key]
    assert update["base_commit"] == "70da06164e02f4eba7778237c5e47916de75ca43"
    assert update["beads"] == ["enhancedchannelmanager-s5qh1"]
    assert update["version"] == "0.18.2-0191"
    assert update["previous_manifest_sha256"] == (
        "3a7e9e5fe081119c7c50c2b42d02d9742430eb1af92035c29f80d52e3e8b5d83"
    )
    assert set(update["added_files"]) == MCP_TOOL_GRID_ADDED_FILES
    assert set(update["changed_files"]) == MCP_TOOL_GRID_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1211
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_mcp_tool_grid_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_mcp_tool_grid(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result[
        "mcp_tool_grid_inventory_update"
    ] == manifest["mcp_tool_grid_inventory_update"]


def _before_group_settings_quadratic(manifest):
    manifest = _before_mcp_tool_grid(manifest)
    key = "group_settings_quadratic_update"
    update = manifest[key]
    assert update["base_commit"] == "2ee2b08a76ec7badec646adf97714124585ab0c1"
    assert update["beads"] == ["enhancedchannelmanager-3s8xh"]
    assert update["version"] == "0.18.2-0190"
    assert update["previous_manifest_sha256"] == (
        "a65355fcb2d8b5ebf6b648eca784b7868e337ebf61fccf5fd68c627d0964f9a7"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == GROUP_SETTINGS_QUADRATIC_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1211
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_group_settings_quadratic_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_group_settings_quadratic(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["group_settings_quadratic_update"]
        == manifest["group_settings_quadratic_update"]
    )


ROLLBACK_RENDER_CHANGED_FILES = frozenset(
    {*VERSION_TOUCHPOINTS, "mcp-server/tools/channel_pipeline.py"}
)

ROLLBACK_RENDER_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_hjtln37_rollback_renders_snapshot_restore.py"}
)


def _before_rollback_render(manifest):
    manifest = _before_group_settings_quadratic(manifest)
    key = "rollback_render_update"
    update = manifest[key]
    assert update["base_commit"] == "c82debfcf76072214dea5b0a34bc979e94c31201"
    assert update["beads"] == [
        "enhancedchannelmanager-hjtln.37",
        "enhancedchannelmanager-nzxew",
    ]
    assert update["version"] == "0.18.2-0189"
    assert update["previous_manifest_sha256"] == (
        "f6c9c5487cd83cf2249d19722e8b16a8d39ebc2fe599b53d2f56e2424082a1da"
    )
    assert set(update["added_files"]) == ROLLBACK_RENDER_ADDED_FILES
    assert set(update["changed_files"]) == ROLLBACK_RENDER_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1210
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rollback_render_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rollback_render(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["rollback_render_update"] == manifest["rollback_render_update"]


MCP_NO_CACHE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_mcp_no_cache(manifest):
    manifest = _before_rollback_render(manifest)
    key = "mcp_no_cache_update"
    update = manifest[key]
    assert update["base_commit"] == "93dda66a27f20525e501138086bc5a9c3912c396"
    assert update["beads"] == ["enhancedchannelmanager-wf6dq.23"]
    assert update["version"] == "0.18.2-0188"
    assert update["previous_manifest_sha256"] == (
        "f7c94bf79fb9192356a3d8498ec5beb5eab85e82f86b9b5fbe344b370717d1c7"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == MCP_NO_CACHE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1210
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_mcp_no_cache_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_mcp_no_cache(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["mcp_no_cache_update"] == manifest["mcp_no_cache_update"]


ROLLBACK_CONNECTION_GUARDS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/routers/channel_pipeline.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tools/channel_pipeline.py",
    }
)

ROLLBACK_CONNECTION_GUARDS_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_hjtln38_restore_dropped_references.py"}
)


def _before_rollback_connection_guards(manifest):
    manifest = _before_mcp_no_cache(manifest)
    key = "rollback_connection_guards_update"
    update = manifest[key]
    assert update["base_commit"] == "bf74d8b60f0ed473343ab8654b7f77e46d94e5c4"
    assert update["beads"] == [
        "enhancedchannelmanager-hjtln.39",
        "enhancedchannelmanager-hjtln.38",
    ]
    assert update["version"] == "0.18.2-0187"
    assert update["previous_manifest_sha256"] == (
        "dcd1b197b2f262eaf5769af3700b312997ecbeb61b1d20274f3da6ef8528c593"
    )
    assert set(update["added_files"]) == ROLLBACK_CONNECTION_GUARDS_ADDED_FILES
    assert set(update["changed_files"]) == ROLLBACK_CONNECTION_GUARDS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1209
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rollback_connection_guards_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rollback_connection_guards(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["rollback_connection_guards_update"]
        == manifest["rollback_connection_guards_update"]
    )


MCP_SQLITE_FLOOR_CHANGED_FILES = frozenset(
    {*VERSION_TOUCHPOINTS, "mcp-server/Dockerfile"}
)


def _before_mcp_sqlite_floor(manifest):
    manifest = _before_rollback_connection_guards(manifest)
    key = "mcp_sqlite_floor_update"
    update = manifest[key]
    assert update["base_commit"] == "46b2925c0e28024fc1c718640f629ac66e3340c2"
    assert update["beads"] == ["enhancedchannelmanager-wf6dq.22"]
    assert update["version"] == "0.18.2-0186"
    assert update["previous_manifest_sha256"] == (
        "51f949ed9bca134d59ee107595238451e99b01fe5a25a103b9c5a4b6a0f23897"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == MCP_SQLITE_FLOOR_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1209
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_mcp_sqlite_floor_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_mcp_sqlite_floor(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["mcp_sqlite_floor_update"] == manifest["mcp_sqlite_floor_update"]


SNAPSHOT_DELETED_CHANNEL_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/routers/channel_pipeline.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tools/channel_pipeline.py",
    }
)

SNAPSHOT_DELETED_CHANNEL_ADDED_FILES = frozenset(
    {"mcp-server/tests/test_hjtln36_restore_skipped_deleted_channel.py"}
)


def _before_snapshot_deleted_channel(manifest):
    manifest = _before_mcp_sqlite_floor(manifest)
    key = "snapshot_deleted_channel_update"
    update = manifest[key]
    assert update["base_commit"] == "30f0c950ddd29bf01130bbff3cceec2b873a9147"
    assert update["beads"] == ["enhancedchannelmanager-hjtln.36"]
    assert update["version"] == "0.18.2-0185"
    assert update["previous_manifest_sha256"] == (
        "90e6ec2bb0b27a38fec6bb0599b48b34532b5904a9230ae99d843a63dfafb307"
    )
    assert set(update["added_files"]) == SNAPSHOT_DELETED_CHANNEL_ADDED_FILES
    assert set(update["changed_files"]) == SNAPSHOT_DELETED_CHANNEL_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1208
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_snapshot_deleted_channel_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_snapshot_deleted_channel(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["snapshot_deleted_channel_update"]
        == manifest["snapshot_deleted_channel_update"]
    )
    added = {row["path"]: row for row in manifest["files"]}
    assert all(
        added[name]["executable"] is False
        for name in SNAPSHOT_DELETED_CHANNEL_ADDED_FILES
    )


VITEST5_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/package-lock.json",
        "frontend/src/test/jsdomBlobBridge.test.ts",
        "frontend/src/test/jsdomBlobBridge.ts",
        "frontend/src/test/setup.ts",
        "frontend/vitest.config.ts",
    }
)

VITEST5_ADDED_FILES = frozenset({"frontend/src/test/setupNodeEnvironment.test.ts"})


def _before_vitest5(manifest):
    manifest = _before_snapshot_deleted_channel(manifest)
    key = "vitest5_update"
    update = manifest[key]
    assert update["base_commit"] == "deed0e55e2008ab8e30ea521aafd52354c4b1cf5"
    assert update["beads"] == ["enhancedchannelmanager-wf6dq.7"]
    assert update["version"] == "0.18.2-0184"
    assert update["previous_manifest_sha256"] == (
        "f136787ad7667f81cb6f6dfd7cf1f0347d1d22bea627627202cace8d3346360f"
    )
    assert set(update["added_files"]) == VITEST5_ADDED_FILES
    assert set(update["changed_files"]) == VITEST5_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1207
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_vitest5_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_vitest5(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["vitest5_update"] == manifest["vitest5_update"]
    added = {row["path"]: row for row in manifest["files"]}
    assert all(added[name]["executable"] is False for name in VITEST5_ADDED_FILES)


FOCUS_JOURNAL_RETENTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/database.py",
        "backend/journal.py",
        "backend/models.py",
        "backend/tasks/cleanup.py",
        "frontend/src/components/settings/DigestGroupPicker.test.tsx",
        "frontend/src/components/settings/DigestGroupPickerModal.tsx",
    }
)


def _before_focus_journal_retention(manifest):
    manifest = _before_vitest5(manifest)
    key = "focus_journal_retention_update"
    update = manifest[key]
    assert update["base_commit"] == "f9f0f7c4a1bc264e1e6e4c06a50be0c01b79b62a"
    assert update["beads"] == [
        "enhancedchannelmanager-hjtln.35",
        "enhancedchannelmanager-wf6dq.21",
        "enhancedchannelmanager-cjrze",
    ]
    assert update["version"] == "0.18.2-0183"
    assert update["previous_manifest_sha256"] == (
        "b578fe651a3ceaf82d9db2141620baaa3cef93c507f6c3431dbc45b3710863c5"
    )
    assert set(update["added_files"]) == set()
    assert set(update["changed_files"]) == FOCUS_JOURNAL_RETENTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1207
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_focus_journal_retention_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_focus_journal_retention(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["focus_journal_retention_update"]
        == manifest["focus_journal_retention_update"]
    )


def _before_test_guards_buildkit_pin(manifest):
    manifest = _before_focus_journal_retention(manifest)
    key = "test_guards_buildkit_pin_update"
    update = manifest[key]
    assert update["base_commit"] == "2eac491e038698d52362f46a08671e59e285191f"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.15",
        "enhancedchannelmanager-wf6dq.17",
        "enhancedchannelmanager-wf6dq.18",
        "enhancedchannelmanager-9cmkx",
    ]
    assert update["version"] == "0.18.2-0182"
    assert update["previous_manifest_sha256"] == (
        "ae8ae7d7dc695564500be672ba06944d629b2ce3fa90b73f81622efc922a1709"
    )
    assert set(update["added_files"]) == set()
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1207
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_test_guards_buildkit_pin_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_test_guards_buildkit_pin(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["test_guards_buildkit_pin_update"]
        == manifest["test_guards_buildkit_pin_update"]
    )


def _before_coverage_sysmon(manifest):
    manifest = _before_test_guards_buildkit_pin(manifest)
    key = "coverage_sysmon_update"
    update = manifest[key]
    assert update["base_commit"] == "0a238691608802823b5ce9ce929e0155c874fbf6"
    assert update["beads"] == ["enhancedchannelmanager-wf6dq.11"]
    assert update["version"] == "0.18.2-0181"
    assert update["previous_manifest_sha256"] == (
        "5e744b2e8a24c0122571e387831cf81da1e21b2efb2264dfd4b992da6b3f25f2"
    )
    assert set(update["added_files"]) == set()
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1207
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_coverage_sysmon_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_coverage_sysmon(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["coverage_sysmon_update"] == manifest["coverage_sysmon_update"]


def _before_test_hygiene_undo_cache(manifest):
    manifest = _before_coverage_sysmon(manifest)
    key = "test_hygiene_undo_cache_update"
    update = manifest[key]
    assert update["base_commit"] == "8b8b322d7ac8da2a7510cbcbd3c235e891ace25f"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.12",
        "enhancedchannelmanager-wf6dq.13",
        "enhancedchannelmanager-wf6dq.9",
        "enhancedchannelmanager-u7ljj",
        "enhancedchannelmanager-wf6dq.14",
        "enhancedchannelmanager-hjtln.33",
        "enhancedchannelmanager-hjtln.32",
    ]
    assert update["version"] == "0.18.2-0180"
    assert update["previous_manifest_sha256"] == (
        "a5cebb703cfca5ad40d15e7094a3baa78d4a688eb2ef8d7b33c81fd678e96ad6"
    )
    assert set(update["added_files"]) == TEST_HYGIENE_UNDO_CACHE_ADDED_FILES
    assert set(update["changed_files"]) == TEST_HYGIENE_UNDO_CACHE_CHANGED_FILES
    assert set(update["removed_files"]) == TEST_HYGIENE_UNDO_CACHE_REMOVED_FILES
    current_paths = {row["path"] for row in manifest["files"]}
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    for path, row in update["removed_files"].items():
        assert path not in current_paths
        assert row["path"] == path
        assert set(row) == {"executable", "path", "sha256", "type"}
        previous["files"].append(dict(row))
    previous["files"].sort(key=lambda row: row["path"])
    assert len(previous["files"]) == 1209
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_test_hygiene_undo_cache_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_test_hygiene_undo_cache(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["test_hygiene_undo_cache_update"]
        == manifest["test_hygiene_undo_cache_update"]
    )


def test_test_hygiene_undo_cache_reconstruction_rejects_a_tampered_removed_row(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    tampered = json.loads(json.dumps(manifest))
    removed = tampered["test_hygiene_undo_cache_update"]["removed_files"]
    row = removed["frontend/src/hooks/useChangeHistory.ts"]
    row["sha256"] = "0" * 64
    with pytest.raises(AssertionError):
        _before_test_hygiene_undo_cache(tampered)


ROLLBACK_INCOMPLETE_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261207_1200_0065_rollback_incomplete.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.rollbackIncomplete.test.tsx",
        "mcp-server/tests/test_hjtln19_rollback_incomplete_marker.py",
    }
)

ROLLBACK_INCOMPLETE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/models.py",
        "backend/tasks/cleanup.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/channelPipeline/RollbackConfirmDialog.tsx",
        "frontend/src/hooks/useChannelPipelineExecution.ts",
        "frontend/src/services/channelPipelineApi.ts",
        "frontend/src/test/mocks/handlers.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_rollback_incomplete(manifest):
    manifest = _before_test_hygiene_undo_cache(manifest)
    key = "rollback_incomplete_update"
    update = manifest[key]
    assert update["base_commit"] == "bcc69b9a8ada64e7d09151139c1bae51a76a33b3"
    assert update["beads"] == ["enhancedchannelmanager-hjtln.19"]
    assert update["version"] == "0.18.2-0179"
    assert update["previous_manifest_sha256"] == (
        "2253a1c84c6140e2b66a135eedd0d4102ebd6a24ad9db8df24c7016b20adc071"
    )
    assert set(update["added_files"]) == ROLLBACK_INCOMPLETE_ADDED_FILES
    assert set(update["changed_files"]) == ROLLBACK_INCOMPLETE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1206
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rollback_incomplete_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rollback_incomplete(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["rollback_incomplete_update"] == manifest["rollback_incomplete_update"]


TIE_SETTING_BUILD_CACHE_ADDED_FILES = frozenset(
    {
        "frontend/src/components/tabs/SettingsTab.tieOrder.test.tsx",
    }
)

TIE_SETTING_BUILD_CACHE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/config.py",
        "backend/routers/settings.py",
        "backend/routers/stream_stats.py",
        "backend/smart_sort_evaluator.py",
        "backend/stream_prober.py",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/services/api.ts",
        "mcp-server/tools/stats.py",
    }
)


def _before_tie_setting_build_cache(manifest):
    manifest = _before_rollback_incomplete(manifest)
    key = "tie_setting_build_cache_update"
    update = manifest[key]
    assert update["base_commit"] == "4a7256d41467006913f254e6960a61851d4b7088"
    assert update["beads"] == [
        "enhancedchannelmanager-ghevq",
        "enhancedchannelmanager-34vey",
    ]
    assert update["version"] == "0.18.2-0178"
    assert update["previous_manifest_sha256"] == (
        "12d65524e51d0a74932fc64372d2ed66f6717aa654cdff2e14c0a0c79d1ba4ca"
    )
    assert set(update["added_files"]) == TIE_SETTING_BUILD_CACHE_ADDED_FILES
    assert set(update["changed_files"]) == TIE_SETTING_BUILD_CACHE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1205
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_tie_setting_build_cache_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_tie_setting_build_cache(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["tie_setting_build_cache_update"]
        == manifest["tie_setting_build_cache_update"]
    )


LOOP_TEST_EPG_HELP_ADDED_FILES = frozenset(
    {
        "mcp-server/tests/test_p58el_assign_epg_help.py",
    }
)

LOOP_TEST_EPG_HELP_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_loop_test_epg_help(manifest):
    manifest = _before_tie_setting_build_cache(manifest)
    key = "loop_test_epg_help_update"
    update = manifest[key]
    assert update["base_commit"] == "b546aeb5efea934c87ae6ca631e4ccc9e7a7600f"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.10",
        "enhancedchannelmanager-p58el",
        "enhancedchannelmanager-9cmkx",
    ]
    assert update["version"] == "0.18.2-0177"
    assert update["previous_manifest_sha256"] == (
        "836931f4a51e56e2935715ee1773e0c3ad09967491f4f483b082261f38872e9e"
    )
    assert set(update["added_files"]) == LOOP_TEST_EPG_HELP_ADDED_FILES
    assert set(update["changed_files"]) == LOOP_TEST_EPG_HELP_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1204
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_loop_test_epg_help_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_loop_test_epg_help(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["loop_test_epg_help_update"] == manifest["loop_test_epg_help_update"]


UNDO_HISTORY_LINK_EPG_ADDED_FILES = frozenset()

UNDO_HISTORY_LINK_EPG_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/App.changeHistory.test.tsx",
        "frontend/src/hooks/useChangeHistory.test.ts",
        "frontend/src/hooks/useChangeHistory.ts",
        "mcp-server/tests/test_tools.py",
        "mcp-server/tools/epg.py",
    }
)


def _before_undo_history_link_epg(manifest):
    manifest = _before_loop_test_epg_help(manifest)
    key = "undo_history_link_epg_update"
    update = manifest[key]
    assert update["base_commit"] == "9aebc79df3c3936719b7afc89a2553f58de9567f"
    assert update["beads"] == [
        "enhancedchannelmanager-hjtln.2",
        "enhancedchannelmanager-hjtln.4",
        "enhancedchannelmanager-62rgr",
    ]
    assert update["version"] == "0.18.2-0176"
    assert update["previous_manifest_sha256"] == (
        "543dd1e3bca6ce0291ec2d06207449dc284f788a6cfd94af07c98d82d9290ea3"
    )
    assert set(update["added_files"]) == UNDO_HISTORY_LINK_EPG_ADDED_FILES
    assert set(update["changed_files"]) == UNDO_HISTORY_LINK_EPG_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1204
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_undo_history_link_epg_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_undo_history_link_epg(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["undo_history_link_epg_update"] == manifest["undo_history_link_epg_update"]


EDITMODE_GROUP_DELETE_ADDED_FILES = frozenset(
    {
        "frontend/src/hooks/useEditMode.groupDeletePreflight.test.ts",
    }
)

EDITMODE_GROUP_DELETE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_group_delete.py",
        "backend/routers/channels.py",
        "frontend/src/components/ChannelsPane.groupActions.test.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/types/editMode.ts",
    }
)


def _before_editmode_group_delete(manifest):
    manifest = _before_undo_history_link_epg(manifest)
    key = "editmode_group_delete_update"
    update = manifest[key]
    assert update["base_commit"] == "7e6138ef2da9e25f108a299512470ff42bb71922"
    assert update["beads"] == ["enhancedchannelmanager-hjtln.14"]
    assert update["version"] == "0.18.2-0175"
    assert update["previous_manifest_sha256"] == (
        "27ee8b27c47cdc6103479bf20d2057a0b07844f60657732d12cd64424ba452dc"
    )
    assert set(update["added_files"]) == EDITMODE_GROUP_DELETE_ADDED_FILES
    assert set(update["changed_files"]) == EDITMODE_GROUP_DELETE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_editmode_group_delete_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_editmode_group_delete(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["editmode_group_delete_update"] == manifest["editmode_group_delete_update"]


CI_PARALLEL_NOTES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alembic/versions/20260516_1300_0014_pending_merges.py",
        "backend/alembic/versions/20260525_1200_0022_auto_creation_snapshots.py",
        "backend/alembic/versions/20260711_1200_0031_auto_creation_event_sync_config.py",
        "backend/alembic/versions/20260730_1200_0041_drop_lookup_tables.py",
        "backend/alembic/versions/20260816_1200_0043_pending_merges_unapplied_reason.py",
        "backend/auth/dependencies.py",
        "backend/auth/routes.py",
        "backend/bandwidth_tracker.py",
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/channel_pipeline_schema.py",
        "backend/cloud_storage/crypto.py",
        "backend/cloud_storage/factory.py",
        "backend/config.py",
        "backend/database.py",
        "backend/dbas/importers/logos.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/dbas/retention.py",
        "backend/dispatcharr_client.py",
        "backend/models.py",
        "backend/normalization_engine.py",
        "backend/observability.py",
        "backend/pytest.ini",
        "backend/routers/channel_merges.py",
        "backend/routers/channels.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/emby.py",
        "backend/routers/m3u.py",
        "backend/routers/stats.py",
        "backend/services/attribution_reconciler.py",
        "backend/services/event_sync_matcher.py",
        "backend/services/event_sync_resolver.py",
        "backend/services/version_check.py",
        "backend/task_scheduler.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/dbas_sync_engine.py",
        "backend/tasks/journal_noise_purge.py",
        "backend/tls/routes.py",
        "backend/tls/settings.py",
        "backend/tls/subprocess_proxy.py",
        "frontend/src/App.editModeCheckpoint.test.tsx",
        "frontend/src/components/ChannelProfilesListModal.tsx",
        "frontend/src/components/ChannelsPane.css",
        "frontend/src/components/ChannelsPane.stagedSideEffects.test.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/EditChannelModal.channelNumber.test.tsx",
        "frontend/src/components/EditChannelModal.duplicateNumber.test.tsx",
        "frontend/src/components/EditModeExitDialog.test.tsx",
        "frontend/src/components/GuideMigrationModal.test.tsx",
        "frontend/src/components/M3UGroupsModal.css",
        "frontend/src/components/ModalBase.css",
        "frontend/src/components/PrintGuideModal.test.tsx",
        "frontend/src/components/PrintGuideModal.tsx",
        "frontend/src/components/StreamsPane.test.tsx",
        "frontend/src/components/TabNavigation.css",
        "frontend/src/components/channelPipeline/AutoCreationGateBanner.css",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.css",
        "frontend/src/components/channelPipeline/ConditionEditor.test.tsx",
        "frontend/src/components/channelPipeline/EventSyncExclusionsPanel.css",
        "frontend/src/components/channelPipeline/EventSyncReviewQueue.css",
        "frontend/src/components/channelPipeline/ProviderScopedGroupPicker.test.tsx",
        "frontend/src/components/channelPipeline/ProviderScopedGroupPicker.tsx",
        "frontend/src/components/routeHierarchy.test.ts",
        "frontend/src/components/settings/AuthSettingsSection.css",
        "frontend/src/components/settings/BackupRestoreSection.css",
        "frontend/src/components/settings/BackupScheduleBanner.css",
        "frontend/src/components/settings/BackupScheduleBanner.test.tsx",
        "frontend/src/components/settings/CloudTargetEditor.test.tsx",
        "frontend/src/components/settings/CloudTargetEditor.tsx",
        "frontend/src/components/settings/CloudTargetsCard.css",
        "frontend/src/components/settings/ConfigurationBackupCard.test.tsx",
        "frontend/src/components/settings/ConfigurationBackupCard.tsx",
        "frontend/src/components/settings/LinkedAccountsSection.css",
        "frontend/src/components/settings/MCPSettingsSection.tsx",
        "frontend/src/components/settings/NormalizationEngineSection.css",
        "frontend/src/components/settings/TLSSettingsSection.css",
        "frontend/src/components/settings/TagEngineSection.css",
        "frontend/src/components/settingsSections.ts",
        "frontend/src/components/tabs/BandwidthPanel.css",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/components/tabs/EPGManagerTab.refreshAllToast.test.tsx",
        "frontend/src/components/tabs/EnhancedStatsPanel.css",
        "frontend/src/components/tabs/M3UChangesTab.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.refreshAllToast.test.tsx",
        "frontend/src/components/tabs/PendingMergesPage.css",
        "frontend/src/components/tabs/PendingMergesPage.tsx",
        "frontend/src/components/tabs/PendingMergesPage.unappliedMerge.test.tsx",
        "frontend/src/components/tabs/PopularityPanel.css",
        "frontend/src/components/tabs/ProviderStreamUsagePanel.css",
        "frontend/src/components/tabs/ProvidersPanel.css",
        "frontend/src/components/tabs/ProvidersPanel.tsx",
        "frontend/src/components/tabs/SettingsTab.css",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.probeDeferred.test.tsx",
        "frontend/src/components/tabs/SettingsTab.sectionRail.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/components/tabs/StatsTab.css",
        "frontend/src/components/tabs/UserStatsPanel.css",
        "frontend/src/components/tabs/WatchHistoryPanel.css",
        "frontend/src/hooks/useEditMode.concurrentNumbering.test.ts",
        "frontend/src/hooks/useEditMode.savePoints.test.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/hooks/useHashRoute.ts",
        "frontend/src/index.css",
        "frontend/src/services/api.ts",
        "frontend/src/services/deleteJournalRows.test.ts",
        "frontend/src/shared/common.css",
        "frontend/src/utils/formatting.ts",
        "frontend/src/utils/m3uAccountVisibility.ts",
        "frontend/src/utils/templateEngine.test.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/server.py",
        "mcp-server/tests/test_dedup.py",
        "mcp-server/tests/test_i5ic0_unapplied_merge_stays_queued.py",
        "mcp-server/tools/cloud_targets.py",
        "mcp-server/tools/dedup.py",
        "mcp-server/tools/sync_targets.py",
    }
)


def _before_ci_parallel_notes(manifest):
    manifest = _before_editmode_group_delete(manifest)
    key = "ci_parallel_notes_update"
    update = manifest[key]
    assert update["base_commit"] == "9fa7ca74d272cfb5374db26024d723056aa22433"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.3",
        "enhancedchannelmanager-hyr5s",
    ]
    assert update["version"] == "0.18.2-0174"
    assert update["previous_manifest_sha256"] == (
        "698f681e06e8e67eb0aca28084543b37a6e6c996a6269b5a37e779f1a6593e67"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CI_PARALLEL_NOTES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ci_parallel_notes_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ci_parallel_notes(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ci_parallel_notes_update"] == manifest["ci_parallel_notes_update"]


REDACT_PARTIAL_ENCODING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_telegram.py",
        "backend/channel_pipeline_engine.py",
        "backend/credential_sentinel.py",
        "backend/dbas/importers/alert_methods.py",
        "backend/log_utils.py",
        "backend/models.py",
        "backend/obfuscate.py",
        "backend/request_body_limit.py",
        "backend/routers/epg.py",
        "backend/routers/m3u.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/stream_stats.py",
        "backend/routers/tasks.py",
        "backend/tasks/m3u_change_monitor.py",
        "backend/tasks/m3u_refresh.py",
        "backend/tasks/stream_probe.py",
    }
)


def _before_redact_partial_encoding(manifest):
    manifest = _before_ci_parallel_notes(manifest)
    key = "redact_partial_encoding_update"
    update = manifest[key]
    assert update["base_commit"] == "1b2a2257b7d12afd7b2c2ef66943c11b0b6bb386"
    assert update["beads"] == ["enhancedchannelmanager-jnxki"]
    assert update["version"] == "0.18.2-0173"
    assert update["previous_manifest_sha256"] == (
        "b1ebe09d776b65d246cc407fc2b299852e8a41db66fd99246a879977e7a0d407"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == REDACT_PARTIAL_ENCODING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_redact_partial_encoding_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_redact_partial_encoding(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["redact_partial_encoding_update"] == manifest[
        "redact_partial_encoding_update"
    ]


CI_TIMEOUT_CHANGED_FILES = frozenset({*VERSION_TOUCHPOINTS})


def _before_ci_timeout(manifest):
    manifest = _before_redact_partial_encoding(manifest)
    key = "ci_timeout_update"
    update = manifest[key]
    assert update["base_commit"] == "50427553adc1e3e4ffb5a6428b5f55bcfd15ce0f"
    assert update["beads"] == [
        "enhancedchannelmanager-pm23l",
        "enhancedchannelmanager-wf6dq.3",
    ]
    assert update["version"] == "0.18.2-0172"
    assert update["previous_manifest_sha256"] == (
        "3d09a6b94649a29ed99fcd64652b69a954e4dd5cd9f18fc159548e982155a975"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CI_TIMEOUT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ci_timeout_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ci_timeout(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ci_timeout_update"] == manifest["ci_timeout_update"]


CREDENTIAL_REDACTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods.py",
        "backend/dispatcharr_client.py",
        "backend/log_utils.py",
        "backend/m3u_digest_template.py",
        "backend/obfuscate.py",
    }
)


def _before_credential_redaction(manifest):
    manifest = _before_ci_timeout(manifest)
    key = "credential_redaction_update"
    update = manifest[key]
    assert update["base_commit"] == "acf7bc9e6aabff0557a2e713abeb31426806275c"
    assert update["beads"] == ["enhancedchannelmanager-f88y3.26"]
    assert update["version"] == "0.18.2-0171"
    assert update["previous_manifest_sha256"] == (
        "6edcf62a6e50105e3b9786e6122f95c043a787d64de760d5b569655baec8e128"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CREDENTIAL_REDACTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_credential_redaction_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_credential_redaction(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["credential_redaction_update"] == manifest["credential_redaction_update"]


RTCP_FIFO_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/security/stream_outbound.py",
    }
)


def _before_rtcp_fifo(manifest):
    manifest = _before_credential_redaction(manifest)
    key = "rtcp_fifo_update"
    update = manifest[key]
    assert update["base_commit"] == "4c9d5ad2734327df15d3bece2925a80fa3204550"
    assert update["beads"] == [
        "enhancedchannelmanager-almrn",
        "enhancedchannelmanager-vkckc",
    ]
    assert update["version"] == "0.18.2-0170"
    assert update["previous_manifest_sha256"] == (
        "6e7737893d5958f4bfffd6f575c0fcc57c7c7d7e1f6870d42b761d769c03e1c3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RTCP_FIFO_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rtcp_fifo_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rtcp_fifo(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["rtcp_fifo_update"] == manifest["rtcp_fifo_update"]


BIND_KEYS_RESTORE_TZ_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/importers/ecm_settings.py",
        "backend/operator_time.py",
        "backend/routers/settings.py",
        "backend/security/stream_outbound.py",
    }
)


def _before_bind_keys_restore_tz(manifest):
    manifest = _before_rtcp_fifo(manifest)
    key = "bind_keys_restore_tz_update"
    update = manifest[key]
    assert update["base_commit"] == "b9721af53221da7f46f9703303a7c15b1899ecc1"
    assert update["beads"] == [
        "enhancedchannelmanager-dragr",
        "enhancedchannelmanager-hmdmc",
    ]
    assert update["version"] == "0.18.2-0169"
    assert update["previous_manifest_sha256"] == (
        "7722e3f2a817f4cb3fe75c818da95af6bc74d805e9cabfa952f567aeced9b7fc"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BIND_KEYS_RESTORE_TZ_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_bind_keys_restore_tz_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_bind_keys_restore_tz(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["bind_keys_restore_tz_update"]
        == manifest["bind_keys_restore_tz_update"]
    )


UDP_TIMEOUT_MODAL_FOCUS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
        "frontend/src/hooks/useModalFocusLifecycle.test.tsx",
        "frontend/src/hooks/useModalFocusLifecycle.ts",
        "frontend/src/hooks/useOwnedDialog.test.tsx",
        "frontend/src/hooks/useOwnedDialog.ts",
    }
)


def _before_udp_timeout_modal_focus(manifest):
    manifest = _before_bind_keys_restore_tz(manifest)
    key = "udp_timeout_modal_focus_update"
    update = manifest[key]
    assert update["base_commit"] == "5f0a6a5b28f023fa0d0bfe313200294cd127e9f2"
    assert update["beads"] == [
        "enhancedchannelmanager-85zm1",
        "enhancedchannelmanager-ooi0n",
    ]
    assert update["version"] == "0.18.2-0168"
    assert update["previous_manifest_sha256"] == (
        "a65e5e594bdb75f87983ba72892de91ddf6b4491196a54bf016983b25a5eca1d"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == UDP_TIMEOUT_MODAL_FOCUS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1203
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_udp_timeout_modal_focus_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_udp_timeout_modal_focus(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["udp_timeout_modal_focus_update"]
        == manifest["udp_timeout_modal_focus_update"]
    )


LOCAL_ACTIVE_WINDOW_ADDED_FILES = frozenset(
    {
        "backend/operator_time.py",
        "frontend/src/App.channelPipelineTimezone.test.tsx",
        "frontend/src/components/tabs/SettingsTab.timezoneControl.test.tsx",
        "frontend/src/components/tabs/SettingsTab.timezoneGate.test.tsx",
        "frontend/src/constants/userTimezones.ts",
        "frontend/src/utils/operatorTime.test.ts",
        "frontend/src/utils/operatorTime.ts",
    }
)

LOCAL_ACTIVE_WINDOW_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/bandwidth_tracker.py",
        "backend/channel_pipeline_engine.py",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/settings.py",
        "backend/selected_pipeline_rules.py",
        "backend/tasks/channel_pipeline.py",
        "frontend/src/App.tsx",
        "frontend/src/components/CustomSelect.test.tsx",
        "frontend/src/components/CustomSelect.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.test.tsx",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.tsx",
        "frontend/src/components/channelPipeline/RuleBuilder.test.tsx",
        "frontend/src/components/channelPipeline/RuleBuilder.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
    }
)


def _before_local_active_window(manifest):
    manifest = _before_udp_timeout_modal_focus(manifest)
    key = "local_active_window_update"
    update = manifest[key]
    assert update["base_commit"] == "283ccdbae3644c125c67b581785dad936e70c434"
    assert update["beads"] == ["enhancedchannelmanager-oo2mx"]
    assert update["version"] == "0.18.2-0167"
    assert update["previous_manifest_sha256"] == (
        "05cf17f4acfae3e00985ddafe64392bde45166b16b93c55687039d57ff54db24"
    )
    assert set(update["added_files"]) == LOCAL_ACTIVE_WINDOW_ADDED_FILES
    assert set(update["changed_files"]) == LOCAL_ACTIVE_WINDOW_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1196
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_local_active_window_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_local_active_window(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["local_active_window_update"] == manifest["local_active_window_update"]


RTP_PREVIEW_TIMEOUTS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/stream_preview.py",
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
        "frontend/src/components/channelPipeline/RollbackConfirmDialog.test.tsx",
    }
)


def _before_rtp_preview_timeouts(manifest):
    manifest = _before_local_active_window(manifest)
    key = "rtp_preview_timeouts_update"
    update = manifest[key]
    assert update["base_commit"] == "c63ddbf5b113225982e87e2b536d667c71a315b4"
    assert update["beads"] == [
        "enhancedchannelmanager-3b5t2",
        "enhancedchannelmanager-3nr44",
        "enhancedchannelmanager-49so8",
        "enhancedchannelmanager-h0tnb",
        "enhancedchannelmanager-ia19q",
        "enhancedchannelmanager-za6ta",
    ]
    assert update["version"] == "0.18.2-0166"
    assert update["previous_manifest_sha256"] == (
        "20dce974323fa5be72a63f2ee47dd66350076caf2526eb37f57927e6f9315239"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RTP_PREVIEW_TIMEOUTS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1196
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rtp_preview_timeouts_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rtp_preview_timeouts(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["rtp_preview_timeouts_update"]
        == manifest["rtp_preview_timeouts_update"]
    )


RTMP_PROBE_CONNECT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
    }
)


def _before_rtmp_probe_connect(manifest):
    manifest = _before_rtp_preview_timeouts(manifest)
    key = "rtmp_probe_connect_update"
    update = manifest[key]
    assert update["base_commit"] == "2b899ef2dad3198555f8f231ab539f665f685499"
    assert update["beads"] == ["enhancedchannelmanager-g0zj1"]
    assert update["version"] == "0.18.2-0165"
    assert update["previous_manifest_sha256"] == (
        "d6237dcc68f76c28fccc6d3cd1fa0026fdb49500e817cde730bd62f51d3e1a72"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RTMP_PROBE_CONNECT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1196
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rtmp_probe_connect_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rtmp_probe_connect(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["rtmp_probe_connect_update"] == manifest["rtmp_probe_connect_update"]


ROLLBACK_WARN_NUMBERS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/routers/channel_pipeline.py",
        "frontend/src/App.createProfileSelection.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelsPane.channelNumber.test.tsx",
        "frontend/src/components/ChannelsPane.cleanupLink.test.tsx",
        "frontend/src/components/ChannelsPane.crossGroupMove.test.tsx",
        "frontend/src/components/ChannelsPane.directNumberWrite.test.tsx",
        "frontend/src/components/ChannelsPane.duplicateNumber.test.tsx",
        "frontend/src/components/ChannelsPane.groupActions.test.tsx",
        "frontend/src/components/ChannelsPane.renumberRange.test.tsx",
        "frontend/src/components/ChannelsPane.renumberShift.test.tsx",
        "frontend/src/components/ChannelsPane.renumberStart.test.tsx",
        "frontend/src/components/ChannelsPane.selectionBar.test.tsx",
        "frontend/src/components/ChannelsPane.stagedImmediates.test.tsx",
        "frontend/src/components/ChannelsPane.stagedSideEffects.test.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/StreamsPane.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/channelPipeline/RollbackConfirmDialog.test.tsx",
        "frontend/src/components/channelPipeline/RollbackConfirmDialog.tsx",
        "frontend/src/components/channelPipeline/RollbackFieldTables.tsx",
        "frontend/src/components/channelPipeline/RollbackFieldsResultDialog.tsx",
        "frontend/src/components/channelPipeline/rollbackFieldText.ts",
        "frontend/src/components/tabs/ChannelManagerTab.test.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/devHarness/apiStub.ts",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/services/channelPipelineApi.ts",
        "frontend/src/test/mocks/handlers.ts",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)

ROLLBACK_WARN_NUMBERS_ADDED_FILES = frozenset(
    {
        "frontend/src/App.editModeRefusalNotice.test.tsx",
        "mcp-server/tests/test_96wbv_rollback_numbers.py",
        "mcp-server/tests/test_rmjpm_rollback_unmerged.py",
    }
)


def _before_rollback_warn_numbers(manifest):
    manifest = _before_rtmp_probe_connect(manifest)
    key = "rollback_warn_numbers_update"
    update = manifest[key]
    assert update["base_commit"] == "874bc89cb06fb3fa02367370b04510e634f04260"
    assert update["beads"] == [
        "enhancedchannelmanager-96wbv",
        "enhancedchannelmanager-f3sz2",
        "enhancedchannelmanager-r2n5b",
        "enhancedchannelmanager-rmjpm",
    ]
    assert update["version"] == "0.18.2-0164"
    assert update["previous_manifest_sha256"] == (
        "8820954f77d459037e69aa52553513deb386f30fe2debf08c338046e199e17d3"
    )
    assert set(update["added_files"]) == ROLLBACK_WARN_NUMBERS_ADDED_FILES
    assert set(update["changed_files"]) == ROLLBACK_WARN_NUMBERS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1193
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rollback_warn_numbers_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rollback_warn_numbers(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["rollback_warn_numbers_update"]
        == manifest["rollback_warn_numbers_update"]
    )


DBAS_LOGO_HYGIENE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/importers/logos.py",
        "backend/dbas/restore_contracts.py",
        "backend/dispatcharr_client.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/components/RestoreCompleteSummary.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/services/api.ts",
    }
)


def _before_dbas_logo_hygiene(manifest):
    manifest = _before_rollback_warn_numbers(manifest)
    key = "dbas_logo_hygiene_update"
    update = manifest[key]
    assert update["base_commit"] == "304f76208cc3d75a33eba5647052998bee731a98"
    assert update["beads"] == [
        "enhancedchannelmanager-260mc",
        "enhancedchannelmanager-8if3b",
        "enhancedchannelmanager-z3ggk",
    ]
    assert update["version"] == "0.18.2-0163"
    assert update["previous_manifest_sha256"] == (
        "a964870827b5d92fc7202a5effe1e43025916c20f6099695d3240296a469cb45"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DBAS_LOGO_HYGIENE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1193
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dbas_logo_hygiene_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dbas_logo_hygiene(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["dbas_logo_hygiene_update"] == manifest["dbas_logo_hygiene_update"]
    )


def _before_pool_heal_rollback_warn(manifest):
    manifest = _before_dbas_logo_hygiene(manifest)
    key = "pool_heal_rollback_warn_update"
    update = manifest[key]
    assert update["base_commit"] == "df8ddd874caf105d28656e49907a3c7a285eed6e"
    assert update["beads"] == [
        "enhancedchannelmanager-hjtln.30",
        "enhancedchannelmanager-xc5l9",
    ]
    assert update["version"] == "0.18.2-0162"
    assert update["previous_manifest_sha256"] == (
        "239791415de54ada5a63b560c6ed5b57200ee872f367f5864236783cd76cf761"
    )
    assert set(update["added_files"]) == POOL_HEAL_ROLLBACK_WARN_ADDED_FILES
    assert set(update["changed_files"]) == POOL_HEAL_ROLLBACK_WARN_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1187
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_pool_heal_rollback_warn_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_pool_heal_rollback_warn(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["pool_heal_rollback_warn_update"]
        == manifest["pool_heal_rollback_warn_update"]
    )


EVENT_SYNC_PIN_DETACH_ADDED_FILES = frozenset(
    {
        "frontend/src/App.reconcileDropNotice.test.tsx",
    }
)

EVENT_SYNC_PIN_DETACH_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_schema.py",
        "backend/routers/channel_pipeline.py",
        "backend/services/event_sync_cleanup.py",
        "backend/services/event_sync_preflight.py",
        "backend/stream_prober.py",
        "frontend/src/App.createProfileSelection.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/components/StreamsPane.tsx",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.test.tsx",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.tsx",
        "frontend/src/types/eventSync.ts",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_event_sync_pin_detach(manifest):
    manifest = _before_pool_heal_rollback_warn(manifest)
    key = "event_sync_pin_detach_update"
    update = manifest[key]
    assert update["base_commit"] == "6c3f3f66bff180f92967fdc499de7b39cbe0e52b"
    assert update["beads"] == [
        "enhancedchannelmanager-c48tm",
        "enhancedchannelmanager-g73sm",
        "enhancedchannelmanager-q0iva",
        "enhancedchannelmanager-tmviz",
        "enhancedchannelmanager-xvame",
    ]
    assert update["version"] == "0.18.2-0161"
    assert update["previous_manifest_sha256"] == (
        "4e21299c39b2e16ff1bdf93d5b428b4c3d3283cd3bce3cccb06656759c828965"
    )
    assert set(update["added_files"]) == EVENT_SYNC_PIN_DETACH_ADDED_FILES
    assert set(update["changed_files"]) == EVENT_SYNC_PIN_DETACH_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1186
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_event_sync_pin_detach_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_event_sync_pin_detach(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["event_sync_pin_detach_update"]
        == manifest["event_sync_pin_detach_update"]
    )


STALL_BITRATE_PICKER_ADDED_FILES = frozenset(
    {
        "frontend/src/hooks/useOwnedDialog.test.tsx",
    }
)

STALL_BITRATE_PICKER_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/config.py",
        "backend/media_bitrate.py",
        "backend/stream_prober.py",
        "frontend/src/components/DummyEPGProfileModal.tsx",
        "frontend/src/components/DummyEPGSourceModal.tsx",
        "frontend/src/components/settings/DigestGroupPicker.test.tsx",
        "frontend/src/components/settings/DigestGroupPickerModal.tsx",
        "frontend/src/components/settings/DigestPatternList.tsx",
        "frontend/src/components/settings/LinkedAccountsSection.tsx",
        "frontend/src/components/settings/TagEngineSection.tsx",
        "frontend/src/components/tabs/EPGManagerTab.tsx",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/hooks/useOwnedDialog.ts",
        "frontend/src/utils/regexEscape.ts",
    }
)


def _before_stall_bitrate_picker(manifest):
    manifest = _before_event_sync_pin_detach(manifest)
    key = "stall_bitrate_picker_update"
    update = manifest[key]
    assert update["base_commit"] == "02c581851eb0a94f09519e1f322e3c5140b88121"
    assert update["beads"] == [
        "enhancedchannelmanager-0m06f.6.4",
        "enhancedchannelmanager-q8gcm",
        "enhancedchannelmanager-udu9m",
    ]
    assert update["version"] == "0.18.2-0160"
    assert update["previous_manifest_sha256"] == (
        "c9ad79c0f6d0d66ccec891320b25cd5af9cab897879ec7b1eea522a307a3463a"
    )
    assert set(update["added_files"]) == STALL_BITRATE_PICKER_ADDED_FILES
    assert set(update["changed_files"]) == STALL_BITRATE_PICKER_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1185
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stall_bitrate_picker_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stall_bitrate_picker(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["stall_bitrate_picker_update"]
        == manifest["stall_bitrate_picker_update"]
    )


PROBE_INPUT_FORMAT_POLICY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/routers/stream_preview.py",
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
        "backend/tasks/playback_probe.py",
    }
)


def _before_probe_input_format_policy(manifest):
    manifest = _before_stall_bitrate_picker(manifest)
    key = "probe_input_format_policy_update"
    update = manifest[key]
    assert update["base_commit"] == "97704f6a8272523e3e71dd88c131cfa42745bf36"
    assert update["beads"] == ["enhancedchannelmanager-043iy"]
    assert update["version"] == "0.18.2-0159"
    assert update["previous_manifest_sha256"] == (
        "12c398300266ba2d4082a8ff959d3e3f6b1f754d5511905b7fc412f7d65a4635"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PROBE_INPUT_FORMAT_POLICY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1185
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_probe_input_format_policy_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_probe_input_format_policy(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["probe_input_format_policy_update"]
        == manifest["probe_input_format_policy_update"]
    )


DIGEST_GROUP_PICKER_ADDED_FILES = frozenset(
    {
        "frontend/src/components/settings/DigestGroupPicker.test.tsx",
        "frontend/src/components/settings/DigestGroupPickerModal.tsx",
        "frontend/src/utils/regexEscape.ts",
    }
)

DIGEST_GROUP_PICKER_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/a11y/modalOverlayManifest.ts",
        "frontend/src/a11y/modalOverlaySemantics.a11y.test.ts",
        "frontend/src/components/settings/DigestPatternList.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/devHarness/dialogCatalog.ts",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/services/api.ts",
    }
)


def _before_digest_group_picker(manifest):
    manifest = _before_probe_input_format_policy(manifest)
    key = "digest_group_picker_update"
    update = manifest[key]
    assert update["base_commit"] == "5cb4f16e34db0c4daaca87f719fe95ea31d7213d"
    assert update["beads"] == [
        "enhancedchannelmanager-jdqpf",
        "enhancedchannelmanager-y6vi1",
    ]
    assert update["version"] == "0.18.2-0158"
    assert update["previous_manifest_sha256"] == (
        "7c27a9887f038d7fd2f10c6dcb4bbf1eb04a031b78e9da319c0e67091a34f0b7"
    )
    assert set(update["added_files"]) == DIGEST_GROUP_PICKER_ADDED_FILES
    assert set(update["changed_files"]) == DIGEST_GROUP_PICKER_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1182
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_digest_group_picker_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_digest_group_picker(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["digest_group_picker_update"]
        == manifest["digest_group_picker_update"]
    )


HLS_RELAY_SEGMENT_EXTENSION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/security/stream_outbound.py",
        "backend/stream_prober.py",
    }
)


def _before_hls_relay_segment_extension(manifest):
    manifest = _before_digest_group_picker(manifest)
    key = "hls_relay_segment_extension_update"
    update = manifest[key]
    assert update["base_commit"] == "de880b298cfccd3816ddff3c5ca1634ce3210045"
    assert update["beads"] == ["enhancedchannelmanager-yupfg"]
    assert update["version"] == "0.18.2-0157"
    assert update["previous_manifest_sha256"] == (
        "b3d1e79f80e9de9486949e16f974f122e081e2533f7521fc821ca6c41fbdea06"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == HLS_RELAY_SEGMENT_EXTENSION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1182
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_hls_relay_segment_extension_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_hls_relay_segment_extension(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["hls_relay_segment_extension_update"]
        == manifest["hls_relay_segment_extension_update"]
    )


ECM_SIDE_PROBE_ERRORS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/models.py",
        "backend/security/ssrf.py",
        "backend/stream_prober.py",
        "backend/tasks/failed_stream_reprobe.py",
        "frontend/src/components/ChannelsPane.css",
        "frontend/src/components/StreamListItem.test.tsx",
        "frontend/src/components/StreamListItem.tsx",
        "frontend/src/types/index.ts",
    }
)


def _before_ecm_side_probe_errors(manifest):
    manifest = _before_hls_relay_segment_extension(manifest)
    key = "ecm_side_probe_errors_update"
    update = manifest[key]
    assert update["base_commit"] == "ad6be1dde4215db76be0dcead8038b6eb3530c3c"
    assert update["beads"] == ["enhancedchannelmanager-q7yir"]
    assert update["version"] == "0.18.2-0156"
    assert update["previous_manifest_sha256"] == (
        "3969feba71fd343f28d5c78b8fcb6e45779e5b09b09e6571641e5a8aee640e42"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == ECM_SIDE_PROBE_ERRORS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1182
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ecm_side_probe_errors_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ecm_side_probe_errors(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["ecm_side_probe_errors_update"]
        == manifest["ecm_side_probe_errors_update"]
    )


RESTORE_LOGO_MATCH_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/importers/logos.py",
        "backend/dbas/restore_contracts.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/components/RestoreCompleteSummary.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/services/api.ts",
    }
)


def _before_restore_logo_match(manifest):
    manifest = _before_ecm_side_probe_errors(manifest)
    key = "restore_logo_match_ambiguity_update"
    update = manifest[key]
    assert update["base_commit"] == "fa7f9f90c049c74b7e4a7cd890fa425410534cd1"
    assert update["beads"] == ["enhancedchannelmanager-5j4sd"]
    assert update["version"] == "0.18.2-0155"
    assert update["previous_manifest_sha256"] == (
        "5208cee921875b1adb6c209830eb40957ee49b4c00c5d6bdc82df13bbf38bcbb"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RESTORE_LOGO_MATCH_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1182
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restore_logo_match_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restore_logo_match(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["restore_logo_match_ambiguity_update"]
        == manifest["restore_logo_match_ambiguity_update"]
    )


PROBE_CAPS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/stream_prober.py",
        "backend/tasks/black_screen_scan.py",
        "frontend/src/components/tabs/SettingsTab.tsx",
    }
)


def _before_probe_caps(manifest):
    manifest = _before_restore_logo_match(manifest)
    key = "probe_caps_and_health_push_update"
    update = manifest[key]
    assert update["base_commit"] == "86e3a9e4511656f6c4865779cf7ce44fc12042f2"
    assert update["beads"] == [
        "enhancedchannelmanager-2llmm",
        "enhancedchannelmanager-0tse9",
    ]
    assert update["version"] == "0.18.2-0154"
    assert update["previous_manifest_sha256"] == (
        "012c165dbc1b70d2a65dacfd42abb339480fef601186f6c90806d172d1114670"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PROBE_CAPS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1182
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_probe_caps_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_probe_caps(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["probe_caps_and_health_push_update"]
        == manifest["probe_caps_and_health_push_update"]
    )


def _before_backup_logo_collision(manifest):
    manifest = _before_probe_caps(manifest)
    key = "backup_logo_filename_collision_update"
    update = manifest[key]
    assert update["base_commit"] == "5aa809272f791b96f59189709be5af7a277e8e34"
    assert update["beads"] == ["enhancedchannelmanager-v74pe"]
    assert update["version"] == "0.18.2-0153"
    assert update["previous_manifest_sha256"] == (
        "9acf4c008f7eb4294d20000d088286ae04c429c816217d1ed756b7d5b7121072"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == BACKUP_LOGO_COLLISION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1182
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_backup_logo_collision_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_backup_logo_collision(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["backup_logo_filename_collision_update"]
        == manifest["backup_logo_filename_collision_update"]
    )


STALL_DETECTION_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261203_1300_0064_stream_stalled.py",
        "frontend/src/components/tabs/SettingsTab.stalled.test.tsx",
    }
)

STALL_DETECTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/config.py",
        "backend/media_bitrate.py",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/settings.py",
        "backend/routers/stream_stats.py",
        "backend/smart_sort_evaluator.py",
        "backend/stream_prober.py",
        "frontend/src/components/GuideMigrationModal.test.tsx",
        "frontend/src/components/GuideMigrationModal.tsx",
        "frontend/src/components/StreamListItem.tsx",
        "frontend/src/components/settings/SmartSortPointsStrategy.test.tsx",
        "frontend/src/components/tabs/SettingsTab.resdet.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/components/tabs/SettingsTab.unstable.test.tsx",
        "frontend/src/services/api.ts",
        "frontend/src/types/index.ts",
    }
)


def _before_stall_detection(manifest):
    manifest = _before_backup_logo_collision(manifest)
    key = "stall_detection_and_focus_update"
    update = manifest[key]
    assert update["base_commit"] == "c6806d294be84b71d886e77089aa71104b479dd5"
    assert update["beads"] == [
        "enhancedchannelmanager-c1r3h",
        "enhancedchannelmanager-8lqg7",
        "enhancedchannelmanager-l3und.2",
    ]
    assert update["version"] == "0.18.2-0152"
    assert update["previous_manifest_sha256"] == (
        "baabc66077dc0f0ce4bf1a8a1fa87c36bb02f1281c87626c733c4cad01f0311b"
    )
    assert set(update["added_files"]) == STALL_DETECTION_ADDED_FILES
    assert set(update["changed_files"]) == STALL_DETECTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1180
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stall_detection_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stall_detection(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["stall_detection_and_focus_update"]
        == manifest["stall_detection_and_focus_update"]
    )


DBAS_RELATIVE_LOGO_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/channel_reattach.py",
        "backend/dbas/importers/logos.py",
        "backend/dbas/restore_contracts.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync_engine.py",
        "frontend/src/components/RestoreCompleteSummary.test.tsx",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/services/api.ts",
    }
)


def _before_dbas_relative_logo_urls(manifest):
    manifest = _before_stall_detection(manifest)
    key = "dbas_relative_logo_urls_update"
    update = manifest[key]
    assert update["base_commit"] == "6da3549ce11d1b23978b2a3598461cfc6ae34c02"
    assert update["beads"] == ["enhancedchannelmanager-v4bh6"]
    assert update["version"] == "0.18.2-0151"
    assert update["previous_manifest_sha256"] == (
        "2731f4683a10570753f431bf3a8a6184948787a62ea29283fc81f0874887205a"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DBAS_RELATIVE_LOGO_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1180
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dbas_relative_logo_urls_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dbas_relative_logo_urls(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["dbas_relative_logo_urls_update"]
        == manifest["dbas_relative_logo_urls_update"]
    )


NESTED_PARAMS_ADDED_FILES = frozenset(
    {
        "backend/channel_pipeline_action_shape.py",
        "mcp-server/tests/test_gh1055_nested_action_params.py",
    }
)

NESTED_PARAMS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_rule_analyzer.py",
        "backend/channel_pipeline_schema.py",
        "backend/models.py",
        "backend/regex_lint.py",
        "backend/routers/channel_pipeline.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_nested_params(manifest):
    manifest = _before_dbas_relative_logo_urls(manifest)
    key = "channel_pipeline_nested_params_update"
    update = manifest[key]
    assert update["base_commit"] == "f478faca6fab21e37d1442967a5bb89f3bd9bc82"
    assert update["beads"] == ["enhancedchannelmanager-7f1v1"]
    assert update["version"] == "0.18.2-0150"
    assert update["previous_manifest_sha256"] == (
        "86547b3ab524dbcb71749707fb2f3d5cfebc6e20fbec711e0d8f7a9ef8e56859"
    )
    assert set(update["added_files"]) == NESTED_PARAMS_ADDED_FILES
    assert set(update["changed_files"]) == NESTED_PARAMS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1178
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_nested_params_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_nested_params(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["channel_pipeline_nested_params_update"]
        == manifest["channel_pipeline_nested_params_update"]
    )


M3U_DIGEST_INCLUDE_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261203_1200_0063_m3u_digest_include_patterns.py",
        "frontend/src/components/settings/DigestPatternList.tsx",
        "mcp-server/tests/test_w17a3_digest_include_patterns.py",
    }
)

M3U_DIGEST_INCLUDE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/models.py",
        "backend/routers/m3u_digest.py",
        "backend/tasks/m3u_digest.py",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.digestError.test.tsx",
        "frontend/src/components/tabs/SettingsTab.sectionRail.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/types/index.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/m3u.py",
    }
)


def _before_m3u_digest_include(manifest):
    manifest = _before_nested_params(manifest)
    key = "m3u_digest_include_patterns_update"
    update = manifest[key]
    assert update["base_commit"] == "cb7bff6de9b70956670e9cb2d581e75cdfb1800a"
    assert update["beads"] == ["enhancedchannelmanager-w17a3"]
    assert update["version"] == "0.18.2-0149"
    assert update["previous_manifest_sha256"] == (
        "d216cb70d59d4a7946ef638b7d193e1489ed4663f23b5ae6f02a47604c31a45c"
    )
    assert set(update["added_files"]) == M3U_DIGEST_INCLUDE_ADDED_FILES
    assert set(update["changed_files"]) == M3U_DIGEST_INCLUDE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1175
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_digest_include_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_digest_include(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["m3u_digest_include_patterns_update"]
        == manifest["m3u_digest_include_patterns_update"]
    )


BLACK_SCREEN_FANOUT_ADDED_FILES = frozenset()

BLACK_SCREEN_FANOUT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/stream_prober.py",
        "backend/tasks/black_screen_scan.py",
    }
)


def _before_black_screen_fanout(manifest):
    manifest = _before_m3u_digest_include(manifest)
    key = "black_screen_scan_bounded_fanout_update"
    update = manifest[key]
    assert update["base_commit"] == "7207b0512809aadc9f27baaf7b26c6efda333451"
    assert update["beads"] == ["enhancedchannelmanager-52lid"]
    assert update["version"] == "0.18.2-0148"
    assert update["previous_manifest_sha256"] == (
        "d517d1f25e7992e682f91ea309463adc03595efba9e7f860d0bc81416c7652f3"
    )
    assert set(update["added_files"]) == BLACK_SCREEN_FANOUT_ADDED_FILES
    assert set(update["changed_files"]) == BLACK_SCREEN_FANOUT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1175
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_black_screen_fanout_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_black_screen_fanout(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["black_screen_scan_bounded_fanout_update"]
        == manifest["black_screen_scan_bounded_fanout_update"]
    )


SMART_SORT_TIES_ADDED_FILES = frozenset()

SMART_SORT_TIES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/smart_sort_evaluator.py",
        "backend/stream_prober.py",
        "mcp-server/tools/stats.py",
    }
)


def _before_smart_sort_ties(manifest):
    manifest = _before_black_screen_fanout(manifest)
    key = "smart_sort_current_order_ties_update"
    update = manifest[key]
    assert update["base_commit"] == "6756a170229651c9195b9babb10fc92f2dcf5279"
    assert update["beads"] == ["enhancedchannelmanager-qjb3e"]
    assert update["version"] == "0.18.2-0147"
    assert update["previous_manifest_sha256"] == (
        "49d58e7a6bd94080a3152fbe6eff6f8eec0e4c7c54ab9ce3546d55d4a9dd5962"
    )
    assert set(update["added_files"]) == SMART_SORT_TIES_ADDED_FILES
    assert set(update["changed_files"]) == SMART_SORT_TIES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1175
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_smart_sort_ties_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_smart_sort_ties(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["smart_sort_current_order_ties_update"]
        == manifest["smart_sort_current_order_ties_update"]
    )


PLAYBACK_PROBE_UNSTABLE_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261202_1400_0061_playback_stability.py",
        "backend/alembic/versions/20261202_1500_0062_unstable_playback.py",
        "backend/tasks/playback_probe.py",
        "frontend/src/components/tabs/SettingsTab.unstable.test.tsx",
    }
)

PLAYBACK_PROBE_UNSTABLE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/config.py",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/settings.py",
        "backend/routers/stream_stats.py",
        "backend/routers/tasks.py",
        "backend/smart_sort_evaluator.py",
        "backend/stream_prober.py",
        "backend/tasks/__init__.py",
        "backend/tasks/black_screen_scan.py",
        "frontend/src/components/StreamListItem.tsx",
        "frontend/src/components/settings/SmartSortPointsStrategy.test.tsx",
        "frontend/src/components/tabs/SettingsTab.resdet.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/services/api.ts",
        "frontend/src/types/index.ts",
    }
)


def _before_playback_probe_unstable(manifest):
    manifest = _before_smart_sort_ties(manifest)
    key = "playback_probe_unstable_update"
    update = manifest[key]
    assert update["base_commit"] == "502adfefc6a9b13805610b7c87d85acbacbc9694"
    assert update["beads"] == ["enhancedchannelmanager-0m06f.6.5"]
    assert update["version"] == "0.18.2-0146"
    assert update["previous_manifest_sha256"] == (
        "411000b03d15bc7c8be78ed7287e1a297bc68b72b4b914cd7ca745d0911c17f8"
    )
    assert set(update["added_files"]) == PLAYBACK_PROBE_UNSTABLE_ADDED_FILES
    assert set(update["changed_files"]) == PLAYBACK_PROBE_UNSTABLE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1171
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_playback_probe_unstable_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_playback_probe_unstable(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["playback_probe_unstable_update"]
        == manifest["playback_probe_unstable_update"]
    )


HLS_SEGMENT_BITRATE_ADDED_FILES = frozenset(
    {
        "backend/hls_playlist.py",
    }
)

HLS_SEGMENT_BITRATE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/stream_prober.py",
    }
)


def _before_hls_segment_bitrate(manifest):
    manifest = _before_playback_probe_unstable(manifest)
    key = "hls_segment_bitrate_update"
    update = manifest[key]
    assert update["base_commit"] == "e1c048f3ccc53558b2552b91d77655a1052d4644"
    assert update["beads"] == ["enhancedchannelmanager-0m06f.6.8"]
    assert update["version"] == "0.18.2-0145"
    assert update["previous_manifest_sha256"] == (
        "ffcd6b67efa33aacb4e14495c06c095cd6fb2e2a98d37abff1f0774e5c3535e9"
    )
    assert set(update["added_files"]) == HLS_SEGMENT_BITRATE_ADDED_FILES
    assert set(update["changed_files"]) == HLS_SEGMENT_BITRATE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1170
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_hls_segment_bitrate_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_hls_segment_bitrate(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["hls_segment_bitrate_update"]
        == manifest["hls_segment_bitrate_update"]
    )


WEBHOOK_CHECKPOINT_ROLLBACK_ADDED_FILES = frozenset(
    {
        "backend/alembic/versions/20261202_1200_0059_task_send_to_webhook.py",
        "backend/alembic/versions/20261202_1300_0060_m3u_digest_send_to_webhook.py",
        "frontend/src/App.editModeCheckpoint.test.tsx",
        "frontend/src/components/TaskEditorModal.webhookToggle.test.tsx",
        "frontend/src/hooks/useEditMode.savePoints.test.ts",
        "mcp-server/tests/test_0m06f72_digest_webhook_setting.py",
    }
)

WEBHOOK_CHECKPOINT_ROLLBACK_CHANGED_FILES = frozenset(
    {
        "backend/alert_methods.py",
        "backend/alert_methods_webhook.py",
        "backend/channel_pipeline_engine.py",
        "backend/main.py",
        "backend/models.py",
        "backend/routers/backup.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/settings.py",
        "backend/routers/tasks.py",
        "backend/services/notification_service.py",
        "backend/task_engine.py",
        "backend/task_registry.py",
        "backend/tasks/m3u_digest.py",
        "frontend/CLAUDE.md",
        "frontend/package.json",
        "frontend/src/App.tsx",
        "frontend/src/components/ChannelsPane.tsx",
        "frontend/src/components/HistoryToolbar.tsx",
        "frontend/src/components/TaskEditorModal.tsx",
        "frontend/src/components/settings/AlertMethodModal.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.digestError.test.tsx",
        "frontend/src/components/tabs/SettingsTab.sectionRail.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/api.ts",
        "frontend/src/types/editMode.ts",
        "frontend/src/types/history.ts",
        "frontend/src/types/index.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tests/test_0hjrk_rollback.py",
        "mcp-server/tools/channel_pipeline.py",
        "mcp-server/tools/m3u.py",
    }
)


def _before_webhook_checkpoint_rollback(manifest):
    manifest = _before_hls_segment_bitrate(manifest)
    key = "webhook_checkpoint_rollback_update"
    update = manifest[key]
    assert update["base_commit"] == "825d7dfdf00dbf86a9bd056c5caa93e1a30ed46d"
    assert update["beads"] == [
        "enhancedchannelmanager-0m06f.7.1",
        "enhancedchannelmanager-0m06f.7.2",
        "enhancedchannelmanager-62ja6",
        "enhancedchannelmanager-hjtln.8",
        "enhancedchannelmanager-wf6dq.6",
    ]
    assert update["version"] == "0.18.2-0144"
    assert update["previous_manifest_sha256"] == (
        "6cad7763900aa0d82e4d3cea69ace25571fe3e3592e9cda95cd0a733dedc2c34"
    )
    assert set(update["added_files"]) == WEBHOOK_CHECKPOINT_ROLLBACK_ADDED_FILES
    assert set(update["changed_files"]) == WEBHOOK_CHECKPOINT_ROLLBACK_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1164
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_webhook_checkpoint_rollback_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_webhook_checkpoint_rollback(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["webhook_checkpoint_rollback_update"]
        == manifest["webhook_checkpoint_rollback_update"]
    )



DOCS_NODE_AND_AUTH_BANNER_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_docs_node_and_auth_banner(manifest):
    manifest = _before_webhook_checkpoint_rollback(manifest)
    key = "docs_node_and_auth_banner_update"
    update = manifest[key]
    assert update["base_commit"] == "fb770f9af63ae524a0692fe4ba9fc668bf15150f"
    assert update["beads"] == [
        "enhancedchannelmanager-wf6dq.6",
        "enhancedchannelmanager-04c0u.12",
    ]
    assert update["version"] == "0.18.2-0143"
    assert update["previous_manifest_sha256"] == (
        "879cf3434b40be5406265a237d4c3f9cf495d2f53db0a396c1ccdcd5b45ca264"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DOCS_NODE_AND_AUTH_BANNER_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1164
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_docs_node_and_auth_banner_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_docs_node_and_auth_banner(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["docs_node_and_auth_banner_update"]
        == manifest["docs_node_and_auth_banner_update"]
    )


DOCS_SCREENSHOTS_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_docs_screenshots(manifest):
    manifest = _before_docs_node_and_auth_banner(manifest)
    key = "docs_screenshots_update"
    update = manifest[key]
    assert update["base_commit"] == "fd125aeeb01aba51b92a924adbf67abeee2fd651"
    assert update["beads"] == ["enhancedchannelmanager-gk4d0"]
    assert update["version"] == "0.18.2-0142"
    assert update["previous_manifest_sha256"] == (
        "ef443cfb723c8a3111d4534f45e70c96c399e39dca8e5d811427c554dd8f5d27"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DOCS_SCREENSHOTS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1164
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_docs_screenshots_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_docs_screenshots(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["docs_screenshots_update"] == manifest["docs_screenshots_update"]


ALERT_WEBHOOK_AND_DOCS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods.py",
        "backend/credential_sentinel.py",
        "backend/dbas/importers/alert_methods.py",
        "backend/models.py",
        "backend/routers/alert_methods.py",
        "backend/services/notification_service.py",
        "frontend/src/components/settings/AlertMethodModal.css",
        "frontend/src/components/settings/AlertMethodModal.test.tsx",
        "frontend/src/components/settings/AlertMethodModal.tsx",
        "frontend/src/components/settings/AlertMethodsSection.test.tsx",
        "frontend/src/components/settings/AlertMethodsSection.tsx",
    }
)


def _before_alert_webhook_and_docs(manifest):
    manifest = _before_docs_screenshots(manifest)
    key = "alert_webhook_and_docs_update"
    update = manifest[key]
    assert update["base_commit"] == "b62c0c0ecfdd34e3edf91fa3012f60bafe59ce5c"
    assert update["beads"] == [
        "enhancedchannelmanager-8hatb",
        "enhancedchannelmanager-qguc7",
    ]
    assert update["version"] == "0.18.2-0141"
    assert update["previous_manifest_sha256"] == (
        "3d202d49c88dc78c3e4bb87750f1a7f273a98c4ca4795b7869b4f8cb02384908"
    )
    assert update["added_files"] == ["backend/alert_methods_webhook.py"]
    assert set(update["changed_files"]) == ALERT_WEBHOOK_AND_DOCS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1163
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_alert_webhook_and_docs_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_alert_webhook_and_docs(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["alert_webhook_and_docs_update"] == manifest[
        "alert_webhook_and_docs_update"
    ]


UX_CONTRAST_AND_COPY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/components/SettingsModal.css",
        "frontend/src/components/SettingsModal.tsx",
        "frontend/src/components/tabs/EnhancedStatsPanel.css",
    }
)


def _before_ux_contrast_and_copy(manifest):
    manifest = _before_alert_webhook_and_docs(manifest)
    key = "ux_contrast_and_copy_update"
    update = manifest[key]
    assert update["base_commit"] == "2639b61ed13a330250016eb2d9bab91439f31ce6"
    assert update["beads"] == [
        "enhancedchannelmanager-l3und.1",
        "enhancedchannelmanager-ys384",
    ]
    assert update["version"] == "0.18.2-0140"
    assert update["previous_manifest_sha256"] == (
        "dcb46334416ebe11236486583d87ec3b8e17d015f1e264f6772556b94bd10c5f"
    )
    assert update["added_files"] == [
        "frontend/src/components/SettingsModal.apiKeyHelp.test.tsx",
        "frontend/src/cssAudits/contrastHardcodedColor.audit.test.ts",
    ]
    assert set(update["changed_files"]) == UX_CONTRAST_AND_COPY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1161
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ux_contrast_and_copy_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ux_contrast_and_copy(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ux_contrast_and_copy_update"] == manifest[
        "ux_contrast_and_copy_update"
    ]


def _before_probe_accuracy_and_mutex(manifest):
    manifest = _before_ux_contrast_and_copy(manifest)
    key = "probe_accuracy_and_mutex_update"
    update = manifest[key]
    assert update["base_commit"] == "115be481a626dabdb4ff131a71769d28c40edddb"
    assert update["beads"] == [
        "enhancedchannelmanager-0m06f.6.3",
        "enhancedchannelmanager-0m06f.6.4",
        "enhancedchannelmanager-hjtln.26",
        "enhancedchannelmanager-hjtln.28",
    ]
    assert update["version"] == "0.18.2-0139"
    assert update["previous_manifest_sha256"] == (
        "15807020044f383c7a57348c381595216c6d46c9a93658d552cf4e948bff26bc"
    )
    assert update["added_files"] == [
        "backend/alembic/versions/20261201_1200_0058_stream_download_throughput.py",
        "backend/media_bitrate.py",
        "mcp-server/tests/test_hjtln26_revert_run_mutex_messages.py",
    ]
    assert set(update["changed_files"]) == PROBE_ACCURACY_AND_MUTEX_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1158
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_probe_accuracy_and_mutex_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_probe_accuracy_and_mutex(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["probe_accuracy_and_mutex_update"] == manifest[
        "probe_accuracy_and_mutex_update"
    ]


LOGGING_AND_FORWARDING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_discord.py",
        "backend/bandwidth_tracker.py",
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/discord_markdown.py",
        "backend/jellyfin_client.py",
        "backend/log_utils.py",
        "backend/plex_client.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/settings.py",
        "backend/services/pipeline_write_plan.py",
        "backend/stream_prober.py",
        "backend/tls/subprocess_proxy.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/hooks/useChannelPipelineExecution.test.ts",
        "frontend/src/hooks/useChannelPipelineExecution.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_logging_and_forwarding(manifest):
    manifest = _before_probe_accuracy_and_mutex(manifest)
    key = "logging_and_forwarding_update"
    update = manifest[key]
    assert update["base_commit"] == "cab3353aab560618d5f8e2ce7a1e09136021f3a6"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.16",
        "enhancedchannelmanager-f88y3.23",
        "enhancedchannelmanager-f88y3.24",
        "enhancedchannelmanager-hjtln.23",
        "enhancedchannelmanager-hjtln.25",
        "enhancedchannelmanager-hjtln.27",
    ]
    assert update["version"] == "0.18.2-0138"
    assert update["previous_manifest_sha256"] == (
        "766ed83aa7ec882c0deddea4a0942f1efc892ab1e9d58be0596500ce677226fc"
    )
    assert update["added_files"] == [
        "mcp-server/tests/test_hjtln23_rollback_confirm.py",
        "mcp-server/tests/test_hjtln25_commit_timeout.py",
    ]
    assert set(update["changed_files"]) == LOGGING_AND_FORWARDING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1156
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_logging_and_forwarding_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_logging_and_forwarding(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["logging_and_forwarding_update"] == manifest[
        "logging_and_forwarding_update"
    ]


ROLLBACK_SAFETY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/entrypoint.sh",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/task_engine.py",
        "backend/tls/https_server.py",
        "backend/tls/subprocess_proxy.py",
        "frontend/src/services/channelPipelineApi.ts",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_rollback_safety(manifest):
    manifest = _before_logging_and_forwarding(manifest)
    key = "rollback_safety_update"
    update = manifest[key]
    assert update["base_commit"] == "a54b502dcc0f8b47117ac64e06696fa2b05a5bcb"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.22",
        "enhancedchannelmanager-hjtln.20",
        "enhancedchannelmanager-hjtln.22",
        "enhancedchannelmanager-hjtln.24",
    ]
    assert update["version"] == "0.18.2-0137"
    assert update["previous_manifest_sha256"] == (
        "2d98aa56cfd3d58b8765bfa343d7740dd63d6eb2077e0e5073c9a92dc6248b5d"
    )
    assert update["added_files"] == [
        "mcp-server/tests/test_hjtln20_rollback_in_progress.py"
    ]
    assert set(update["changed_files"]) == ROLLBACK_SAFETY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_rollback_safety_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_rollback_safety(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["rollback_safety_update"] == manifest["rollback_safety_update"]


ROUTER_LOG_REDACTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/log_utils.py",
        "backend/obfuscate.py",
        "backend/routers/alert_methods.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channel_merges.py",
        "backend/routers/client_errors.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/epg.py",
        "backend/routers/event_sync_exclusions.py",
        "backend/routers/event_sync_reviews.py",
        "backend/routers/health.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/normalization.py",
        "backend/routers/profiles.py",
        "backend/routers/settings.py",
        "backend/routers/stats.py",
        "backend/routers/stream_stats.py",
        "backend/routers/streams.py",
        "backend/routers/sync_targets.py",
        "backend/routers/tags.py",
        "backend/routers/tasks.py",
        "backend/tasks/m3u_refresh.py",
    }
)


def _before_router_log_redaction(manifest):
    manifest = _before_rollback_safety(manifest)
    key = "router_log_redaction_update"
    update = manifest[key]
    assert update["base_commit"] == "4dce33953b2dab3ae155c76b7c6b6e1f17948cbf"
    assert update["beads"] == [
        "enhancedchannelmanager-f88y3.15",
        "enhancedchannelmanager-f88y3.21",
        "enhancedchannelmanager-hjtln.15",
    ]
    assert update["version"] == "0.18.2-0136"
    assert update["previous_manifest_sha256"] == (
        "73b25fc58bc7e256bc074251fe32c00de576181886ea789c9cb4497a2927910d"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == ROUTER_LOG_REDACTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_router_log_redaction_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_router_log_redaction(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["router_log_redaction_update"] == manifest[
        "router_log_redaction_update"
    ]


JOURNAL_ROLLBACK_INTEGRITY_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/database.py",
        "backend/journal.py",
        "backend/log_utils.py",
        "backend/models.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/epg.py",
        "backend/routers/m3u.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tests/test_0hjrk_rollback.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_journal_rollback_integrity(manifest):
    manifest = _before_router_log_redaction(manifest)
    key = "journal_rollback_integrity_update"
    update = manifest[key]
    assert update["base_commit"] == "ef3b8d2afeddfe6063a4f6d499fd3f8563ae8100"
    assert update["bead"] == "enhancedchannelmanager-f88y3.20"
    assert update["version"] == "0.18.2-0135"
    assert update["previous_manifest_sha256"] == (
        "aa258ca6ad75401b1ca49123d7f4b40e4c810c213c6285c5050158b56d3c6035"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == JOURNAL_ROLLBACK_INTEGRITY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_journal_rollback_integrity_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_journal_rollback_integrity(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["journal_rollback_integrity_update"] == manifest[
        "journal_rollback_integrity_update"
    ]


STORED_TEXT_REDACTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/cloud_storage/dropbox_adapter.py",
        "backend/cloud_storage/onedrive_adapter.py",
        "backend/cloud_storage/upload_security.py",
        "backend/database.py",
        "backend/dbas/custom_stream_fallback.py",
        "backend/dbas/importers/channels.py",
        "backend/dbas/importers/epg_sources.py",
        "backend/dbas/importers/groups_profiles.py",
        "backend/dbas/importers/logos.py",
        "backend/dbas/importers/m3u_accounts.py",
        "backend/dbas/importers/settings_agents.py",
        "backend/dbas/importers/users.py",
        "backend/journal.py",
        "backend/log_utils.py",
        "backend/models.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channels.py",
        "backend/routers/emby.py",
        "backend/routers/epg.py",
        "backend/routers/journal.py",
        "backend/routers/normalization.py",
        "backend/routers/profile_conflict_reviews.py",
        "backend/services/profile_conflict_review.py",
        "backend/stream_prober.py",
        "backend/task_engine.py",
        "backend/task_scheduler.py",
        "backend/tasks/black_screen_scan.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/cleanup.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_restore.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/dummy_epg_refresh.py",
        "backend/tasks/epg_refresh.py",
        "backend/tasks/failed_stream_reprobe.py",
        "backend/tasks/journal_noise_purge.py",
        "backend/tasks/m3u_change_monitor.py",
        "backend/tasks/m3u_digest.py",
        "backend/tasks/m3u_refresh.py",
        "backend/tasks/popularity_calculation.py",
        "backend/tasks/stats_v2_rollup.py",
        "backend/tasks/stream_probe.py",
        "backend/tasks/struck_stream_cleanup.py",
        "backend/tasks/yaml_backup.py",
        "backend/template_engine.py",
        "frontend/src/components/tabs/JournalTab.actionTypeLabels.test.tsx",
        "frontend/src/components/tabs/JournalTab.test.tsx",
        "frontend/src/components/tabs/JournalTab.tsx",
    }
)


def _before_stored_text_redaction(manifest):
    manifest = _before_journal_rollback_integrity(manifest)
    key = "stored_text_redaction_update"
    update = manifest[key]
    assert update["base_commit"] == "455d77f3a8086f8f009a665c2137461540063917"
    assert update["bead"] == "enhancedchannelmanager-f88y3.14"
    assert update["version"] == "0.18.2-0134"
    assert update["previous_manifest_sha256"] == (
        "a45e4a04d9f065a12c4657d362a5e3d75ffa88bcae8d8b4a08bd158ef717c735"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == STORED_TEXT_REDACTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_stored_text_redaction_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_stored_text_redaction(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["stored_text_redaction_update"] == manifest[
        "stored_text_redaction_update"
    ]


PIP_REMOVAL_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/tls/dns_providers/__init__.py",
        "backend/tls/dns_providers/route53.py",
        "mcp-server/Dockerfile",
    }
)


def _before_pip_removal(manifest):
    manifest = _before_stored_text_redaction(manifest)
    key = "pip_removal_update"
    update = manifest[key]
    assert update["base_commit"] == "8fc97517d7870caecbc8949a72032a9cc4500f27"
    assert update["bead"] == "enhancedchannelmanager-f88y3.6"
    assert update["version"] == "0.18.2-0133"
    assert update["previous_manifest_sha256"] == (
        "672a53a6d72580e621ed66fada8a6d8d3646b3d1e0f635893118712971505620"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PIP_REMOVAL_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_pip_removal_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_pip_removal(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["pip_removal_update"] == manifest["pip_removal_update"]


def _before_capture_redaction(manifest):
    manifest = _before_pip_removal(manifest)
    key = "capture_redaction_update"
    update = manifest[key]
    assert update["base_commit"] == "9c265f548905e742ebbab58538a22cb0edbcf307"
    assert update["bead"] == "enhancedchannelmanager-hjtln.18"
    assert update["version"] == "0.18.2-0132"
    assert update["previous_manifest_sha256"] == (
        "0266c11cf8bfefae0075591b34104fa030d94a3546ec8b6f8ff1ef16ab2abd7f"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CAPTURE_REDACTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_capture_redaction_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_capture_redaction(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["capture_redaction_update"] == manifest["capture_redaction_update"]


INTEGRITY_LOGGING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/log_utils.py",
        "backend/routers/channel_pipeline.py",
        "backend/services/pipeline_write_plan.py",
        "backend/tasks/m3u_change_monitor.py",
        "backend/tasks/m3u_refresh.py",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/types/channelPipeline.ts",
        "mcp-server/tests/test_0hjrk_rollback.py",
        "mcp-server/tools/channel_pipeline.py",
    }
)


def _before_integrity_logging(manifest):
    manifest = _before_capture_redaction(manifest)
    key = "integrity_logging_update"
    update = manifest[key]
    assert update["base_commit"] == "bc0b55bc6942e2b586293fa1e5f62d392f1c8b00"
    assert update["bead"] == "enhancedchannelmanager-hjtln.9"
    assert update["version"] == "0.18.2-0131"
    assert update["previous_manifest_sha256"] == (
        "4b81166c84a8c215485edbccbf457c27b7827210762b8ef75b0da122ad205b87"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == INTEGRITY_LOGGING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1155
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_integrity_logging_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_integrity_logging(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["integrity_logging_update"] == manifest["integrity_logging_update"]


COMBINED_BATCH_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_group_reparent.py",
        "backend/dbas/channel_reattach.py",
        "backend/dbas/restore_artifact.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/dummy_epg.py",
        "backend/routers/m3u.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/normalization.py",
        "backend/routers/stream_stats.py",
        "backend/routers/tags.py",
        "backend/routers/tasks.py",
        "backend/services/pipeline_write_plan.py",
        "backend/tasks/dbas_sync_engine.py",
        "backend/tasks/m3u_refresh.py",
        "backend/tasks/stream_probe.py",
        "backend/yaml_safety.py",
        "frontend/package-lock.json",
        "frontend/src/components/DummyEPGManagerSection.tsx",
        "frontend/src/components/ExistingChannelReattachNotice.test.tsx",
        "frontend/src/components/ExistingChannelReattachNotice.tsx",
        "frontend/src/components/GuideMigrationModal.test.tsx",
        "frontend/src/components/GuideMigrationModal.tsx",
        "frontend/src/components/M3UProfileModal.tsx",
        "frontend/src/components/ProfileConflictReviewModal.test.tsx",
        "frontend/src/components/settings/TagEngineSection.test.tsx",
        "frontend/src/components/settings/TagEngineSection.tsx",
        "frontend/src/components/tabs/M3UManagerTab.tsx",
        "frontend/src/services/api.ts",
        "mcp-server/_endpoint_contracts.py",
        "mcp-server/tools/channel_groups.py",
    }
)

COMBINED_BATCH_ADDED_FILES = frozenset(
    {
        "frontend/src/components/DummyEPGManagerSection.adminAccess.test.tsx",
        "frontend/src/components/M3UProfileModal.adminAccess.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.adminAccess.test.tsx",
        "frontend/src/utils/adminAccessError.test.ts",
        "frontend/src/utils/adminAccessError.ts",
        "mcp-server/tests/test_hjtln11_delete_group_channels.py",
    }
)


def _before_combined_batch(manifest):
    manifest = _before_integrity_logging(manifest)
    key = "combined_batch_update"
    update = manifest[key]
    assert update["base_commit"] == "0e9b6de12b2f22ff3371f3a086a1bdfeb67de944"
    assert update["bead"] == "enhancedchannelmanager-hjtln.11"
    assert update["version"] == "0.18.2-0130"
    assert update["previous_manifest_sha256"] == (
        "861d7f580d7dec32388787757c8216e24741987eb3413d3b4f6638444a238f22"
    )
    assert set(update["added_files"]) == COMBINED_BATCH_ADDED_FILES
    assert set(update["changed_files"]) == COMBINED_BATCH_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in COMBINED_BATCH_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1149
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_combined_batch_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_combined_batch(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["combined_batch_update"] == manifest["combined_batch_update"]


ALERT_ROUTING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods.py",
        "backend/alert_methods_discord.py",
        "backend/alert_methods_smtp.py",
        "backend/alert_methods_telegram.py",
        "backend/config.py",
        "backend/dbas/importers/ecm_settings.py",
        "backend/dbas/restore_artifact.py",
        "backend/dbas/restore_contracts.py",
        "backend/dbas/restore_orchestrator.py",
        "backend/journal_residue.py",
        "backend/models.py",
        "backend/routers/alert_methods.py",
        "backend/routers/emby.py",
        "backend/routers/m3u_digest.py",
        "backend/routers/notifications.py",
        "backend/routers/settings.py",
        "backend/services/notification_service.py",
        "backend/services/profile_conflict_review.py",
        "backend/services/version_check.py",
        "backend/stream_prober.py",
        "backend/task_engine.py",
        "backend/task_scheduler.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/dbas_backup.py",
        "backend/tasks/dbas_sync.py",
        "backend/tasks/m3u_digest.py",
        "frontend/src/a11y/modalOverlayManifest.ts",
        "frontend/src/a11y/modalOverlaySemantics.a11y.test.ts",
        "frontend/src/components/RestoreCompleteSummary.tsx",
        "frontend/src/components/TaskEditorModal.tsx",
        "frontend/src/components/settings/AlertMethodsSection.css",
        "frontend/src/components/settings/AlertMethodsSection.test.tsx",
        "frontend/src/components/settings/AlertMethodsSection.tsx",
        "frontend/src/components/settings/ChannelPipelineSafetyCap.test.tsx",
        "frontend/src/components/settings/DeduplicationSettingsSection.test.tsx",
        "frontend/src/components/settings/EmbyIntegrationSection.test.tsx",
        "frontend/src/components/settings/JellyfinIntegrationSection.test.tsx",
        "frontend/src/components/settings/MultiProviderAutoSyncToggle.test.tsx",
        "frontend/src/components/settings/PlexIntegrationSection.test.tsx",
        "frontend/src/components/settings/SmartSortCustomStreamsCriterion.test.tsx",
        "frontend/src/components/settings/SmartSortPointsStrategy.test.tsx",
        "frontend/src/components/settingsSections.ts",
        "frontend/src/components/tabs/SettingsTab.alertMethodGate.test.tsx",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.digestError.test.tsx",
        "frontend/src/components/tabs/SettingsTab.notificationRedaction.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/cssAudits/modalResponsiveBreakpoints.audit.test.ts",
        "frontend/src/devHarness/dialogCatalog.ts",
        "frontend/src/devHarness/dialogRenderers.tsx",
        "frontend/src/services/api.ts",
        "frontend/src/test/mocks/settings.ts",
        "frontend/src/types/index.ts",
        "mcp-server/tools/m3u.py",
        "mcp-server/tools/notifications.py",
    }
)

ALERT_ROUTING_ADDED_FILES = frozenset(
    {
        "backend/dbas/importers/alert_methods.py",
        "backend/notification_migration.py",
        "backend/notification_validation.py",
        "frontend/src/components/settings/AlertMethodModal.css",
        "frontend/src/components/settings/AlertMethodModal.test.tsx",
        "frontend/src/components/settings/AlertMethodModal.tsx",
        "frontend/src/utils/alertSources.test.ts",
        "frontend/src/utils/alertSources.ts",
    }
)


def _before_alert_routing(manifest):
    manifest = _before_combined_batch(manifest)
    key = "alert_routing_update"
    update = manifest[key]
    assert update["base_commit"] == "048c9e93402e87cdc393d75f74842ce422e7c8e4"
    assert update["bead"] == "enhancedchannelmanager-8hatb"
    assert update["version"] == "0.18.2-0129"
    assert update["previous_manifest_sha256"] == (
        "d3b09893ce8d33fdd4af5c58f4f91762f000400e1dc3fa15eba89332a29734a9"
    )
    assert set(update["added_files"]) == ALERT_ROUTING_ADDED_FILES
    assert set(update["changed_files"]) == ALERT_ROUTING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in ALERT_ROUTING_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1141
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_alert_routing_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_alert_routing(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["alert_routing_update"] == manifest["alert_routing_update"]


CSS_SYSTEM_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/components/AttributionBadge.css",
        "frontend/src/components/BackupRestoreModal.css",
        "frontend/src/components/BulkLCNFetchModal.css",
        "frontend/src/components/CSVImportModal.css",
        "frontend/src/components/CatchupBadge.css",
        "frontend/src/components/ChannelStatsDetailModal.css",
        "frontend/src/components/ChannelsPane.css",
        "frontend/src/components/CredentialReentryNotice.css",
        "frontend/src/components/DbasRestoreModal.css",
        "frontend/src/components/EditMode.css",
        "frontend/src/components/ExistingChannelReattachNotice.css",
        "frontend/src/components/LoginPage.css",
        "frontend/src/components/LogoMissBanner.css",
        "frontend/src/components/M3UProfileModal.css",
        "frontend/src/components/MergeChannelsModal.css",
        "frontend/src/components/ModalBase.css",
        "frontend/src/components/PrintGuideModal.css",
        "frontend/src/components/ProfileConflictReviewModal.css",
        "frontend/src/components/ProtectedRoute.css",
        "frontend/src/components/RestoreProgress.css",
        "frontend/src/components/ScheduledTasksSection.css",
        "frontend/src/components/ServerGroupsModal.css",
        "frontend/src/components/SettingsModal.css",
        "frontend/src/components/SetupPage.css",
        "frontend/src/components/StreamDedupModal.css",
        "frontend/src/components/StreamProfilesListModal.css",
        "frontend/src/components/StreamReattachNotice.css",
        "frontend/src/components/TypeToConfirmDialog.css",
        "frontend/src/components/channelPipeline/ActionEditor.css",
        "frontend/src/components/channelPipeline/BulkRuleSettingsModal.css",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.css",
        "frontend/src/components/channelPipeline/CircuitBreakerBanner.css",
        "frontend/src/components/channelPipeline/ConditionEditor.css",
        "frontend/src/components/channelPipeline/EventSyncExclusionsPanel.css",
        "frontend/src/components/channelPipeline/EventSyncReviewQueue.css",
        "frontend/src/components/channelPipeline/ProviderScopedGroupPicker.css",
        "frontend/src/components/channelPipeline/RuleBuilder.css",
        "frontend/src/components/settings/AlertMethodsSection.css",
        "frontend/src/components/settings/AuthSettingsSection.css",
        "frontend/src/components/settings/BackupRestoreSection.css",
        "frontend/src/components/settings/EncryptedBackupCard.css",
        "frontend/src/components/settings/EventSyncTeamAliasesSection.css",
        "frontend/src/components/settings/LinkedAccountsSection.css",
        "frontend/src/components/settings/MCPSettingsSection.css",
        "frontend/src/components/settings/MCPSettingsSection.tsx",
        "frontend/src/components/settings/NormalizationEngineSection.css",
        "frontend/src/components/settings/SyncTargetsCard.css",
        "frontend/src/components/settings/TLSSettingsSection.css",
        "frontend/src/components/settings/TagEngineSection.css",
        "frontend/src/components/settings/UserManagementSection.css",
        "frontend/src/components/tabs/ChannelManagerTab.css",
        "frontend/src/components/tabs/EPGManagerTab.css",
        "frontend/src/components/tabs/JournalTab.css",
        "frontend/src/components/tabs/PendingMergesPage.css",
        "frontend/src/components/tabs/ProviderStreamUsagePanel.css",
        "frontend/src/components/tabs/SettingsTab.css",
        "frontend/src/components/tabs/StatsTab.css",
        "frontend/src/cssAudits/cssTokenFallbackBaseline.ts",
        "frontend/src/cssAudits/cssTokenResolution.audit.test.ts",
        "frontend/src/index.css",
    }
)

CSS_SYSTEM_ADDED_FILES = frozenset(
    {
        "frontend/src/cssAudits/materialIconsBase.audit.test.ts",
        "frontend/src/cssAudits/statStripMetricRole.audit.test.ts",
    }
)


def _before_css_system(manifest):
    manifest = _before_alert_routing(manifest)
    key = "css_system_update"
    update = manifest[key]
    assert update["base_commit"] == "f52b934554d590b8a56b0643177663392b6f87c2"
    assert update["bead"] == "enhancedchannelmanager-xx1cn"
    assert update["version"] == "0.18.2-0128"
    assert update["previous_manifest_sha256"] == (
        "3df886a129a24ddf8b97a471d77c25b3c7ce72b0d58ca9c8aa91fb23a3cb8b6e"
    )
    assert set(update["added_files"]) == CSS_SYSTEM_ADDED_FILES
    assert set(update["changed_files"]) == CSS_SYSTEM_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in CSS_SYSTEM_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1139
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_css_system_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_css_system(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["css_system_update"] == manifest["css_system_update"]


APK_TOOLS_ROUTE_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_apk_tools_route(manifest):
    manifest = _before_css_system(manifest)
    key = "apk_tools_route_update"
    update = manifest[key]
    assert update["base_commit"] == "ca904dc60d5cfe238e721e98938adadc7ee926e5"
    assert update["bead"] == "enhancedchannelmanager-9cmkx"
    assert update["version"] == "0.18.2-0127"
    assert update["previous_manifest_sha256"] == (
        "e672d39124c86094135f05b0ea6f62c8e06bbd8b464f36cf6ef49d476d509a00"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == APK_TOOLS_ROUTE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1139
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_apk_tools_route_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_apk_tools_route(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["apk_tools_route_update"] == manifest["apk_tools_route_update"]


UX_BATCHES_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_group_delete.py",
        "backend/dispatcharr_client.py",
        "backend/epg_matching.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
        "backend/routers/epg.py",
        "backend/routers/health.py",
        "backend/routers/m3u.py",
        "backend/tasks/channel_pipeline.py",
        "backend/tasks/dbas_backup.py",
        "frontend/src/App.tsx",
        "frontend/src/components/BulkEPGAssignModal.css",
        "frontend/src/components/BulkEPGAssignModal.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.test.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.tsx",
        "frontend/src/components/ScheduledTasksSection.css",
        "frontend/src/components/ScheduledTasksSection.tsx",
        "frontend/src/components/StickySectionNav.tsx",
        "frontend/src/components/StreamsPane.normalization.test.tsx",
        "frontend/src/components/StreamsPane.test.tsx",
        "frontend/src/components/StreamsPane.tsx",
        "frontend/src/components/TaskEditorModal.css",
        "frontend/src/components/TaskEditorModal.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/channelPipeline/ConditionEditor.test.tsx",
        "frontend/src/components/channelPipeline/ConditionEditor.tsx",
        "frontend/src/components/channelPipeline/EventSyncPreviewPanel.css",
        "frontend/src/components/channelPipeline/EventSyncPreviewPanel.test.tsx",
        "frontend/src/components/channelPipeline/EventSyncPreviewPanel.tsx",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.test.tsx",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.test.tsx",
        "frontend/src/components/tabs/ChannelManagerTab.tsx",
        "frontend/src/components/tabs/EPGManagerTab.tsx",
        "frontend/src/components/tabs/M3UChangesTab.test.tsx",
        "frontend/src/components/tabs/M3UChangesTab.tsx",
        "frontend/src/components/tabs/M3UManagerTab.tsx",
        "frontend/src/components/tabs/OperatorDashboard.test.tsx",
        "frontend/src/components/tabs/OperatorDashboard.tsx",
        "frontend/src/components/tabs/SettingsTab.digest.test.tsx",
        "frontend/src/components/tabs/SettingsTab.probeDeferred.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/hooks/useChannelPipelineExecution.ts",
        "frontend/src/services/api.ts",
        "frontend/src/services/channelPipelineApi.ts",
        "frontend/src/utils/m3uAccountVisibility.test.ts",
        "frontend/src/utils/m3uAccountVisibility.ts",
        "mcp-server/tests/test_p2_channel_groups.py",
        "mcp-server/tests/test_tools.py",
        "mcp-server/tools/channel_groups.py",
        "mcp-server/tools/epg.py",
    }
)

UX_BATCHES_ADDED_FILES = frozenset(
    {
        "backend/container_diagnostics.py",
        "frontend/src/App.m3uRefreshWatch.test.tsx",
        "frontend/src/components/BackupRetentionFields.tsx",
        "frontend/src/components/BulkEPGAssignModal.requiresReview.test.tsx",
        "frontend/src/components/BulkEPGAssignModal.sharedLinks.test.tsx",
        "frontend/src/components/ScheduledTasksSection.tokens.test.tsx",
        "frontend/src/components/StickySectionNav.rename.test.tsx",
        "frontend/src/components/TaskEditorModal.backupRetention.test.tsx",
        "frontend/src/components/tabs/EPGManagerTab.refreshAllToast.test.tsx",
        "frontend/src/components/tabs/M3UManagerTab.refreshAllToast.test.tsx",
        "frontend/src/components/tabs/SettingsTab.toastNotifications.test.tsx",
        "frontend/src/hooks/useM3URefreshWatch.test.ts",
        "frontend/src/hooks/useM3URefreshWatch.ts",
        "frontend/src/utils/refreshAllTracker.test.ts",
        "frontend/src/utils/refreshAllTracker.ts",
    }
)


def _before_ux_batches(manifest):
    manifest = _before_apk_tools_route(manifest)
    key = "ux_batches_update"
    update = manifest[key]
    assert update["base_commit"] == "90de419ae4f3de4a3ed6cd4c09c31401fa05d7d0"
    assert update["bead"] == "enhancedchannelmanager-1vm5r"
    assert update["version"] == "0.18.2-0126"
    assert update["previous_manifest_sha256"] == (
        "e4b1f01edc8dff808772ece1fed83918acee26d9e72c3a72c5e7a3a0458f765d"
    )
    assert set(update["added_files"]) == UX_BATCHES_ADDED_FILES
    assert set(update["changed_files"]) == UX_BATCHES_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in UX_BATCHES_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1124
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ux_batches_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ux_batches(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ux_batches_update"] == manifest["ux_batches_update"]


NODE22_JSDOM31_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/package-lock.json",
        "frontend/src/components/channelPipeline/EventSyncRuleEditor.test.tsx",
        "frontend/src/services/api.test.ts",
        "frontend/src/test/setup.ts",
    }
)

NODE22_JSDOM31_ADDED_FILES = frozenset(
    {
        "frontend/src/test/jsdomBlobBridge.test.ts",
        "frontend/src/test/jsdomBlobBridge.ts",
    }
)


def _before_node22_jsdom31(manifest):
    manifest = _before_ux_batches(manifest)
    key = "node22_jsdom31_update"
    update = manifest[key]
    assert update["base_commit"] == "fd481ba63c1079b6e5ad28a2ac99f590c73ae890"
    assert update["bead"] == "enhancedchannelmanager-4ba6m"
    assert update["version"] == "0.18.2-0125"
    assert update["previous_manifest_sha256"] == (
        "ee58128abf265cec11dfa981e28b4362973ebcb2c711236792dedefdf6e3f765"
    )
    assert set(update["added_files"]) == NODE22_JSDOM31_ADDED_FILES
    assert set(update["changed_files"]) == NODE22_JSDOM31_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in NODE22_JSDOM31_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1122
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_node22_jsdom31_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_node22_jsdom31(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["node22_jsdom31_update"] == manifest["node22_jsdom31_update"]


SECURITY_BATCH_3_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/emby_client.py",
        "backend/pipeline_yaml_editor.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/dummy_epg.py",
        "backend/routers/emby.py",
        "backend/routers/normalization.py",
        "backend/routers/tags.py",
        "backend/tasks/dbas_restore.py",
    }
)

SECURITY_BATCH_3_ADDED_FILES = frozenset({"backend/request_body_limit.py"})


def _before_security_batch_3(manifest):
    manifest = _before_node22_jsdom31(manifest)
    key = "security_batch_3_update"
    update = manifest[key]
    assert update["base_commit"] == "5ac6440e3b6ceaf1c9acac76e966d83d7aa99ea4"
    assert update["bead"] == "enhancedchannelmanager-d5ck7"
    assert update["version"] == "0.18.2-0124"
    assert update["previous_manifest_sha256"] == (
        "4c5fcccde9873143a78f0fa5ca6c957fe10adf9b474d5370c0fdbad135103e90"
    )
    assert set(update["added_files"]) == SECURITY_BATCH_3_ADDED_FILES
    assert set(update["changed_files"]) == SECURITY_BATCH_3_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in SECURITY_BATCH_3_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1121
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_security_batch_3_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_security_batch_3(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["security_batch_3_update"] == manifest["security_batch_3_update"]


RECHARTS_3_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/package-lock.json",
        "frontend/src/components/charts/Heatmap.tsx",
        "frontend/src/components/tabs/ProvidersPanel.test.tsx",
        "frontend/src/components/tabs/ProvidersPanel.tsx",
        "frontend/src/components/tabs/StatsTab.tsx",
        "frontend/src/components/tabs/UserStatsPanel.tsx",
    }
)

RECHARTS_3_ADDED_FILES = frozenset(
    {"frontend/src/components/tabs/statsCharts.realRecharts.test.tsx"}
)


def _before_recharts_3(manifest):
    manifest = _before_security_batch_3(manifest)
    key = "recharts_3_update"
    update = manifest[key]
    assert update["base_commit"] == "2320da0459931d98953274c45afa573d3cec1675"
    assert update["bead"] == "enhancedchannelmanager-4ba6m"
    assert update["version"] == "0.18.2-0123"
    assert update["previous_manifest_sha256"] == (
        "a668f28650c67d7dc7904309cff920943cdef21d2bbfc8c89223b28508699eda"
    )
    assert set(update["added_files"]) == RECHARTS_3_ADDED_FILES
    assert set(update["changed_files"]) == RECHARTS_3_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in RECHARTS_3_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1120
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_recharts_3_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_recharts_3(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["recharts_3_update"] == manifest["recharts_3_update"]


UX_DECISIONS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/src/components/settings/MCPSettingsSection.tsx",
        "frontend/src/components/settings/SettingsSectionHeader.tsx",
        "frontend/src/components/tabs/JournalTab.css",
        "frontend/src/components/tabs/JournalTab.test.tsx",
        "frontend/src/components/tabs/JournalTab.tsx",
        "frontend/src/components/tabs/SettingsTab.sectionRail.test.tsx",
        "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/services/api.ts",
        "frontend/src/types/journal.ts",
    }
)


def _before_ux_decisions(manifest):
    manifest = _before_recharts_3(manifest)
    key = "ux_decisions_update"
    update = manifest[key]
    assert update["base_commit"] == "ccf0fd4065304ed3328ab6829082f6695c21a499"
    assert update["bead"] == "enhancedchannelmanager-d2kdg"
    assert update["version"] == "0.18.2-0122"
    assert update["previous_manifest_sha256"] == (
        "e5574fd15a8cef62a7074c55c118b4c4b283440bd366fc08ee248d2b14c859b0"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == UX_DECISIONS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1120
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ux_decisions_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ux_decisions(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ux_decisions_update"] == manifest["ux_decisions_update"]


DATA_INTEGRITY_DECISIONS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/cloud_targets.py",
        "backend/routers/event_sync_exclusions.py",
        "backend/routers/sync_targets.py",
        "frontend/src/App.tsx",
        "frontend/src/components/EditModeExitDialog.test.tsx",
        "frontend/src/components/EditModeExitDialog.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.test.tsx",
        "frontend/src/components/channelPipeline/ChannelPipelineTab.tsx",
        "frontend/src/components/channelPipeline/EventSyncExclusionsPanel.test.tsx",
        "frontend/src/components/settings/CloudTargetsCard.backupPrompt.test.tsx",
        "frontend/src/components/settings/SyncTargetsCard.test.tsx",
        "frontend/src/hooks/useEditMode.concurrentNumbering.test.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/api.ts",
        "frontend/src/services/cloudTargetsApi.ts",
        "frontend/src/types/channelPipeline.ts",
        "frontend/src/types/editMode.ts",
        "frontend/src/types/journal.ts",
        "mcp-server/tests/test_0hjrk_rollback.py",
        "mcp-server/tests/test_jcj0f_cloud_sync_targets.py",
        "mcp-server/tests/test_ti939_35_exclusions.py",
        "mcp-server/tools/channel_pipeline.py",
        "mcp-server/tools/cloud_targets.py",
        "mcp-server/tools/event_sync_exclusions.py",
        "mcp-server/tools/sync_targets.py",
    }
)

DATA_INTEGRITY_DECISIONS_ADDED_FILES = frozenset(
    {
        "frontend/src/services/deleteJournalRows.test.ts",
        "mcp-server/tests/test_hjtln7_journal_residue_note.py",
        "mcp-server/tools/_journal_residue.py",
    }
)


def _before_data_integrity_decisions(manifest):
    manifest = _before_ux_decisions(manifest)
    key = "data_integrity_decisions_update"
    update = manifest[key]
    assert update["base_commit"] == "82a12b8bf90bdce2a25b7654ce1d25d3e7fcfdde"
    assert update["bead"] == "enhancedchannelmanager-wbqlf"
    assert update["version"] == "0.18.2-0121"
    assert update["previous_manifest_sha256"] == (
        "ced1e54f0f326bcf12c57640b7d5e52d32fdd7cc79aebb3a99dabddfef255424"
    )
    assert set(update["added_files"]) == DATA_INTEGRITY_DECISIONS_ADDED_FILES
    assert set(update["changed_files"]) == DATA_INTEGRITY_DECISIONS_CHANGED_FILES
    rows = {row["path"]: row for row in manifest["files"]}
    for path in DATA_INTEGRITY_DECISIONS_ADDED_FILES:
        assert rows[path]["type"] == "file"
        assert rows[path]["executable"] is False
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1117
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_data_integrity_decisions_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_data_integrity_decisions(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["data_integrity_decisions_update"]
        == manifest["data_integrity_decisions_update"]
    )


SECURITY_SMALL_BATCH_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/auth/routes.py",
        "backend/routers/channels.py",
        "backend/routers/emby.py",
    }
)


def _before_security_small_batch(manifest):
    manifest = _before_data_integrity_decisions(manifest)
    key = "security_small_batch_update"
    update = manifest[key]
    assert update["base_commit"] == "b37b8e8f9528292b3499292b05c3c354cb5615a3"
    assert update["bead"] == "enhancedchannelmanager-04c0u.14"
    assert update["version"] == "0.18.2-0120"
    assert update["previous_manifest_sha256"] == (
        "ba03344be832c8ed47ea8d01fcdfcec8d55986de13e35bea9a7a3d1e2150f77b"
    )
    assert tuple(update["added_files"]) == ()
    assert set(update["changed_files"]) == SECURITY_SMALL_BATCH_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1117
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_security_small_batch_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_security_small_batch(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["security_small_batch_update"]
        == manifest["security_small_batch_update"]
    )


ESLINT_MINIMATCH_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "frontend/package-lock.json",
    }
)


def _before_eslint_minimatch(manifest):
    manifest = _before_security_small_batch(manifest)
    key = "eslint_minimatch_update"
    update = manifest[key]
    assert update["base_commit"] == "259e856b33cbbd88dd130e7f7cbafdf32b737a15"
    assert update["bead"] == "enhancedchannelmanager-iyw47"
    assert update["version"] == "0.18.2-0119"
    assert update["previous_manifest_sha256"] == (
        "b62ccb35919a4bd27d51fd18dea211c10eec2d8df22aae34b59b28476f7b6a30"
    )
    assert tuple(update["added_files"]) == ()
    assert set(update["changed_files"]) == ESLINT_MINIMATCH_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1117
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_eslint_minimatch_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_eslint_minimatch(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["eslint_minimatch_update"] == manifest["eslint_minimatch_update"]


def _before_editmode_journal(manifest):
    manifest = _before_eslint_minimatch(manifest)
    key = "editmode_journal_update"
    update = manifest[key]
    assert update["base_commit"] == "50214cb6eb51ab80808934801e6a4769eb7e0db4"
    assert update["bead"] == "enhancedchannelmanager-ftidn"
    assert update["version"] == "0.18.2-0118"
    assert update["previous_manifest_sha256"] == (
        "edc08ab5e729e94ff41dd9ff207244df3ade77d4f46db738168e42a58f539a73"
    )
    assert set(update["added_files"]) == EDITMODE_JOURNAL_ADDED_FILES
    assert set(update["changed_files"]) == EDITMODE_JOURNAL_CHANGED_FILES
    rows = {row["path"]: row for row in manifest["files"]}
    for path in EDITMODE_JOURNAL_ADDED_FILES:
        assert rows[path]["type"] == "file"
        assert rows[path]["executable"] is False
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert len(previous["files"]) == 1113
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_editmode_journal_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_editmode_journal(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["editmode_journal_update"] == manifest["editmode_journal_update"]


CVE_GOSU_GO_CHANGED_FILES = frozenset(VERSION_TOUCHPOINTS)


def _before_cve_gosu_go(manifest):
    manifest = _before_editmode_journal(manifest)
    key = "cve_gosu_go_update"
    update = manifest[key]
    assert update["base_commit"] == "bc503514431c0d61e4e19063eedf70fdbd1ae70f"
    assert update["bead"] == "enhancedchannelmanager-udo2d"
    assert update["version"] == "0.18.2-0117"
    assert update["previous_manifest_sha256"] == (
        "daa3f91580551f0f8fd63840e2264239f38d66fff672b3a5220e7734ee49e161"
    )
    assert tuple(update["added_files"]) == ()
    assert set(update["changed_files"]) == CVE_GOSU_GO_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_cve_gosu_go_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_cve_gosu_go(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["cve_gosu_go_update"] == manifest["cve_gosu_go_update"]


BACKEND_FOLLOWUPS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_number_apply.py",
        "backend/channel_pipeline_engine.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/channels.py",
    }
)


def _before_backend_followups(manifest):
    manifest = _before_cve_gosu_go(manifest)
    key = "backend_followups_update"
    update = manifest[key]
    assert update["base_commit"] == "cba011184e0983e2b32a14a2c8c9a12d124e08e6"
    assert update["bead"] == "enhancedchannelmanager-hjtln.1"
    assert update["version"] == "0.18.2-0116"
    assert update["previous_manifest_sha256"] == (
        "07ff827424aae1a18af7201c7eee1dcf14ef1af628f3c6755de90f0f0019291f"
    )
    assert tuple(update["added_files"]) == ()
    assert set(update["changed_files"]) == BACKEND_FOLLOWUPS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_backend_followups_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_backend_followups(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["backend_followups_update"] == manifest["backend_followups_update"]


def _before_undo_history(manifest):
    manifest = _before_backend_followups(manifest)
    key = "undo_history_update"
    update = manifest[key]
    assert update["base_commit"] == "18b0141b65e7df628a760d43e341ae12945103df"
    assert update["bead"] == "enhancedchannelmanager-96o1z"
    assert update["version"] == "0.18.2-0115"
    assert update["previous_manifest_sha256"] == (
        "972ccc7b9a1bc5e1665ad11e581043032e531fbbfaf2cff36eea5cda1b06b521"
    )
    assert tuple(update["added_files"]) == UNDO_HISTORY_ADDED_FILES
    assert set(update["changed_files"]) == UNDO_HISTORY_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in UNDO_HISTORY_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_undo_history_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_undo_history(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["undo_history_update"] == manifest["undo_history_update"]


def _before_container_persistence(manifest):
    manifest = _before_undo_history(manifest)
    key = "container_persistence_update"
    update = manifest[key]
    assert update["base_commit"] == "c0b655d142fc37952ee8c4a9049b52d918293552"
    assert update["bead"] == "enhancedchannelmanager-nz8q4"
    assert update["version"] == "0.18.2-0114"
    assert update["previous_manifest_sha256"] == (
        "f5cc8a4193f7df5781d21bdcf23f920e265f75dac8512442e4ed177e757781aa"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == CONTAINER_PERSISTENCE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_container_persistence_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_container_persistence(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["container_persistence_update"]
        == manifest["container_persistence_update"]
    )


def _before_numbering_baseline(manifest):
    manifest = _before_container_persistence(manifest)
    key = "numbering_baseline_update"
    update = manifest[key]
    assert update["base_commit"] == "d6542b2e8a1d5b3f632645ced36051daf6f12e0f"
    assert update["bead"] == "enhancedchannelmanager-dbfeq"
    assert update["version"] == "0.18.2-0113"
    assert update["previous_manifest_sha256"] == (
        "cf88538613664fb9ff773c04e4506f71a29a51178622080c7c9c86f9ddc1e9e3"
    )
    assert tuple(update["added_files"]) == NUMBERING_BASELINE_ADDED_FILES
    assert set(update["changed_files"]) == NUMBERING_BASELINE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in NUMBERING_BASELINE_ADDED_FILES:
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_numbering_baseline_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_numbering_baseline(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["numbering_baseline_update"]
        == manifest["numbering_baseline_update"]
    )


REDACTION_FOLLOWUPS_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_engine.py",
        "backend/channel_pipeline_executor.py",
        "backend/log_utils.py",
        "backend/models.py",
        "backend/obfuscate.py",
        "backend/routers/channels.py",
        "backend/routers/dummy_epg.py",
    }
)


def _before_redaction_followups(manifest):
    manifest = _before_numbering_baseline(manifest)
    key = "redaction_followups_update"
    update = manifest[key]
    assert update["base_commit"] == "d260f766274d9d670e0866461fcfbbc12a7d70c6"
    assert update["bead"] == "enhancedchannelmanager-xaydx"
    assert update["version"] == "0.18.2-0112"
    assert update["previous_manifest_sha256"] == (
        "280e4b2d322392c5a6292135aa6220ef6d23c022cacb3b1d2185241a62a48ca1"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == REDACTION_FOLLOWUPS_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_redaction_followups_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_redaction_followups(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["redaction_followups_update"]
        == manifest["redaction_followups_update"]
    )


DISCORD_ALERT_ESCAPE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/alert_methods_discord.py",
        "backend/discord_markdown.py",
        "backend/services/notification_service.py",
        "backend/tasks/m3u_digest.py",
    }
)


def _before_discord_alert_escape(manifest):
    manifest = _before_redaction_followups(manifest)
    key = "discord_alert_escape_update"
    update = manifest[key]
    assert update["base_commit"] == "f6cb2df0f07d9b7896d9111eb6691804a6c80d6d"
    assert update["bead"] == "enhancedchannelmanager-0ig8j"
    assert update["version"] == "0.18.2-0111"
    assert update["previous_manifest_sha256"] == (
        "139d683ee691d4e2d124488de4fab416f69e60e873f1c6adf0521b26a1373164"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == DISCORD_ALERT_ESCAPE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_discord_alert_escape_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_discord_alert_escape(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["discord_alert_escape_update"]
        == manifest["discord_alert_escape_update"]
    )


PIPELINE_ERROR_REDACTION_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/channel_pipeline_executor.py",
        "backend/dispatcharr_client.py",
        "backend/models.py",
        "backend/routers/channel_merges.py",
        "backend/routers/channel_pipeline.py",
    }
)


def _before_pipeline_error_redaction(manifest):
    manifest = _before_discord_alert_escape(manifest)
    key = "pipeline_error_redaction_update"
    update = manifest[key]
    assert update["base_commit"] == "bb168f84b95ba747bdee5d1ac1723357344a2278"
    assert update["bead"] == "enhancedchannelmanager-bvv0m"
    assert update["version"] == "0.18.2-0110"
    assert update["previous_manifest_sha256"] == (
        "4b6837ba471823267ae4b2b4a6c110745ed076ef8db003de2e68520445f51107"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == PIPELINE_ERROR_REDACTION_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_pipeline_error_redaction_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_pipeline_error_redaction(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["pipeline_error_redaction_update"]
        == manifest["pipeline_error_redaction_update"]
    )


SAFE_YAML_EXPORT_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dbas/restore_artifact.py",
        "backend/routers/channel_pipeline.py",
        "backend/routers/dummy_epg.py",
        "backend/routers/normalization.py",
        "backend/routers/tags.py",
        "backend/tasks/dbas_restore.py",
    }
)


def _before_safe_yaml_export(manifest):
    manifest = _before_pipeline_error_redaction(manifest)
    key = "safe_yaml_export_update"
    update = manifest[key]
    assert update["base_commit"] == "adc75c8e59afd631449bd26b4d02265f09cc696a"
    assert update["bead"] == "enhancedchannelmanager-zmcuc"
    assert update["version"] == "0.18.2-0109"
    assert update["previous_manifest_sha256"] == (
        "9e752003cbf0d0e21a98258625b1cc38ac5a1e41cca7fa1da2bb84bef2f85844"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == SAFE_YAML_EXPORT_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_safe_yaml_export_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_safe_yaml_export(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["safe_yaml_export_update"] == manifest["safe_yaml_export_update"]


SYNC_PREVIEW_METRIC_BUSYBOX_ROUTE_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/observability.py",
        "backend/tasks/dbas_sync.py",
    }
)


def _before_sync_preview_metric_busybox_route(manifest):
    manifest = _before_safe_yaml_export(manifest)
    key = "sync_preview_metric_busybox_route_update"
    update = manifest[key]
    assert update["base_commit"] == "b7cf2e1070816e545acf6c7590af6503d4c85c5d"
    assert update["bead"] == "enhancedchannelmanager-szwux"
    assert update["version"] == "0.18.2-0108"
    assert update["previous_manifest_sha256"] == (
        "87c30bb97477b73d5f4797c624bbdeee079fa5a2d85fd8d57451924a96ebaab8"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == SYNC_PREVIEW_METRIC_BUSYBOX_ROUTE_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_sync_preview_metric_busybox_route_update_preserves_exact_prior_manifest(
    verifier,
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_sync_preview_metric_busybox_route(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["sync_preview_metric_busybox_route_update"]
        == manifest["sync_preview_metric_busybox_route_update"]
    )


RESTORE_ARTIFACT_POOL_BINDING_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/restore_snapshot_storage.py",
        "backend/routers/tasks.py",
        "backend/task_engine.py",
        "backend/task_registry.py",
        "backend/task_scheduler.py",
        "backend/tasks/dbas_restore.py",
    }
)


def _before_restore_artifact_pool_binding(manifest):
    manifest = _before_sync_preview_metric_busybox_route(manifest)
    key = "restore_artifact_pool_binding_update"
    update = manifest[key]
    assert update["base_commit"] == "6b57874b862f0de9d2de25dcc7980d421adad968"
    assert update["bead"] == "enhancedchannelmanager-iuf0f"
    assert update["version"] == "0.18.2-0107"
    assert update["previous_manifest_sha256"] == (
        "29712430fbf0bb3e01dd7ecb26eb63016e2ee7b26acf5624de40b80a6f40be64"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == RESTORE_ARTIFACT_POOL_BINDING_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restore_artifact_pool_binding_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restore_artifact_pool_binding(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["restore_artifact_pool_binding_update"]
        == manifest["restore_artifact_pool_binding_update"]
    )


UPSTREAM_ERROR_DETAIL_CHANGED_FILES = frozenset(
    {
        *VERSION_TOUCHPOINTS,
        "backend/dispatcharr_client.py",
        "backend/routers/channel_groups.py",
        "backend/routers/channels.py",
        "backend/routers/epg.py",
        "backend/routers/profiles.py",
    }
)


def _before_upstream_error_detail(manifest):
    manifest = _before_restore_artifact_pool_binding(manifest)
    key = "upstream_error_detail_update"
    update = manifest[key]
    assert update["base_commit"] == "ccbdaed5e132e4448f3971fc4ff07a371d63d7d0"
    assert update["bead"] == "enhancedchannelmanager-0tdde"
    assert update["version"] == "0.18.2-0106"
    assert update["previous_manifest_sha256"] == (
        "afea209a78fa9a8708645a5eb36e69b6800d738a5ac11e5b747f4da98b3dba05"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == UPSTREAM_ERROR_DETAIL_CHANGED_FILES
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_upstream_error_detail_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_upstream_error_detail(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["upstream_error_detail_update"]
        == manifest["upstream_error_detail_update"]
    )


def _before_publish_authorization_wait(manifest):
    manifest = _before_upstream_error_detail(manifest)
    key = "publish_authorization_wait_update"
    update = manifest[key]
    assert update["base_commit"] == "ac4aa8a21617fe32b0d98a138a25fe942cad475e"
    assert update["bead"] == "enhancedchannelmanager-xw7xh"
    assert update["version"] == "0.18.2-0105"
    assert update["previous_manifest_sha256"] == (
        "91657ddd9ef7f074021e967d74a251782ce6fc8afcc0f51ef681a8ac69bbac61"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_publish_authorization_wait_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_publish_authorization_wait(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["publish_authorization_wait_update"]
        == manifest["publish_authorization_wait_update"]
    )


def _before_fetch_transport_retry(manifest):
    manifest = _before_publish_authorization_wait(manifest)
    key = "fetch_transport_retry_update"
    update = manifest[key]
    assert update["base_commit"] == "0e0233696277afaf83cfa283a6f2eab68d050a40"
    assert update["bead"] == "enhancedchannelmanager-3t6n3"
    assert update["version"] == "0.18.2-0104"
    assert update["previous_manifest_sha256"] == (
        "70437da568bd6e3c133cb049add3f5bf4eea5940cce2c48b247a03d1d3599e4d"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_fetch_transport_retry_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_fetch_transport_retry(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["fetch_transport_retry_update"]
        == manifest["fetch_transport_retry_update"]
    )


def _before_native_baseline_retirement(manifest):
    manifest = _before_fetch_transport_retry(manifest)
    key = "native_baseline_retirement_update"
    update = manifest[key]
    assert update["base_commit"] == "506ddc3f73d0e6efe246fa1b1777a7c48e9c3572"
    assert update["bead"] == "enhancedchannelmanager-1bg2c"
    assert update["version"] == "0.18.2-0103"
    assert update["previous_manifest_sha256"] == (
        "3377416ebf9d1d290b97dddc0c8804eb9accf08820664e46f5f2ed0a5fd575ee"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_native_baseline_retirement_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_native_baseline_retirement(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["native_baseline_retirement_update"]
        == manifest["native_baseline_retirement_update"]
    )


def _before_preview_preflight_refusal(manifest):
    manifest = _before_native_baseline_retirement(manifest)
    key = "preview_preflight_refusal_update"
    update = manifest[key]
    assert update["base_commit"] == "c337ce515b7a78ffe66153275070fa23f23e92e1"
    assert update["bead"] == "enhancedchannelmanager-lfv4g"
    assert update["version"] == "0.18.2-0102"
    assert update["previous_manifest_sha256"] == (
        "a04e3a13c5b56cce8673f283bb3626ce75de93a564be6a5ced18fc9c03c6aac7"
    )
    assert set(update["added_files"]) == set(PREVIEW_PREFLIGHT_REFUSAL_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(PREVIEW_PREFLIGHT_REFUSAL_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_preview_preflight_refusal_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_preview_preflight_refusal(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["preview_preflight_refusal_update"]
        == manifest["preview_preflight_refusal_update"]
    )


def _before_discord_digest_mentions(manifest):
    manifest = _before_preview_preflight_refusal(manifest)
    key = "discord_digest_mentions_update"
    update = manifest[key]
    assert update["base_commit"] == "e36152e2b65cd622b8a5213435f49c0e4d85ff84"
    assert update["bead"] == "enhancedchannelmanager-ga5r3"
    assert update["version"] == "0.18.2-0101"
    assert update["previous_manifest_sha256"] == (
        "6450ec40fa160ae17d0a3ce787cc8eadece6bd49fbf17dbeafcb0697f50c0786"
    )
    assert set(update["added_files"]) == set(DISCORD_DIGEST_MENTIONS_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(DISCORD_DIGEST_MENTIONS_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_discord_digest_mentions_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_discord_digest_mentions(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["discord_digest_mentions_update"]
        == manifest["discord_digest_mentions_update"]
    )


def _before_backup_notice_accuracy(manifest):
    manifest = _before_discord_digest_mentions(manifest)
    key = "backup_notice_accuracy_update"
    update = manifest[key]
    assert update["base_commit"] == "029e81d15005a3305c38500c38591c06131cc84c"
    assert update["bead"] == "enhancedchannelmanager-cvgd4"
    assert update["version"] == "0.18.2-0100"
    assert update["previous_manifest_sha256"] == (
        "03559c02a47435b53e2de092d275973866607dc98d89f733803a55084eca58fe"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(BACKUP_NOTICE_ACCURACY_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_backup_notice_accuracy_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_backup_notice_accuracy(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["backup_notice_accuracy_update"]
        == manifest["backup_notice_accuracy_update"]
    )


def _before_digest_html_escape(manifest):
    manifest = _before_backup_notice_accuracy(manifest)
    key = "digest_html_escape_update"
    update = manifest[key]
    assert update["base_commit"] == "c62c80356a93e2e3b76711446aaadd44ebf03ea8"
    assert update["bead"] == "enhancedchannelmanager-ssokw"
    assert update["version"] == "0.18.2-0099"
    assert update["previous_manifest_sha256"] == (
        "21694433896faa00369a2c51914255374293e4374c983698dc9f35bb849d3cc3"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(DIGEST_HTML_ESCAPE_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_digest_html_escape_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_digest_html_escape(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["digest_html_escape_update"] == manifest["digest_html_escape_update"]


def _before_css_token_lint(manifest):
    key = "css_token_lint_update"
    manifest = _before_digest_html_escape(manifest)
    update = manifest[key]
    assert update["base_commit"] == "91fa4d2ad5b65b2907aa72606d062852d7081702"
    assert update["bead"] == "enhancedchannelmanager-lw04j"
    assert update["version"] == "0.18.2-0098"
    assert update["previous_manifest_sha256"] == (
        "7f30fcf903b35486b933dfac0d94722b4da87e48feb487ea75d1b757ed36495c"
    )
    assert set(update["added_files"]) == set(CSS_TOKEN_LINT_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(CSS_TOKEN_LINT_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_css_token_lint_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_css_token_lint(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["css_token_lint_update"] == manifest["css_token_lint_update"]


RUFF_TRIAGE_FILES = ()


def _before_ruff_triage(manifest):
    key = "ruff_triage_update"
    manifest = _before_css_token_lint(manifest)
    update = manifest[key]
    assert update["base_commit"] == "5fc66138d8025ef4ef627b0d8d212ff3cb3c37a8"
    assert update["bead"] == "enhancedchannelmanager-2ixgf.5"
    assert update["version"] == "0.18.2-0097"
    assert update["previous_manifest_sha256"] == (
        "920ebc2abeaa651e4a12ed96d0225a30495458d9abab87c13a333719a07975f5"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_ruff_triage_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_ruff_triage(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ruff_triage_update"] == manifest["ruff_triage_update"]


MAKO_SECURITY_FILES = ("backend/requirements.txt",)


def _before_mako_security(manifest):
    key = "mako_security_update"
    manifest = _before_ruff_triage(manifest)
    update = manifest[key]
    assert update["base_commit"] == "e99b0359ec70d5f5199261c01b5a750ea32d5701"
    assert update["bead"] == "enhancedchannelmanager-h1186"
    assert update["version"] == "0.18.2-0096"
    assert update["previous_manifest_sha256"] == (
        "4c96bbaf25292eb51a2ea7fecddd9321004caa122517c8a0a1318d1ba7045deb"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(MAKO_SECURITY_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_mako_security_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_mako_security(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["mako_security_update"] == manifest["mako_security_update"]


GATE_E2E_SAFETY_FILES = ("backend/CLAUDE.md", "backend/pytest.ini")


def _before_gate_e2e_safety(manifest):
    key = "gate_e2e_safety_update"
    manifest = _before_mako_security(manifest)
    update = manifest[key]
    assert update["base_commit"] == "fb4d471d738526ed2f5e41407606aa1fa74f92dd"
    assert update["bead"] == "enhancedchannelmanager-j0j6w"
    assert update["version"] == "0.18.2-0095"
    assert update["previous_manifest_sha256"] == (
        "21e59652be931abd68c396a7d7ebfc5867d4867dfc7d48475192f2da8f11e5b9"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(GATE_E2E_SAFETY_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_gate_e2e_safety_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_gate_e2e_safety(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["gate_e2e_safety_update"] == manifest["gate_e2e_safety_update"]


SYNC_REPORTING_FILES = (
    "backend/dbas/importers/channels.py",
    "backend/dbas/restore_contracts.py",
    "backend/dbas/restore_orchestrator.py",
    "backend/tasks/dbas_restore.py",
    "backend/tasks/dbas_sync.py",
    "backend/tasks/dbas_sync_engine.py",
    "frontend/src/components/RestoreCompleteSummary.test.tsx",
    "frontend/src/components/RestoreCompleteSummary.tsx",
    "frontend/src/services/api.ts",
)


def _before_sync_reporting(manifest):
    key = "sync_reporting_update"
    manifest = _before_gate_e2e_safety(manifest)
    update = manifest[key]
    assert update["base_commit"] == "18af2df0397e71908a02a843d9131f680bdcc822"
    assert update["bead"] == "enhancedchannelmanager-c7ll3"
    assert update["version"] == "0.18.2-0094"
    assert update["previous_manifest_sha256"] == (
        "4e9b0d7e3bd02f82c9e8236f05dcbf7872fdc33a5cc9efdf755a7eb9c15f5911"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(SYNC_REPORTING_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_sync_reporting_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_sync_reporting(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["sync_reporting_update"] == manifest["sync_reporting_update"]


APPLY_ERROR_BOUNDARIES_FILES = (
    "backend/routers/channels.py",
    "backend/routers/m3u.py",
)


def _before_apply_error_boundaries(manifest):
    key = "apply_error_boundaries_update"
    manifest = _before_sync_reporting(manifest)
    update = manifest[key]
    assert update["base_commit"] == "bd63b0959113668007f4a5aaf44aab26c2afb937"
    assert update["bead"] == "enhancedchannelmanager-jnw1v"
    assert update["version"] == "0.18.2-0093"
    assert update["previous_manifest_sha256"] == (
        "66646a620c4db4567fcaf834d8f9f31abd6f0a0177c6e8b37f61c031c768bf39"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(APPLY_ERROR_BOUNDARIES_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_apply_error_boundaries_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_apply_error_boundaries(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["apply_error_boundaries_update"]
        == manifest["apply_error_boundaries_update"]
    )


CREDENTIAL_ERROR_BOUNDARIES_FILES = (
    "backend/cloud_storage/upload_security.py",
    "backend/credential_sentinel.py",
    "backend/dispatcharr_client.py",
    "backend/journal.py",
    "backend/log_utils.py",
    "backend/obfuscate.py",
    "backend/routers/channels.py",
    "backend/routers/m3u.py",
    "backend/services/profile_reconcile.py",
)


def _before_credential_error_boundaries(manifest):
    key = "credential_error_boundaries_update"
    manifest = _before_apply_error_boundaries(manifest)
    update = manifest[key]
    assert update["base_commit"] == "deb079b868ff71d6aa97556e84bdeddabd63a459"
    assert update["bead"] == "enhancedchannelmanager-ej4um"
    assert update["version"] == "0.18.2-0092"
    assert update["previous_manifest_sha256"] == (
        "906bbeae86a0fc5c6d88ccfa47e9a2234cc70cbaf505a82fede8c694200dcfcf"
    )
    assert update["added_files"] == []
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(CREDENTIAL_ERROR_BOUNDARIES_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_credential_error_boundaries_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_credential_error_boundaries(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["credential_error_boundaries_update"]
        == manifest["credential_error_boundaries_update"]
    )


YAML_BUDGETS_FILES = (
    "backend/dbas/restore_artifact.py",
    "backend/pipeline_yaml_editor.py",
    "backend/routers/backup.py",
    "backend/routers/channel_pipeline.py",
    "backend/routers/dummy_epg.py",
    "backend/routers/normalization.py",
    "backend/routers/tags.py",
    "backend/tasks/dbas_restore.py",
)
YAML_BUDGETS_ADDED_FILES = ("backend/yaml_safety.py",)


def _before_yaml_budgets(manifest):
    key = "yaml_budgets_update"
    manifest = _before_credential_error_boundaries(manifest)
    update = manifest[key]
    assert update["base_commit"] == "3f701e314cea41b8e35057540220c8e51a894023"
    assert update["bead"] == "enhancedchannelmanager-10tln"
    assert update["version"] == "0.18.2-0091"
    assert update["previous_manifest_sha256"] == (
        "e553c70116f59779c3276cc1cfe49dbee9e590f2743618c4f29fab9d0105ea16"
    )
    assert set(update["added_files"]) == set(YAML_BUDGETS_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(YAML_BUDGETS_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_yaml_budgets_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_yaml_budgets(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["yaml_budgets_update"] == manifest["yaml_budgets_update"]


PATCH_NUMBER_BASELINES_FILES = (
    "backend/routers/channels.py",
    "frontend/src/App.bulkCreateStaging.test.tsx",
    "frontend/src/App.tsx",
    "frontend/src/components/ChannelsPane.tsx",
    "frontend/src/hooks/useChangeHistory.test.ts",
    "frontend/src/hooks/useChangeHistory.ts",
    "frontend/src/services/api.test.ts",
    "frontend/src/services/api.ts",
    "frontend/src/utils/channelNumberConcurrency.ts",
    "mcp-server/_endpoint_contracts.py",
    "mcp-server/tests/test_onazy_destructive_guardrails.py",
    "mcp-server/tools/_safety_policy.py",
    "mcp-server/tools/channels.py",
)
PATCH_NUMBER_BASELINES_ADDED_FILES = (
    "frontend/src/components/ChannelsPane.directNumberWrite.test.tsx",
    "mcp-server/tests/test_update_channel_number_baseline.py",
)


def _before_patch_number_baselines(manifest):
    key = "patch_number_baselines_update"
    manifest = _before_yaml_budgets(manifest)
    update = manifest[key]
    assert update["base_commit"] == "af5a40011bfc73f2cfc29bbfb23ed13bda191269"
    assert update["bead"] == "enhancedchannelmanager-dtv8p"
    assert update["version"] == "0.18.2-0090"
    assert update["previous_manifest_sha256"] == (
        "1eeda3cad795dc28b73450c77489b8d979ac417203256b95a429d7225cdc3e8d"
    )
    assert set(update["added_files"]) == set(PATCH_NUMBER_BASELINES_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(PATCH_NUMBER_BASELINES_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_patch_number_baselines_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_patch_number_baselines(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["patch_number_baselines_update"] == manifest["patch_number_baselines_update"]


SAVED_RESTORE_SNAPSHOT_FILES = (
    "backend/routers/backup.py",
    "backend/tasks/dbas_restore.py",
)
SAVED_RESTORE_SNAPSHOT_ADDED_FILES = ("backend/restore_snapshot_storage.py",)


def _before_saved_restore_snapshot(manifest):
    key = "saved_restore_snapshot_update"
    manifest = _before_patch_number_baselines(manifest)
    update = manifest[key]
    assert update["base_commit"] == "deda80c438b3cade69c4a03f20810c9a7f17a3a9"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.3"
    assert update["version"] == "0.18.2-0089"
    assert update["previous_manifest_sha256"] == (
        "6fe42a80de57ec12e50da581ff98a840c8826e3ed784b525c36dbb8d0ffa457c"
    )
    assert set(update["added_files"]) == set(SAVED_RESTORE_SNAPSHOT_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(SAVED_RESTORE_SNAPSHOT_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_saved_restore_snapshot_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_saved_restore_snapshot(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["saved_restore_snapshot_update"] == manifest["saved_restore_snapshot_update"]


RENUMBER_BASELINES_FILES = (
    "backend/channel_number.py",
    "backend/routers/channels.py",
    "frontend/src/App.bulkCreateStaging.test.tsx",
    "frontend/src/App.tsx",
    "frontend/src/hooks/useEditMode.concurrentNumbering.test.ts",
    "frontend/src/hooks/useEditMode.ts",
    "frontend/src/services/api.test.ts",
    "frontend/src/services/api.ts",
    "mcp-server/_endpoint_contracts.py",
    "mcp-server/tools/channels.py",
)
RENUMBER_BASELINES_ADDED_FILES = ("mcp-server/tests/test_assign_numbers_baselines.py",)


def _before_renumber_baselines(manifest):
    key = "renumber_baselines_update"
    manifest = _before_saved_restore_snapshot(manifest)
    update = manifest[key]
    assert update["base_commit"] == "73d7e03c0b3e5d8de3d1c83ad314bbf7eb0d4725"
    assert update["bead"] == "enhancedchannelmanager-jjjnh"
    assert update["version"] == "0.18.2-0088"
    assert update["previous_manifest_sha256"] == (
        "67277c0b816e9227628c25d13c87aaf0e54d22321a5833c24c374393be386ed4"
    )
    assert set(update["added_files"]) == set(RENUMBER_BASELINES_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(RENUMBER_BASELINES_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_renumber_baselines_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_renumber_baselines(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["renumber_baselines_update"] == manifest["renumber_baselines_update"]


RENUMBER_JOURNAL_START_FILES = (
    "backend/channel_number_apply.py",
    "backend/routers/channels.py",
    "frontend/src/services/api.ts",
    "frontend/src/types/editMode.ts",
)
RENUMBER_JOURNAL_START_ADDED_FILES = ()


def _before_renumber_journal_start(manifest):
    key = "renumber_journal_start_update"
    manifest = _before_renumber_baselines(manifest)
    update = manifest[key]
    assert update["base_commit"] == "1f9bab15914d0233db3f25f83754163357f31109"
    assert update["bead"] == "enhancedchannelmanager-0by9g"
    assert update["version"] == "0.18.2-0087"
    assert update["previous_manifest_sha256"] == (
        "fefb1086c0d41cccc42fd35f68b64317ecc319ea35b6d7cbc3db1fa642a19a37"
    )
    assert set(update["added_files"]) == set(RENUMBER_JOURNAL_START_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(RENUMBER_JOURNAL_START_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_renumber_journal_start_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_renumber_journal_start(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["renumber_journal_start_update"]
        == manifest["renumber_journal_start_update"]
    )


STARTUP_ENV_CONTRACT_DOCS_FILES = ()
STARTUP_ENV_CONTRACT_DOCS_ADDED_FILES = ()


def _before_startup_env_contract_docs(manifest):
    key = "startup_env_contract_docs_update"
    manifest = _before_renumber_journal_start(manifest)
    update = manifest[key]
    assert update["base_commit"] == "eef60af0965748af7bc3fb983589190e26ad07f4"
    assert update["bead"] == "enhancedchannelmanager-mevqr"
    assert update["version"] == "0.18.2-0086"
    assert update["previous_manifest_sha256"] == (
        "0e8a11085dfe55b602a3bed8b64912818ec9c3703b7ce4735d56a5e520bb064b"
    )
    assert set(update["added_files"]) == set(STARTUP_ENV_CONTRACT_DOCS_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(STARTUP_ENV_CONTRACT_DOCS_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_startup_env_contract_docs_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_startup_env_contract_docs(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["startup_env_contract_docs_update"]
        == manifest["startup_env_contract_docs_update"]
    )


RESTORE_DRILL_LINK_FILES = ()
RESTORE_DRILL_LINK_ADDED_FILES = ()


def _before_restore_drill_link(manifest):
    key = "restore_drill_link_update"
    manifest = _before_startup_env_contract_docs(manifest)
    update = manifest[key]
    assert update["base_commit"] == "a950c3ef70b1f975544940fa9a976bfe2a2d6c2b"
    assert update["bead"] == "enhancedchannelmanager-nupa7"
    assert update["version"] == "0.18.2-0085"
    assert update["previous_manifest_sha256"] == (
        "afe7345d4e06cb57642ae5e7fd1bfcebb60696c9200e2348f74908420cbb7001"
    )
    assert set(update["added_files"]) == set(RESTORE_DRILL_LINK_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(RESTORE_DRILL_LINK_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restore_drill_link_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restore_drill_link(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["restore_drill_link_update"] == manifest["restore_drill_link_update"]
    )


RESTORED_PROFILE_INTENT_FILES = (
    "frontend/src/App.tsx",
    "frontend/src/components/EditModeRestoreDialog.tsx",
    "frontend/src/hooks/useEditMode.ts",
    "frontend/src/types/editMode.ts",
    "frontend/src/utils/stagedLedgerStorage.ts",
    "frontend/src/utils/stagedLedgerStorage.test.ts",
)
RESTORED_PROFILE_INTENT_ADDED_FILES = (
    "frontend/src/App.restoreProfileIntent.test.tsx",
)


def _before_restored_profile_intent(manifest):
    key = "restored_profile_intent_update"
    manifest = _before_restore_drill_link(manifest)
    update = manifest[key]
    assert update["base_commit"] == "e17442485237c17509d24fa2037dd3eb9c7e81d4"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.4.3"
    assert update["version"] == "0.18.2-0084"
    assert update["previous_manifest_sha256"] == (
        "1516a70b57babe921c3256c8a953a7da1646d13d550561286694e077107c4c00"
    )
    assert set(update["added_files"]) == set(RESTORED_PROFILE_INTENT_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(RESTORED_PROFILE_INTENT_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_restored_profile_intent_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_restored_profile_intent(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["restored_profile_intent_update"]
        == manifest["restored_profile_intent_update"]
    )


EXPLICIT_PROFILE_SELECTION_FILES = (
    "frontend/src/App.tsx",
    "frontend/src/components/StreamsPane.tsx",
    "frontend/src/components/tabs/ChannelManagerTab.tsx",
)
EXPLICIT_PROFILE_SELECTION_ADDED_FILES = (
    "frontend/src/App.createProfileSelection.test.tsx",
)


def _before_explicit_profile_selection(manifest):
    key = "explicit_profile_selection_update"
    manifest = _before_restored_profile_intent(manifest)
    update = manifest[key]
    assert update["base_commit"] == "2d33a086d5b86dcbf6a1b7ba192184b59d1ef20b"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.4.2"
    assert update["version"] == "0.18.2-0083"
    assert update["previous_manifest_sha256"] == (
        "a3fa9c5672c7fca1ca83e3df0a668092a18e70d38b4f9b85f1af51b2a14c842a"
    )
    assert set(update["added_files"]) == set(EXPLICIT_PROFILE_SELECTION_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(EXPLICIT_PROFILE_SELECTION_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_explicit_profile_selection_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_explicit_profile_selection(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["explicit_profile_selection_update"]
        == manifest["explicit_profile_selection_update"]
    )


DUAL_FAILURE_ALERT_FILES = ("backend/task_engine.py",)


def _before_dual_failure_alert(manifest):
    key = "dual_failure_alert_update"
    manifest = _before_explicit_profile_selection(manifest)
    update = manifest[key]
    assert update["base_commit"] == "56ee16259892e9e0a8cd988c4ec9e77c903735b9"
    assert update["bead"] == "enhancedchannelmanager-75j5q"
    assert update["version"] == "0.18.2-0082"
    assert update["previous_manifest_sha256"] == (
        "e030c75249276dbcf499991c338a3e34ad88e252108a823bdf7b0573fcb7fd0f"
    )
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(DUAL_FAILURE_ALERT_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_dual_failure_alert_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_dual_failure_alert(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["dual_failure_alert_update"] == manifest["dual_failure_alert_update"]


def _before_search_reload_mount(manifest):
    key = "search_reload_mount_update"
    manifest = _before_dual_failure_alert(manifest)
    update = manifest[key]
    assert update["base_commit"] == "e0f7781da6e9b870f8317d9c544a3532600ce0c2"
    assert update["bead"] == "enhancedchannelmanager-bv8n7"
    assert update["version"] == "0.18.2-0081"
    assert update["previous_manifest_sha256"] == (
        "7bb86c07f81f057e0a55b9d8de2da275cc75bd5caecddfb33ad26deedd32493c"
    )
    assert set(update["added_files"]) == set(SEARCH_RELOAD_MOUNT_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(SEARCH_RELOAD_MOUNT_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_search_reload_mount_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_search_reload_mount(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["search_reload_mount_update"] == manifest["search_reload_mount_update"]


def _before_publish_concurrency(manifest):
    key = "publish_concurrency_update"
    manifest = _before_search_reload_mount(manifest)
    update = manifest[key]
    assert update["base_commit"] == "2b63af8eed785b231c93ad6d6aedd3eb38991779"
    assert update["bead"] == "enhancedchannelmanager-9iagf"
    assert update["version"] == "0.18.2-0080"
    assert update["previous_manifest_sha256"] == (
        "f23c27043d94de56587deeebcfdbe5bf7c1265bc2cc34513825f96f60f84c513"
    )
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_publish_concurrency_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_publish_concurrency(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["publish_concurrency_update"] == manifest["publish_concurrency_update"]


def _before_m3u_empty_state(manifest):
    key = "m3u_empty_state_update"
    manifest = _before_publish_concurrency(manifest)
    update = manifest[key]
    assert update["base_commit"] == "04587fc8033e2a7334529796819cdc282afde347"
    assert update["bead"] == "enhancedchannelmanager-381gu"
    assert update["version"] == "0.18.2-0079"
    assert update["previous_manifest_sha256"] == (
        "72d41b6fc5c9509f276a5204761df454a1a4eecfff97d99dfc275d8c1b4ec453"
    )
    assert set(update["added_files"]) == set(M3U_EMPTY_STATE_ADDED_FILES)
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(M3U_EMPTY_STATE_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_m3u_empty_state_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_m3u_empty_state(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["m3u_empty_state_update"] == manifest["m3u_empty_state_update"]


def _before_mcp_tools_heading(manifest):
    key = "mcp_tools_heading_update"
    manifest = _before_m3u_empty_state(manifest)
    update = manifest[key]
    assert update["base_commit"] == "9744f7637945d11dbf7412db3e80f8e4f5292368"
    assert update["bead"] == "enhancedchannelmanager-xkk54"
    assert update["version"] == "0.18.2-0078"
    assert update["previous_manifest_sha256"] == (
        "ffdc3ae7983cd30e7ab326dd4448d9ba51269934753e415298dc86406316a2dc"
    )
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(MCP_TOOLS_HEADING_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_mcp_tools_heading_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_mcp_tools_heading(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["mcp_tools_heading_update"] == manifest["mcp_tools_heading_update"]


def _before_smtp_html_escape(manifest):
    key = "smtp_html_escape_update"
    manifest = _before_mcp_tools_heading(manifest)
    update = manifest[key]
    assert update["base_commit"] == "69c31168b4d77d92f9d526e65fbf8913b1314ade"
    assert update["bead"] == "enhancedchannelmanager-98k3b"
    assert update["version"] == "0.18.2-0077"
    assert update["previous_manifest_sha256"] == (
        "8792a518b7f7cb097befa0ff3dd263e055c731893ba9362caa5bc89164455fa3"
    )
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | {"backend/alert_methods_smtp.py"}
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_smtp_html_escape_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_smtp_html_escape(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["smtp_html_escape_update"] == manifest["smtp_html_escape_update"]


def _before_telegram_html_escape(manifest):
    key = "telegram_html_escape_update"
    manifest = _before_smtp_html_escape(manifest)
    update = manifest[key]
    assert update["base_commit"] == "494697b69b4f5b862e874029dbfbc040bb0214be"
    assert update["bead"] == "enhancedchannelmanager-j28qs"
    assert update["version"] == "0.18.2-0076"
    assert update["previous_manifest_sha256"] == (
        "d2f75cc8ef5015eaaf60070469bfc1ffc172452763db7a7bda3b816b720fe7dc"
    )
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | {"backend/services/notification_service.py"}
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_telegram_html_escape_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_telegram_html_escape(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["telegram_html_escape_update"] == manifest["telegram_html_escape_update"]


def _before_pending_merge_preview(manifest):
    key = "pending_merge_preview_update"
    manifest = _before_telegram_html_escape(manifest)
    update = manifest[key]
    assert update["base_commit"] == "ed610cced3c0a8e0b36b80adc88b91a57c534bc2"
    assert update["bead"] == "enhancedchannelmanager-rtst2.13"
    assert update["version"] == "0.18.2-0075"
    assert update["previous_manifest_sha256"] == (
        "e37d92a70050109cde870320c2e389ad2a70d951b00b1833893c8969edfd9070"
    )
    assert set(update["changed_files"]) == (
        set(VERSION_TOUCHPOINTS) | set(PENDING_MERGE_PREVIEW_FILES)
    )
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_pending_merge_preview_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_pending_merge_preview(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["pending_merge_preview_update"] == manifest["pending_merge_preview_update"]


def _before_owned_evidence_mode(manifest):
    key = "owned_evidence_mode_update"
    manifest = _before_pending_merge_preview(manifest)
    update = manifest[key]
    assert update["base_commit"] == "43a821c107a556aad117e2ff6af7d87646cf2e07"
    assert update["bead"] == "enhancedchannelmanager-7fzq0"
    assert update["version"] == "0.18.2-0074"
    assert update["previous_manifest_sha256"] == (
        "cd0ca696817566b4281c9c41e6016d43c64db4c9a1f5fd45173596a6de5757b1"
    )
    assert set(update["changed_files"]) == set(VERSION_TOUCHPOINTS)
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_owned_evidence_mode_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_owned_evidence_mode(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["owned_evidence_mode_update"] == manifest["owned_evidence_mode_update"]


def _before_vitest_mocker_security(manifest):
    key = "vitest_mocker_security_update"
    manifest = _before_owned_evidence_mode(manifest)
    update = manifest[key]
    assert update["base_commit"] == "5694644dba3f05715ed554dbe42a4b00a22af3d0"
    assert update["bead"] == "enhancedchannelmanager-wgf0b"
    assert update["version"] == "0.18.2-0073"
    assert update["previous_manifest_sha256"] == (
        "000b5340fd654920bf9a92876818edf6907829b3fc5edd890e7c3f9561614301"
    )
    assert set(update["changed_files"]) == {
        *VERSION_TOUCHPOINTS,
        "frontend/package-lock.json",
    }
    previous = {name: value for name, value in manifest.items() if name != key}
    previous["files"] = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous["files"].append(row)
    assert (
        hashlib.sha256((json.dumps(previous, indent=2) + "\n").encode()).hexdigest()
        == update["previous_manifest_sha256"]
    )
    return previous


def test_vitest_mocker_update_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    _before_vitest_mocker_security(manifest)
    result = verifier.verify(ROOT, manifest)
    assert (
        result["vitest_mocker_security_update"] == manifest["vitest_mocker_security_update"]
    )


def _before_postcreate_profile_number_retry(manifest):
    manifest = _before_vitest_mocker_security(manifest)
    key = "postcreate_profile_number_retry_update"
    update = manifest[key]
    assert update["base_commit"] == "d09d386a749e21163639eb53ccff56564312f002"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.4.1"
    assert update["version"] == "0.18.2-0072"
    assert update["previous_manifest_sha256"] == "21d359fae93655f3c97a9ba59e5ee0e064110179c191ef26c0ad3355381ce065"
    assert set(update["changed_files"]) == {
        "backend/routers/channels.py", "frontend/src/App.bulkCreateStaging.test.tsx",
        "frontend/src/hooks/useEditMode.ts", "frontend/src/services/api.ts",
        "frontend/src/utils/stagedLedgerStorage.ts",
    }
    original = {k: v for k, v in manifest.items() if k != key}
    previous = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous.append(row)
    original["files"] = previous
    assert hashlib.sha256((json.dumps(original, indent=2) + "\n").encode()).hexdigest() == update["previous_manifest_sha256"]
    return original


def test_postcreate_profile_number_retry_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_postcreate_profile_number_retry(manifest)
    assert verifier.verify(ROOT, manifest)["postcreate_profile_number_retry_update"] == manifest["postcreate_profile_number_retry_update"]


def _before_postcreate_profile_review_delta(manifest):
    manifest = _before_postcreate_profile_number_retry(manifest)
    key = "postcreate_profile_review_delta_update"
    update = manifest[key]
    assert update["base_commit"] == "dbffd1e14ec6e89754c4586c4d285d4011baaff3"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.4.1"
    assert update["version"] == "0.18.2-0072"
    assert update["previous_manifest_sha256"] == "fd4c2f7120e98da0d00ec531ed9cd0615092b5886f37f2ecb9daa512839bd1fc"
    assert set(update["changed_files"]) == {
        "backend/profile_recovery.py", "backend/routers/channels.py", "backend/routers/profiles.py",
        "backend/routers/settings.py", "frontend/src/App.bulkCreateStaging.test.tsx", "frontend/src/App.tsx",
        "frontend/src/components/EditModeExitDialog.tsx", "frontend/src/hooks/useCreatedChannelProfiles.ts",
        "frontend/src/hooks/useEditMode.ts", "frontend/src/services/api.ts", "frontend/src/types/editMode.ts",
        "frontend/src/utils/stagedLedgerStorage.ts",
    }
    original = {k: v for k, v in manifest.items() if k != key}
    previous = []
    for row in manifest["files"]:
        prior_sha256 = update["changed_files"].get(row["path"])
        if prior_sha256 is not None:
            assert prior_sha256 != row["sha256"]
            row = {**row, "sha256": prior_sha256}
        previous.append(row)
    original["files"] = previous
    assert hashlib.sha256((json.dumps(original, indent=2) + "\n").encode()).hexdigest() == update["previous_manifest_sha256"]
    return original


def test_postcreate_profile_review_delta_preserves_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_postcreate_profile_review_delta(manifest)
    assert verifier.verify(ROOT, manifest)["postcreate_profile_review_delta_update"] == manifest["postcreate_profile_review_delta_update"]


def _before_postcreate_profile_review_rows(manifest):
    manifest = _before_postcreate_profile_review_delta(manifest)
    update = manifest["postcreate_profile_review_update"]
    assert update["base_commit"] == "e933013f78edf7f6b730813534506ddd079f93e0"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.4.1"
    assert update["version"] == "0.18.2-0072"
    assert update["previous_manifest_sha256"] == "d8ca0a64beca3103322608d4af521cd74dd37bfa0b5f9f1db90a5fca818baf12"
    assert update["added_files"] == ["backend/profile_recovery.py"]
    assert set(update["changed_files"]) == {
        "backend/routers/channels.py",
        "backend/routers/profiles.py",
        "frontend/src/App.bulkCreateStaging.test.tsx",
        "frontend/src/App.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.tsx",
        "frontend/src/hooks/useCreatedChannelProfiles.test.ts",
        "frontend/src/hooks/useCreatedChannelProfiles.ts",
        "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/api.ts",
        "frontend/src/services/createdChannelProfiles.http.test.ts",
        "frontend/src/services/createdChannelProfiles.test.ts",
        "frontend/src/services/createdChannelProfiles.ts",
        "frontend/src/services/profileMembership.ts",
        "frontend/src/types/editMode.ts",
        "frontend/src/utils/stagedLedgerStorage.ts",
    }
    previous = []
    for row in manifest["files"]:
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    original = {k: v for k, v in manifest.items() if k != "postcreate_profile_review_update"}
    original["files"] = previous
    assert hashlib.sha256((json.dumps(original, indent=2) + "\n").encode()).hexdigest() == update["previous_manifest_sha256"]
    return previous


def test_postcreate_profile_review_snapshot_recovers_exact_prior_manifest(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_postcreate_profile_review_rows(manifest)
    assert verifier.verify(ROOT, manifest)["postcreate_profile_review_update"] == manifest["postcreate_profile_review_update"]


def _before_postcreate_profile_rows(manifest):
    update = manifest["postcreate_profile_intent_update"]
    assert update["base_commit"] == "bc4215697181cc4e8e3cc62d5c6e4b2c37b3345b"
    assert update["bead"] == "enhancedchannelmanager-0m06f.3.4.1"
    assert update["version"] == "0.18.2-0072"
    assert update["previous_manifest_sha256"] == "3b5ef4030751a0c1d95aa1b2b325ffd2d222fdf0d25d8e0bac56440b966f70af"
    assert set(update["changed_files"]) == {
        "backend/main.py", "backend/routers/backup.py", "frontend/package.json",
        "frontend/src/App.bulkCreateStaging.test.tsx", "frontend/src/App.css",
        "frontend/src/App.tsx", "frontend/src/hooks/useEditMode.ts",
        "frontend/src/services/profileMembership.ts",
    }
    assert set(update["added_files"]) == {
        "frontend/src/components/CreatedChannelProfilesNotice.css",
        "frontend/src/components/CreatedChannelProfilesNotice.test.tsx",
        "frontend/src/components/CreatedChannelProfilesNotice.tsx",
        "frontend/src/hooks/useCreatedChannelProfiles.test.ts",
        "frontend/src/hooks/useCreatedChannelProfiles.ts",
        "frontend/src/services/createdChannelProfiles.http.test.ts",
        "frontend/src/services/createdChannelProfiles.test.ts",
        "frontend/src/services/createdChannelProfiles.ts",
    }
    previous = []
    for row in _before_postcreate_profile_review_rows(manifest):
        if row["path"] in update["added_files"]:
            assert row["type"] == "file" and row["executable"] is False
            continue
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    assert len(previous) == 1084
    assert hashlib.sha256(json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == "6d18db7c1758b0effb4e27c27cb451730a65a5cb0e5b3f30d6f6488b325d2f41"
    return previous


def test_postcreate_profile_snapshot_preserves_complete_previous_inventory(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_postcreate_profile_rows(manifest)
    assert verifier.verify(ROOT, manifest)["postcreate_profile_intent_update"] == manifest["postcreate_profile_intent_update"]


def _before_m3u_exclusion_rows(manifest):
    update = manifest["m3u_change_exclusions_update"]
    assert update["base_commit"] == "e8f2d1e984667d3136235a959759205bda3c5fd3"
    assert update["bead"] == "enhancedchannelmanager-z6jtf"
    assert update["version"] == "0.18.2-0071"
    assert update["previous_manifest_sha256"] == "8b310e3a57d8bc1981bab3abc7e1ffe6a50311d745b4c4bbf0e65e838e6f3454"
    assert set(update["added_files"]) == {
        "backend/alembic/versions/20261116_1200_0057_m3u_change_exclusions.py",
        "backend/m3u_change_exclusions.py", "mcp-server/tests/test_m3u_change_exclusions.py",
    }
    previous = []
    for row in _before_postcreate_profile_rows(manifest):
        if row["path"] in update["added_files"]:
            continue
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    assert len(previous) == 1081
    assert hashlib.sha256(json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == "461b983dc18333fbbc9862689e9f15e2a457d84490423ac7340e792e77b644c3"
    return previous


def test_m3u_exclusions_snapshot_preserves_complete_previous_inventory(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_m3u_exclusion_rows(manifest)
    assert verifier.verify(ROOT, manifest)["m3u_change_exclusions_update"] == manifest["m3u_change_exclusions_update"]


def _before_ci_runner_repair_rows(manifest):
    update = manifest["ci_runner_repair_update"]
    assert update["base_commit"] == "bffdde2e4f2e660b3cadfd945afb9932711a6b52"
    assert update["bead"] == "enhancedchannelmanager-vn6jt"
    assert update["version"] == "0.18.2-0070"
    assert update["previous_manifest_sha256"] == "29a1e09f0850d98c31ae8bad4b8a0895a912895949821a1808fabf2ffd3dfa10"
    assert set(update["changed_files"]) == {"backend/main.py", "backend/routers/backup.py", "frontend/package.json"}
    previous = []
    for row in _before_m3u_exclusion_rows(manifest):
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    assert len(previous) == 1081
    assert hashlib.sha256(json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == "b52c7200a76c11b5b5543a3afc80a26c02518a0cc74814218cfb03fd2d7755f4"
    return previous


def test_ci_runner_version_snapshot_preserves_complete_application_inventory(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_ci_runner_repair_rows(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["ci_runner_repair_update"] == manifest["ci_runner_repair_update"]


def _before_dependency_security_rows(manifest):
    update = manifest["dependency_security_update"]
    assert update["base_commit"] == "a6fcdce407f5be9ed97b82eb6b5f9f9d01c8144f"
    assert update["bead"] == "enhancedchannelmanager-w8h34"
    assert update["version"] == "0.18.2-0069"
    assert update["previous_manifest_sha256"] == "7b29e924266874eb6bd2a456f5e7861ef0f602b5172e482e4a53400a7b2260e8"
    assert set(update["changed_files"]) == {
        "backend/main.py", "backend/routers/backup.py", "frontend/package.json",
        "backend/requirements.in", "backend/requirements.txt",
    }
    previous = []
    for row in _before_ci_runner_repair_rows(manifest):
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    assert len(previous) == 1081
    assert hashlib.sha256(json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == "8f36b586e209f2ada7c273a4014223c12ebfd888325dc22bcb102f95ddfc1912"
    return previous


def test_dependency_security_snapshot_preserves_previous_complete_inventory(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_dependency_security_rows(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["dependency_security_update"] == manifest["dependency_security_update"]


def _before_best_effort_probe_rows(manifest):
    update = manifest["best_effort_probe_update"]
    assert update["base_commit"] == "349122b7a03de400a28c3354bdfd9b3e0383ce77"
    assert update["bead"] == "enhancedchannelmanager-88yso"
    assert update["version"] == "0.18.2-0068"
    assert update["previous_manifest_sha256"] == "9f0d5feb0b17137b168ef3c4d67b773f5084726ad67df4a7acc43311ae90c57a"
    assert set(update["changed_files"]) == {
        "backend/channel_pipeline_engine.py", "backend/config.py", "backend/main.py",
        "backend/routers/backup.py", "backend/routers/settings.py", "backend/stream_prober.py",
        "backend/tasks/black_screen_scan.py", "frontend/package.json",
        "frontend/src/components/ChannelsPane.tsx", "frontend/src/components/tabs/SettingsTab.tsx",
        "frontend/src/components/tabs/SettingsTab.probeDeferred.test.tsx", "frontend/src/services/api.ts",
    }
    previous = []
    for row in _before_dependency_security_rows(manifest):
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    assert len(previous) == 1081
    # Pin the COMPLETE old map independently, retaining modes, types, unrelated
    # source and earlier native adaptation records rather than blessing changes.
    assert hashlib.sha256(json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == "5b232a3732c3397cbe22915000670884195e5f91d96110f1be8ea5da29653be0"
    return previous


def test_best_effort_probe_snapshot_preserves_the_complete_previous_inventory(verifier):
    manifest = verifier.load_manifest(ROOT / "docker/alpine-native/application-source.json")
    _before_best_effort_probe_rows(manifest)
    result = verifier.verify(ROOT, manifest)
    assert result["best_effort_probe_update"] == manifest["best_effort_probe_update"]


def test_reviewed_group_delete_snapshot_extends_the_complete_previous_inventory(
    verifier,
):
    """Reconstruct the preceding inventory, including path/type/mode/hash data."""
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    update = manifest["approved_application_update"]
    assert update["application_commit"] == "4dc2601d578235c3111c81447ce2c00b05c2ebcb"
    assert update["base_commit"] == "95fc8e4e88c22744327de0ed75767ce5e8b28af9"
    assert update["bead"] == "enhancedchannelmanager-jtrlf"
    assert update["version"] == "0.18.2-0067"
    assert (
        update["previous_manifest_sha256"]
        == "a3520f9549250c896d90c5d8477fb5cdf24bc56f9829e83ce9eff4ba2c9e2156"
    )
    assert set(update["changed_files"]) == {
        "backend/main.py",
        "backend/routers/backup.py",
        "frontend/package.json",
        "backend/routers/channel_groups.py",
        "backend/routers/channels.py",
    }
    assert update["added_files"] == ["backend/channel_group_delete.py"]
    rows = {row["path"]: row for row in manifest["files"]}
    assert rows["backend/channel_group_delete.py"]["type"] == "file"
    assert rows["backend/channel_group_delete.py"]["executable"] is False
    previous = []
    for row in _before_best_effort_probe_rows(manifest):
        if row["path"] in update["added_files"]:
            continue
        restored = dict(row)
        if row["path"] in update["changed_files"]:
            assert row["sha256"] != update["changed_files"][row["path"]]
            restored["sha256"] = update["changed_files"][row["path"]]
        previous.append(restored)
    assert len(previous) == 1080
    # Pin independently of the update metadata: resealing a dropped path,
    # changed executable/type or unrelated hash cannot bless a smaller snapshot.
    assert (
        hashlib.sha256(
            json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        == "09bd8191d77d71612c0fa3ab9ac3be727da3ca43164934116c3a384ba1f568fd"
    )
    result = verifier.verify(ROOT, manifest)
    assert result["approved_application_update"] == update


@pytest.mark.parametrize("mutation", ["missing", "unlisted", "executable"])
def test_application_source_cli_rejects_incomplete_or_mode_changed_snapshot(
    verifier, tmp_path, mutation
):
    manifest = verifier.load_manifest(
        ROOT / "docker/alpine-native/application-source.json"
    )
    source_root = tmp_path / "source"
    for row in manifest["files"]:
        source = ROOT / row["path"]
        target = source_root / row["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(source.stat().st_mode & 0o777)
    helper = source_root / "backend/channel_group_delete.py"
    if mutation == "missing":
        helper.unlink()
        expected = "regular application source file required"
    elif mutation == "unlisted":
        (source_root / "backend/unlisted.py").write_text("unreviewed source")
        expected = "application source coverage mismatch"
    else:
        helper.chmod(0o755)
        expected = "application source bytes or executable bit differ"
    output = tmp_path / "application-source.json"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(source_root),
            "--output-file",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert expected in result.stderr
    assert not output.exists()


def test_changed_missing_or_extra_application_source_fails(verifier, tmp_path):
    source = tmp_path / "backend/service.py"
    source.parent.mkdir()
    source.write_bytes(b"original application bytes")
    manifest = {
        "files": [
            {
                "path": "backend/service.py",
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "type": "file",
                "executable": False,
            }
        ]
    }
    verifier.verify(tmp_path, manifest)
    source.write_bytes(b"different application")
    with pytest.raises(verifier.SourceError, match="source bytes"):
        verifier.verify(tmp_path, manifest)
    source.write_bytes(b"original application bytes")
    (source.parent / "new_service.py").write_bytes(b"unreviewed service")
    with pytest.raises(verifier.SourceError, match="source coverage"):
        verifier.verify(tmp_path, manifest)


def test_source_symlinks_cannot_redirect_to_operator_files(verifier, tmp_path):
    directory = tmp_path / "backend"
    directory.mkdir()
    (directory / "service.py").symlink_to(tmp_path / "operator-file")
    with pytest.raises(verifier.SourceError, match="source file"):
        verifier.verify(
            tmp_path,
            {
                "files": [
                    {
                        "path": "backend/service.py",
                        "type": "file",
                        "sha256": "0" * 64,
                        "executable": False,
                    }
                ]
            },
        )


@pytest.mark.parametrize(
    "cache_file",
    [".gitignore", "constants/01e8b1e3e53c700f", "examples/a-recorded-example"],
)
def test_generated_hypothesis_cache_is_not_shipped_application_source(
    verifier, tmp_path, cache_file
):
    source = tmp_path / "backend/service.py"
    source.parent.mkdir()
    source.write_bytes(b"original application bytes")
    manifest = {
        "files": [
            {
                "path": "backend/service.py",
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "type": "file",
                "executable": False,
            }
        ]
    }
    cache = source.parent / ".hypothesis" / cache_file
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("recorded generated test-cache bytes")
    assert verifier.verify(tmp_path, manifest)["file_count"] == 1
    assert "**/.hypothesis" in (ROOT / ".dockerignore").read_text().splitlines()
    # The exact cache name is not a blanket exemption for hidden/new code.
    unexpected = source.parent / ".hypothesis_extra/service.py"
    unexpected.parent.mkdir()
    unexpected.write_text("unreviewed application code")
    with pytest.raises(verifier.SourceError, match="source coverage"):
        verifier.verify(tmp_path, manifest)
