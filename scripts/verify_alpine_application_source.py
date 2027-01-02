#!/usr/bin/env python3
"""Verify the exact reviewed application snapshot and recorded compatibility history."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_SHA256 = "4964c6454ed11ce340f53bf5f5919df1bc2789bd4efcda78f39dcb71fd21317d"
IGNORED_DIRECTORIES = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
    }
)
IGNORED_PREFIXES = (
    "backend/tests/",
    "frontend/dist/",
    "frontend/coverage/",
    "frontend/playwright-report/",
    "frontend/test-results/",
)


class SourceError(RuntimeError):
    """Source content or coverage differs from the reviewed application."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SourceError(message)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_manifest(path: Path) -> dict:
    require(
        path.is_file() and not path.is_symlink() and sha256(path) == MANIFEST_SHA256,
        "reviewed application source manifest identity mismatch",
    )
    return json.loads(path.read_text())


def included(path: Path) -> bool:
    name = path.as_posix()
    return (
        not any(part in IGNORED_DIRECTORIES for part in path.parts)
        and not any(
            name == prefix.rstrip("/") or name.startswith(prefix)
            for prefix in IGNORED_PREFIXES
        )
        and not name.endswith(".pyc")
    )


def _git(root: Path, args: list[str], stdin: bytes | None = None) -> bytes | None:
    """Run git in ``root`` with no inherited GIT_* redirection; None on any failure.

    Hooks and wrappers export GIT_DIR, GIT_WORK_TREE and GIT_INDEX_FILE, which
    would make git answer for some other repository. ``core.excludesFile`` is
    switched off because a personal ignore file is not reviewed tree content.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "-c", "core.excludesFile=" + os.devnull, *args],
            cwd=root,
            env=env,
            input=stdin,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    # check-ignore exits 1 when nothing it was asked about is ignored.
    if result.returncode != 0 and not (args[0] == "check-ignore" and result.returncode == 1):
        return None
    return result.stdout


def _parent_directories(relative: str) -> list[str]:
    parts = relative.split("/")
    return ["/".join(parts[:index]) for index in range(1, len(parts))]


def ignored_untracked_paths(root: Path, candidates: list[str]) -> set[str]:
    """Return the candidates that are gitignored, untracked build output.

    A candidate is skipped only when all of these hold:

    - ``root`` is itself the top of a git work tree (a ``git archive`` export,
      or any copy without ``.git``, gets the empty set and strict coverage);
    - git does not track it, so nothing that ships in a checkout is hidden;
    - it, or a directory above it, is ignored by a ``.gitignore`` whose
      working-tree bytes equal the one committed at HEAD. Rules from
      ``.git/info/exclude``, a personal excludes file, an untracked
      ``.gitignore`` or uncommitted edits never hide a file, so a forgotten
      new source file is still reported as extra.

    Any git failure returns the empty set, which is the strict behaviour.
    """
    toplevel = _git(root, ["rev-parse", "--show-toplevel"])
    if toplevel is None or Path(os.fsdecode(toplevel.strip())).resolve() != root.resolve():
        return set()
    tracked_output = _git(root, ["ls-files", "-z", "--", "backend", "frontend", "mcp-server"])
    if tracked_output is None:
        return set()
    tracked = set(os.fsdecode(tracked_output).split("\0")) - {""}
    untracked = sorted(set(candidates) - tracked)
    if not untracked:
        return set()
    queries = sorted(
        set(untracked).union(*(_parent_directories(path) for path in untracked))
    )
    checked = _git(
        root,
        ["check-ignore", "-z", "-v", "--stdin"],
        stdin=b"".join(os.fsencode(path) + b"\0" for path in queries),
    )
    if checked is None:
        return set()
    fields = os.fsdecode(checked).split("\0")[:-1]
    if len(fields) % 4:
        return set()
    source_of = {
        fields[index + 3]: fields[index] for index in range(0, len(fields), 4)
    }
    sources = sorted(
        {
            source
            for source in source_of.values()
            if source
            and not os.path.isabs(source)
            and PurePosixPath(source).name == ".gitignore"
            and ".." not in PurePosixPath(source).parts
            and not source.startswith(".git/")
        }
    )
    committed: set[str] = set()
    if sources:
        listed = _git(root, ["ls-tree", "-z", "HEAD", "--", *sources])
        hashed = _git(root, ["hash-object", "--", *sources])
        if listed is None or hashed is None:
            return set()
        at_head = {}
        for entry in os.fsdecode(listed).split("\0"):
            if entry:
                meta, _, path = entry.partition("\t")
                at_head[path] = meta.split()[-1]
        in_tree = dict(zip(sources, os.fsdecode(hashed).split()))
        committed = {
            source
            for source in sources
            if source in at_head
            and at_head[source] == in_tree.get(source)
            and not (root / source).is_symlink()
        }
    ignored = {path for path, source in source_of.items() if source in committed}
    return {
        path
        for path in untracked
        if path in ignored or any(parent in ignored for parent in _parent_directories(path))
    }


def verify(root: Path, manifest: dict) -> dict:
    rows = manifest["files"]
    require(
        rows and len({row["path"] for row in rows}) == len(rows),
        "complete unique application source map required",
    )
    for row in rows:
        name = PurePosixPath(row["path"])
        require(
            not name.is_absolute()
            and ".." not in name.parts
            and name.parts[0] in {"backend", "frontend", "mcp-server"},
            "unsafe application source path",
        )
        path = root / name
        require(
            path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(root.resolve()),
            "regular application source file required: " + row["path"],
        )
        require(
            sha256(path) == row["sha256"]
            and bool(path.stat().st_mode & 0o111) == row["executable"],
            "application source bytes or executable bit differ: " + row["path"],
        )
    walked = []
    for name in ["backend", "frontend", "mcp-server"]:
        directory = root / name
        if not directory.exists():
            continue
        for current, directories, files in os.walk(directory, followlinks=False):
            for name in list(directories):
                path = Path(current) / name
                relative = path.relative_to(root)
                if not included(relative):
                    directories.remove(name)
                elif path.is_symlink():
                    walked.append((relative.as_posix(), True))
            for name in files:
                relative = (Path(current) / name).relative_to(root)
                if included(relative):
                    walked.append((relative.as_posix(), False))
    skipped = ignored_untracked_paths(root, [relative for relative, _ in walked])
    actual = set()
    for relative, directory_symlink in walked:
        if relative in skipped:
            continue
        require(
            not directory_symlink,
            "application source directory symlink forbidden: " + relative,
        )
        path = root / relative
        require(
            not path.is_symlink() and stat.S_ISREG(path.lstat().st_mode),
            "regular application source file required: " + relative,
        )
        actual.add(relative)
    expected = {row["path"] for row in rows}
    require(
        actual == expected,
        "application source coverage mismatch: "
        + repr(
            {"missing": sorted(expected - actual), "extra": sorted(actual - expected)}
        ),
    )
    return {
        "status": "PINNED_APPLICATION_SOURCE_ONLY",
        "file_count": len(rows),
        "ignored_untracked_excluded": len(skipped),
        "manifest_sha256": MANIFEST_SHA256,
        "baseline_application_commit": manifest.get("baseline_application_commit"),
        "approved_application_update": manifest.get("approved_application_update"),
        "best_effort_probe_update": manifest.get("best_effort_probe_update"),
        "dependency_security_update": manifest.get("dependency_security_update"),
        "ci_runner_repair_update": manifest.get("ci_runner_repair_update"),
        "m3u_change_exclusions_update": manifest.get("m3u_change_exclusions_update"),
        "postcreate_profile_intent_update": manifest.get("postcreate_profile_intent_update"),
        "postcreate_profile_review_update": manifest.get("postcreate_profile_review_update"),
        "postcreate_profile_review_delta_update": manifest.get("postcreate_profile_review_delta_update"),
        "postcreate_profile_number_retry_update": manifest.get("postcreate_profile_number_retry_update"),
        "vitest_mocker_security_update": manifest.get("vitest_mocker_security_update"),
        "owned_evidence_mode_update": manifest.get("owned_evidence_mode_update"),
        "pending_merge_preview_update": manifest.get("pending_merge_preview_update"),
        "telegram_html_escape_update": manifest.get("telegram_html_escape_update"),
        "smtp_html_escape_update": manifest.get("smtp_html_escape_update"),
        "mcp_tools_heading_update": manifest.get("mcp_tools_heading_update"),
        "m3u_empty_state_update": manifest.get("m3u_empty_state_update"),
        "publish_concurrency_update": manifest.get("publish_concurrency_update"),
        "search_reload_mount_update": manifest.get("search_reload_mount_update"),
        "dual_failure_alert_update": manifest.get("dual_failure_alert_update"),
        "explicit_profile_selection_update": manifest.get("explicit_profile_selection_update"),
        "restored_profile_intent_update": manifest.get("restored_profile_intent_update"),
        "restore_drill_link_update": manifest.get("restore_drill_link_update"),
        "startup_env_contract_docs_update": manifest.get("startup_env_contract_docs_update"),
        "renumber_journal_start_update": manifest.get("renumber_journal_start_update"),
        "renumber_baselines_update": manifest.get("renumber_baselines_update"),
        "saved_restore_snapshot_update": manifest.get("saved_restore_snapshot_update"),
        "patch_number_baselines_update": manifest.get("patch_number_baselines_update"),
        "yaml_budgets_update": manifest.get("yaml_budgets_update"),
        "credential_error_boundaries_update": manifest.get("credential_error_boundaries_update"),
        "apply_error_boundaries_update": manifest.get("apply_error_boundaries_update"),
        "sync_reporting_update": manifest.get("sync_reporting_update"),
        "gate_e2e_safety_update": manifest.get("gate_e2e_safety_update"),
        "mako_security_update": manifest.get("mako_security_update"),
        "ruff_triage_update": manifest.get("ruff_triage_update"),
        "css_token_lint_update": manifest.get("css_token_lint_update"),
        "digest_html_escape_update": manifest.get("digest_html_escape_update"),
        "backup_notice_accuracy_update": manifest.get("backup_notice_accuracy_update"),
        "discord_digest_mentions_update": manifest.get("discord_digest_mentions_update"),
        "preview_preflight_refusal_update": manifest.get("preview_preflight_refusal_update"),
        "native_baseline_retirement_update": manifest.get("native_baseline_retirement_update"),
        "fetch_transport_retry_update": manifest.get("fetch_transport_retry_update"),
        "publish_authorization_wait_update": manifest.get("publish_authorization_wait_update"),
        "upstream_error_detail_update": manifest.get("upstream_error_detail_update"),
        "restore_artifact_pool_binding_update": manifest.get("restore_artifact_pool_binding_update"),
        "sync_preview_metric_busybox_route_update": manifest.get("sync_preview_metric_busybox_route_update"),
        "safe_yaml_export_update": manifest.get("safe_yaml_export_update"),
        "pipeline_error_redaction_update": manifest.get("pipeline_error_redaction_update"),
        "discord_alert_escape_update": manifest.get("discord_alert_escape_update"),
        "redaction_followups_update": manifest.get("redaction_followups_update"),
        "numbering_baseline_update": manifest.get("numbering_baseline_update"),
        "container_persistence_update": manifest.get("container_persistence_update"),
        "undo_history_update": manifest.get("undo_history_update"),
        "backend_followups_update": manifest.get("backend_followups_update"),
        "cve_gosu_go_update": manifest.get("cve_gosu_go_update"),
        "editmode_journal_update": manifest.get("editmode_journal_update"),
        "data_integrity_decisions_update": manifest.get("data_integrity_decisions_update"),
        "ux_decisions_update": manifest.get("ux_decisions_update"),
        "docs_screenshots_update": manifest.get("docs_screenshots_update"),
        "docs_node_and_auth_banner_update": manifest.get("docs_node_and_auth_banner_update"),
        "webhook_checkpoint_rollback_update": manifest.get("webhook_checkpoint_rollback_update"),
        "pool_heal_rollback_warn_update": manifest.get("pool_heal_rollback_warn_update"),
        "rtmp_probe_connect_update": manifest.get("rtmp_probe_connect_update"),
        "rtp_preview_timeouts_update": manifest.get("rtp_preview_timeouts_update"),
        "local_active_window_update": manifest.get("local_active_window_update"),
        "udp_timeout_modal_focus_update": manifest.get("udp_timeout_modal_focus_update"),
        "bind_keys_restore_tz_update": manifest.get("bind_keys_restore_tz_update"),
        "rtcp_fifo_update": manifest.get("rtcp_fifo_update"),
        "credential_redaction_update": manifest.get("credential_redaction_update"),
        "ci_timeout_update": manifest.get("ci_timeout_update"),
        "redact_partial_encoding_update": manifest.get("redact_partial_encoding_update"),
        "ci_parallel_notes_update": manifest.get("ci_parallel_notes_update"),
        "editmode_group_delete_update": manifest.get("editmode_group_delete_update"),
        "undo_history_link_epg_update": manifest.get("undo_history_link_epg_update"),
        "loop_test_epg_help_update": manifest.get("loop_test_epg_help_update"),
        "test_hygiene_undo_cache_update": manifest.get(
            "test_hygiene_undo_cache_update"
        ),
        "coverage_sysmon_update": manifest.get("coverage_sysmon_update"),
        "focus_journal_retention_update": manifest.get(
            "focus_journal_retention_update"
        ),
        "vitest5_update": manifest.get("vitest5_update"),
        "snapshot_deleted_channel_update": manifest.get(
            "snapshot_deleted_channel_update"
        ),
        "mcp_sqlite_floor_update": manifest.get("mcp_sqlite_floor_update"),
        "rollback_connection_guards_update": manifest.get(
            "rollback_connection_guards_update"
        ),
        "mcp_no_cache_update": manifest.get("mcp_no_cache_update"),
        "rollback_render_update": manifest.get("rollback_render_update"),
        "group_settings_quadratic_update": manifest.get(
            "group_settings_quadratic_update"
        ),
        "mcp_tool_grid_inventory_update": manifest.get(
            "mcp_tool_grid_inventory_update"
        ),
        "bundle_groups_preview_abort_update": manifest.get(
            "bundle_groups_preview_abort_update"
        ),
        "libffi_source_route_update": manifest.get("libffi_source_route_update"),
        "clear_all_groups_update": manifest.get("clear_all_groups_update"),
        "libxml2_package_update": manifest.get("libxml2_package_update"),
        "alpine_ffmpeg_package_update": manifest.get(
            "alpine_ffmpeg_package_update"
        ),
        "ffmpeg_gate_hardening_update": manifest.get("ffmpeg_gate_hardening_update"),
        "librsvg_removal_update": manifest.get("librsvg_removal_update"),
        "busybox_alpine_package_update": manifest.get("busybox_alpine_package_update"),
        "gosu_go_1_26_12_update": manifest.get("gosu_go_1_26_12_update"),
        "m3u_upstream_errors_update": manifest.get("m3u_upstream_errors_update"),
        "su_exec_update": manifest.get("su_exec_update"),
        "debug_bundle_expiry_test_update": manifest.get(
            "debug_bundle_expiry_test_update"
        ),
        "m3u_request_validation_names_update": manifest.get(
            "m3u_request_validation_names_update"
        ),
        "live_status_blocked_update": manifest.get("live_status_blocked_update"),
        "collision_speed_test_update": manifest.get("collision_speed_test_update"),
        "operator_names_update": manifest.get("operator_names_update"),
        "null_name_and_id_text_update": manifest.get("null_name_and_id_text_update"),
        "frontend_id_text_update": manifest.get("frontend_id_text_update"),
        "test_event_loop_isolation_update": manifest.get(
            "test_event_loop_isolation_update"
        ),
        "edge_distfiles_fallback_update": manifest.get(
            "edge_distfiles_fallback_update"
        ),
        "clean_stop_breaker_update": manifest.get("clean_stop_breaker_update"),
        "ci_transient_rerun_update": manifest.get("ci_transient_rerun_update"),
        "numbering_answer_kept_update": manifest.get("numbering_answer_kept_update"),
        "docs_creds_small_fixes_update": manifest.get(
            "docs_creds_small_fixes_update"
        ),
        "fastapi_route_resolution_update": manifest.get(
            "fastapi_route_resolution_update"
        ),
        "epg_relink_schedules_direct_update": manifest.get(
            "epg_relink_schedules_direct_update"
        ),
        "verify_saved_backup_docs_update": manifest.get(
            "verify_saved_backup_docs_update"
        ),
        "security_confirmations_and_sidecar_scope": manifest.get(
            "security_confirmations_and_sidecar_scope"
        ),
        "schema_case_and_backup_wording": manifest.get(
            "schema_case_and_backup_wording"
        ),
        "upstream_fallback_and_stale_publish_skip": manifest.get(
            "upstream_fallback_and_stale_publish_skip"
        ),
        "vite_dev_server_advisory_update": manifest.get(
            "vite_dev_server_advisory_update"
        ),
        "ci_refusal_messages_and_lockfile_guard": manifest.get(
            "ci_refusal_messages_and_lockfile_guard"
        ),
        "pin_retirement_and_mirror_outage_fallthrough": manifest.get(
            "pin_retirement_and_mirror_outage_fallthrough"
        ),
        "boot_schema_quiet_and_checkpoint_revert_reports": manifest.get(
            "boot_schema_quiet_and_checkpoint_revert_reports"
        ),
        "transient_rerun_alpine_python_and_named_ci_checks": manifest.get(
            "transient_rerun_alpine_python_and_named_ci_checks"
        ),
        "candidate_download_retry_and_ecm_cache_drop": manifest.get(
            "candidate_download_retry_and_ecm_cache_drop"
        ),
        "docs_only_lane": manifest.get("docs_only_lane"),
        "browser_specs_ci": manifest.get("browser_specs_ci"),
        "classifier_acquisition_fix": manifest.get("classifier_acquisition_fix"),
        "visually_hidden_size_floors": manifest.get("visually_hidden_size_floors"),
        "publish_past_docs_only_commits": manifest.get(
            "publish_past_docs_only_commits"
        ),
        "publish_compare_failure_fails": manifest.get(
            "publish_compare_failure_fails"
        ),
        "alpine_python_time_limit": manifest.get("alpine_python_time_limit"),
        "stale_stream_scan_cache": manifest.get("stale_stream_scan_cache"),
        "source_fetch_retries": manifest.get("source_fetch_retries"),
        "stream_usage_concurrency": manifest.get("stream_usage_concurrency"),
        "parallel_backend_test_tools": manifest.get("parallel_backend_test_tools"),
        "gitlab_archive_rebuild": manifest.get("gitlab_archive_rebuild"),
        "notification_failure_log_scrub": manifest.get(
            "notification_failure_log_scrub"
        ),
        "log_sink_scrub": manifest.get("log_sink_scrub"),
        "onedrive_folder_path": manifest.get("onedrive_folder_path"),
        "stream_usage_partial_top_watched_index": manifest.get(
            "stream_usage_partial_top_watched_index"
        ),
        "vacuum_free_space_and_settings_carry_over": manifest.get(
            "vacuum_free_space_and_settings_carry_over"
        ),
        "backup_free_space": manifest.get("backup_free_space"),
        "cleanup_settings_retention_ui": manifest.get(
            "cleanup_settings_retention_ui"
        ),
        "log_scrub_crash_hooks_mcp": manifest.get(
            "log_scrub_crash_hooks_mcp"
        ),
        "m3u_snapshot_keep_newest": manifest.get(
            "m3u_snapshot_keep_newest"
        ),
        "log_scrub_webhook_shapes_parity": manifest.get(
            "log_scrub_webhook_shapes_parity"
        ),
        "backup_scrub_peak_journal_off": manifest.get(
            "backup_scrub_peak_journal_off"
        ),
        "apkindex_split_list_fields": manifest.get("apkindex_split_list_fields"),
        "settings_partial_save": manifest.get("settings_partial_save"),
        "backup_temp_sweep_and_restore_space": manifest.get(
            "backup_temp_sweep_and_restore_space"
        ),
        "upload_admission_before_body_read": manifest.get(
            "upload_admission_before_body_read"
        ),
        "address_change_reentry": manifest.get("address_change_reentry"),
        "restore_address_change_clear": manifest.get("restore_address_change_clear"),
        "restore_outbound_url_check": manifest.get("restore_outbound_url_check"),
        "media_client_outbound_pin": manifest.get("media_client_outbound_pin"),
        "sync_target_destination_move": manifest.get("sync_target_destination_move"),
        "dispatcharr_client_outbound_pin": manifest.get("dispatcharr_client_outbound_pin"),
        "m3u_epg_fetch_outbound_pin": manifest.get("m3u_epg_fetch_outbound_pin"),
        "stream_lan_redirect_metadata_deny": manifest.get("stream_lan_redirect_metadata_deny"),
        "alpine_vendor_fix_floors": manifest.get("alpine_vendor_fix_floors"),
        "operator_text_fixes": manifest.get("operator_text_fixes"),
        "destination_and_login_fixes": manifest.get("destination_and_login_fixes"),
        "outbound_lan_band_rules": manifest.get("outbound_lan_band_rules"),
        "m3u_account_read_shape": manifest.get("m3u_account_read_shape"),
        "m3u_baseline_and_deleted_account_snapshots": manifest.get(
            "m3u_baseline_and_deleted_account_snapshots"
        ),
        "outbound_destination_validation": manifest.get(
            "outbound_destination_validation"
        ),
        "operator_text_and_log_hygiene": manifest.get(
            "operator_text_and_log_hygiene"
        ),
        "restore_wording_and_refusal_text": manifest.get(
            "restore_wording_and_refusal_text"
        ),
        "outbound_upload_hardening": manifest.get("outbound_upload_hardening"),
        "m3u_url_mask_mcp_shape_and_guides": manifest.get(
            "m3u_url_mask_mcp_shape_and_guides"
        ),
        "outbound_ranges_log_scrub_sync_move_and_restore_report": manifest.get(
            "outbound_ranges_log_scrub_sync_move_and_restore_report"
        ),
        "m3u_history_smtp_close_sync_rebind_and_backup_paths": manifest.get(
            "m3u_history_smtp_close_sync_rebind_and_backup_paths"
        ),
        "cloud_retention_log_masking_settings_gate_and_smtp_ehlo": manifest.get(
            "cloud_retention_log_masking_settings_gate_and_smtp_ehlo"
        ),
        "cloud_listing_redaction_parity_and_timing_guards": manifest.get(
            "cloud_listing_redaction_parity_and_timing_guards"
        ),
        "settings_admin_gate_backup_sidecars_and_upstream_status": manifest.get(
            "settings_admin_gate_backup_sidecars_and_upstream_status"
        ),
        "dispatcharr_035_admin_writes_and_profile_restore": manifest.get(
            "dispatcharr_035_admin_writes_and_profile_restore"
        ),
        "compound_conditions_download_links_user_profile_remap_and_admin_writes": manifest.get(
            "compound_conditions_download_links_user_profile_remap_and_admin_writes"
        ),
        "cloud_backup_providers_drive_id_and_upload_sessions": manifest.get(
            "cloud_backup_providers_drive_id_and_upload_sessions"
        ),
        "non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles": manifest.get(
            "non_admin_login_notice_sync_exclusion_rollback_refusal_and_locked_stream_profiles"
        ),
        "non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login": manifest.get(
            "non_admin_controls_restore_refusals_upstream_status_onedrive_patch_and_m3u_url_login"
        ),
        "probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links": manifest.get(
            "probe_gate_notice_names_abort_log_download_refusals_restore_identity_sync_lookup_open_file_uploads_and_hard_links"
        ),
        "restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output": manifest.get(
            "restart_gate_bulk_commit_refusal_open_file_checksum_real_webdav_and_ignored_build_output"
        ),
        "webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus": manifest.get(
            "webdav_mkcol_folders_mcp_bulk_commit_scope_notification_route_m3u_changes_and_stats_focus"
        ),
        "date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note": manifest.get(
            "date_placeholder_glibc_parity_http_client_log_hierarchy_mcp_task_scope_and_mcp_dockerfile_note"
        ),
        "tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins": manifest.get(
            "tls_plan_pair_forwarding_cleanup_rollback_resume_mcp_digest_delivery_scope_and_action_pins"
        ),
        "cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments": manifest.get(
            "cleanup_uncertain_resolve_tls_sidecar_job_forwarding_apply_timeout_session_scope_group_rename_stored_config_tasks_and_pin_comments"
        ),
        "cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests": manifest.get(
            "cleanup_already_detached_cancelled_rollback_and_xc_id_segment_tests"
        ),
        "image_test_exclusion_and_fixture_scrub": manifest.get(
            "image_test_exclusion_and_fixture_scrub"
        ),
        "contributor_guidance_test_data_rule": manifest.get(
            "contributor_guidance_test_data_rule"
        ),
        "release_gate_quality_alert_severity": manifest.get(
            "release_gate_quality_alert_severity"
        ),
        "release_0_18_2_version_touchpoints": manifest.get(
            "release_0_18_2_version_touchpoints"
        ),
        "post_release_0_18_2_build_counter_reopen": manifest.get(
            "post_release_0_18_2_build_counter_reopen"
        ),
        "stats_route_error_toast_fixture": manifest.get(
            "stats_route_error_toast_fixture"
        ),
        "provider_hostname_comment_scrub": manifest.get(
            "provider_hostname_comment_scrub"
        ),
        "board_publish_scan_and_pr_scan": manifest.get(
            "board_publish_scan_and_pr_scan"
        ),
        "codeql_full_pr_analysis_and_harness_pin": manifest.get(
            "codeql_full_pr_analysis_and_harness_pin"
        ),
        "dispatcharr_v019_features_batch1": manifest.get(
            "dispatcharr_v019_features_batch1"
        ),
        "m3u_delete_dialog_type_scale_owner": manifest.get(
            "m3u_delete_dialog_type_scale_owner"
        ),
        "dispatcharr_v019_features_batch2": manifest.get(
            "dispatcharr_v019_features_batch2"
        ),
        "dispatcharr_v019_features_batch3": manifest.get(
            "dispatcharr_v019_features_batch3"
        ),
        "dispatcharr_v019_bugfix_batch4": manifest.get(
            "dispatcharr_v019_bugfix_batch4"
        ),
        "dispatcharr_v019_features_batch5": manifest.get(
            "dispatcharr_v019_features_batch5"
        ),
        "legacy_full_restore_round_trip": manifest.get(
            "legacy_full_restore_round_trip"
        ),
        "outbound_redirect_refusal": manifest.get(
            "outbound_redirect_refusal"
        ),
        "sidecar_allow_list_scope": manifest.get(
            "sidecar_allow_list_scope"
        ),
        "sidecar_identity_scope_and_backup_row_labels": manifest.get(
            "sidecar_identity_scope_and_backup_row_labels"
        ),
        "test_order_isolation_update": manifest.get(
            "test_order_isolation_update"
        ),
        "test_guards_buildkit_pin_update": manifest.get(
            "test_guards_buildkit_pin_update"
        ),
        "rollback_incomplete_update": manifest.get("rollback_incomplete_update"),
        "tie_setting_build_cache_update": manifest.get(
            "tie_setting_build_cache_update"
        ),
        "rollback_warn_numbers_update": manifest.get("rollback_warn_numbers_update"),
        "dbas_logo_hygiene_update": manifest.get("dbas_logo_hygiene_update"),
        "event_sync_pin_detach_update": manifest.get("event_sync_pin_detach_update"),
        "stall_bitrate_picker_update": manifest.get("stall_bitrate_picker_update"),
        "probe_input_format_policy_update": manifest.get("probe_input_format_policy_update"),
        "digest_group_picker_update": manifest.get("digest_group_picker_update"),
        "hls_relay_segment_extension_update": manifest.get("hls_relay_segment_extension_update"),
        "ecm_side_probe_errors_update": manifest.get("ecm_side_probe_errors_update"),
        "restore_logo_match_ambiguity_update": manifest.get("restore_logo_match_ambiguity_update"),
        "probe_caps_and_health_push_update": manifest.get("probe_caps_and_health_push_update"),
        "backup_logo_filename_collision_update": manifest.get("backup_logo_filename_collision_update"),
        "stall_detection_and_focus_update": manifest.get("stall_detection_and_focus_update"),
        "dbas_relative_logo_urls_update": manifest.get("dbas_relative_logo_urls_update"),
        "channel_pipeline_nested_params_update": manifest.get("channel_pipeline_nested_params_update"),
        "m3u_digest_include_patterns_update": manifest.get("m3u_digest_include_patterns_update"),
        "black_screen_scan_bounded_fanout_update": manifest.get("black_screen_scan_bounded_fanout_update"),
        "smart_sort_current_order_ties_update": manifest.get("smart_sort_current_order_ties_update"),
        "playback_probe_unstable_update": manifest.get("playback_probe_unstable_update"),
        "hls_segment_bitrate_update": manifest.get("hls_segment_bitrate_update"),
        "alert_webhook_and_docs_update": manifest.get("alert_webhook_and_docs_update"),
        "ux_contrast_and_copy_update": manifest.get("ux_contrast_and_copy_update"),
        "probe_accuracy_and_mutex_update": manifest.get("probe_accuracy_and_mutex_update"),
        "logging_and_forwarding_update": manifest.get("logging_and_forwarding_update"),
        "rollback_safety_update": manifest.get("rollback_safety_update"),
        "router_log_redaction_update": manifest.get("router_log_redaction_update"),
        "journal_rollback_integrity_update": manifest.get("journal_rollback_integrity_update"),
        "stored_text_redaction_update": manifest.get("stored_text_redaction_update"),
        "pip_removal_update": manifest.get("pip_removal_update"),
        "capture_redaction_update": manifest.get("capture_redaction_update"),
        "integrity_logging_update": manifest.get("integrity_logging_update"),
        "combined_batch_update": manifest.get("combined_batch_update"),
        "alert_routing_update": manifest.get("alert_routing_update"),
        "css_system_update": manifest.get("css_system_update"),
        "apk_tools_route_update": manifest.get("apk_tools_route_update"),
        "ux_batches_update": manifest.get("ux_batches_update"),
        "node22_jsdom31_update": manifest.get("node22_jsdom31_update"),
        "security_batch_3_update": manifest.get("security_batch_3_update"),
        "recharts_3_update": manifest.get("recharts_3_update"),
        "security_small_batch_update": manifest.get("security_small_batch_update"),
        "eslint_minimatch_update": manifest.get("eslint_minimatch_update"),
        "adaptations": [
            row
            for row in rows
            if "adaptation_commit" in row or "adaptation_reason" in row
        ],
        "scope": "Exact pinned application source candidate, including coordinated Vitest development-tool hardening, post-create profile-intent recovery, shared M3U Changes exclusions, prior group-deletion/probe repairs and version touchpoints, retaining date and container-base compatibility history. Excludes backend tests and Docker-excluded build/cache artifacts, and, when the root is a git work tree, untracked files ignored by committed, unmodified .gitignore rules (counted in ignored_untracked_excluded). Not independent review, runtime, advisory, publication or deployed approval.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output-file", type=Path, required=True)
    args = parser.parse_args()
    require(
        not args.output_file.exists() and not args.output_file.is_symlink(),
        "application source evidence must be fresh",
    )
    record = verify(
        args.root, load_manifest(ROOT / "docker/alpine-native/application-source.json")
    )
    args.output_file.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    print(json.dumps(record, sort_keys=True))


if __name__ == "__main__":
    main()
