"""Settings UI labels for the ``POST /api/settings`` request fields.

The settings write gate names each setting it refuses, and an operator knows a
setting by its label in the Settings UI, not by its JSON field id. Each label
here is the visible label of that field's control in the frontend
(``SettingsTab``, ``CleanupSettingsRetentionFields`` and the M3U Manager), or a
short plain-English name where the control has no label of its own (a sort
list, a separator button row, a value the UI never shows).

``test_69z37_settings_admin_only.py`` fails until every ``SettingsRequest``
field has a label here. This module imports nothing from the app.
"""
from __future__ import annotations

SETTINGS_FIELD_LABELS: dict[str, str] = {
    # Dispatcharr connection.
    "url": "Dispatcharr URL",
    "auth_method": "Dispatcharr authentication method",
    "username": "Dispatcharr username",
    "password": "Dispatcharr password",
    "dispatcharr_api_key": "Dispatcharr API key",
    "api_key": "Dispatcharr API key",
    # Channel naming and numbering.
    "auto_rename_channel_number": "Auto-rename channel when number changes",
    "include_channel_number_in_name": "Include channel number in name",
    "channel_number_separator": "Channel number separator",
    "remove_country_prefix": "Remove country prefix",
    "include_country_in_name": "Normalize country prefix format",
    "country_separator": "Country prefix separator",
    "timezone_preference": "Default timezone for regional channel variants",
    "custom_network_prefixes": "Custom network prefixes",
    "custom_network_suffixes": "Custom network suffixes",
    "normalize_on_channel_create": "Apply normalization by default when creating channels",
    "normalization_settings": "Normalization settings",
    "default_channel_profile_ids": "Default profiles for new channels",
    "gracenote_conflict_mode": "Gracenote ID Conflict Handling",
    "epg_auto_match_threshold": "Auto-match confidence threshold",
    "dedup_threshold": "Dedup confidence threshold",
    # Display.
    "theme": "Theme",
    "date_format": "Date format",
    "show_stream_urls": "Show stream URLs in the UI",
    "hide_auto_sync_groups": "Hide auto-sync groups by default",
    "hide_ungrouped_streams": "Hide ungrouped streams",
    "hide_epg_urls": "Hide EPG URLs",
    "hide_m3u_urls": "Hide M3U URLs",
    "dedup_m3u_toast_suppressed": (
        "Suppress “pending merges queued” toast after M3U refresh"
    ),
    "vlc_open_behavior": "Open in VLC Behavior",
    "stream_preview_mode": "Browser Playback Mode",
    # General.
    "stats_poll_interval": "Statistics poll interval (seconds)",
    "user_timezone": "Timezone",
    "backend_log_level": "Backend Log Level",
    "backend_log_file_max_bytes": "Backend log file maximum size",
    "backend_log_file_backup_count": "Backend log file backup count",
    "frontend_log_level": "Frontend Log Level",
    "stream_user_agent": "Stream User-Agent",
    "telemetry_client_errors_enabled": "Client error reporting",
    "public_base_url": "Public Base URL",
    # M3U accounts.
    "linked_m3u_accounts": "Linked M3U accounts",
    "m3u_account_priorities": "M3U account priorities",
    "allow_multi_provider_auto_sync": "Allow multi-provider auto-sync on shared groups",
    "stream_fetch_page_limit": "Stream fetch page limit",
    # Stream probing.
    "stream_probe_timeout": "Probe timeout (seconds)",
    "use_resdet_for_resolution": "Use resdet for resolution detection",
    "stream_probe_schedule_time": "Stream probe schedule time",
    "bitrate_sample_duration": "Bitrate measurement duration",
    "parallel_probing_enabled": "Enable parallel probing",
    "max_concurrent_probes": "Max concurrent probes",
    "probe_capacity_wait_timeout": "Capacity wait timeout (seconds)",
    "profile_distribution_strategy": "Profile distribution strategy",
    "skip_recently_probed_hours": "Skip recently probed streams (hours)",
    "refresh_m3us_before_probe": "Refresh M3Us before probing",
    "auto_reorder_after_probe": "Auto-reorder streams after probe",
    "push_stream_stats_to_dispatcharr": "Reflect stream stats to Dispatcharr",
    "probe_retry_count": "Probe retry count",
    "probe_retry_delay": "Probe retry delay (seconds)",
    "black_screen_detection_enabled": "Black screen detection",
    "black_screen_sample_duration": "Black screen sample duration (seconds)",
    "low_fps_threshold": "Low FPS threshold",
    "low_bitrate_threshold": "Low bitrate threshold (bits/pixel/second)",
    "playback_reconnect_threshold": "Playback reconnect threshold (per played hour)",
    "playback_start_failure_threshold": "Playback start-failure threshold",
    "strike_threshold": "Strike threshold",
    # Smart Sort.
    "stream_sort_priority": "Smart Sort priority order",
    "stream_sort_strategy": "Smart Sort strategy",
    "stream_sort_point_rules": "Smart Sort point rules",
    "stream_sort_tie_order": "When streams tie",
    "stream_sort_enabled": "Smart Sort criteria on or off",
    "deprioritize_failed_streams": "Deprioritize Failed Streams",
    "deprioritize_black_screen": "Deprioritize Black Screen Streams",
    "deprioritize_low_fps": "Deprioritize Low FPS Streams",
    "deprioritize_low_bitrate": "Deprioritize Low Bitrate Streams",
    "deprioritize_unstable": "Deprioritize Unstable Streams",
    "deprioritize_stalled": "Deprioritize Stalled Streams",
    "failed_stream_sort_order": "Failed Stream Ordering",
    # Channel Pipeline.
    "auto_creation_excluded_terms": "Excluded Terms",
    "auto_creation_excluded_groups": "Excluded Groups",
    "auto_creation_exclude_auto_sync_groups": "Exclude streams in Auto Channel Sync groups",
    "max_auto_created_channels_per_run": "Max channels created per run",
    "max_auto_creation_log_entries": "Max execution-log entries per run",
    # Email.
    "smtp_host": "SMTP Host",
    "smtp_port": "SMTP Port",
    "smtp_user": "SMTP username",
    "smtp_password": "SMTP password",
    "smtp_from_email": "From Email",
    "smtp_from_name": "From Name",
    "smtp_use_tls": "SMTP security (TLS)",
    "smtp_use_ssl": "SMTP security (SSL)",
    # Media-server integrations.
    "emby_enabled": "Enable Emby user attribution",
    "emby_base_url": "Emby base URL",
    "emby_api_key": "Emby API key",
    "plex_enabled": "Enable Plex user attribution",
    "plex_base_url": "Plex base URL",
    "plex_token": "Plex token",
    "jellyfin_enabled": "Enable Jellyfin user attribution",
    "jellyfin_base_url": "Jellyfin base URL",
    "jellyfin_api_key": "Jellyfin API key",
    "trusted_media_networks": "Trusted media/proxy networks",
    # Database Cleanup task.
    "m3u_snapshot_days": "M3U snapshot retention (days)",
    "m3u_change_log_days": "M3U change log retention (days)",
    "unique_client_connection_days": "Client connection history retention (days)",
}


def settings_field_label(field: str) -> str:
    """The Settings UI label for ``field``, or ``field`` itself when it has none."""
    return SETTINGS_FIELD_LABELS.get(field, field)
