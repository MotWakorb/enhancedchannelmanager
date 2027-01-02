"""
Router registry — imports and exports all API routers.

Updated in each phase as new routers are extracted from main.py.
"""
from routers.journal import router as journal_router
from routers.tags import router as tags_router
from routers.profiles import router as profiles_router
from routers import profiles as _profiles
from routers.normalization import router as normalization_router
from routers.streams import router as streams_router
from routers.alert_methods import router as alert_methods_router
from routers.health import router as health_router
from routers import health as _health
from routers.notifications import router as notifications_router
from routers import notifications as _notifications
from routers.stats import router as stats_router
from routers.stream_stats import router as stream_stats_router
from routers.stream_preview import router as stream_preview_router
from routers.tasks import router as tasks_router
from routers.settings import router as settings_router
from routers.epg import router as epg_router
from routers.m3u import router as m3u_router
from routers.m3u_digest import router as m3u_digest_router
from routers.channels import router as channels_router
from routers.channel_groups import router as channel_groups_router
from routers.channel_merges import router as channel_merges_router
from routers.event_sync_reviews import router as event_sync_reviews_router
from routers.profile_conflict_reviews import router as profile_conflict_reviews_router
from routers.event_sync_exclusions import router as event_sync_exclusions_router
from routers.dummy_epg import router as dummy_epg_router
from routers.cloud_targets import router as cloud_targets_router
from routers.sync_targets import router as sync_targets_router
from routers.backup import router as backup_router
from routers.client_errors import router as client_errors_router
from routers.session_starts import router as session_starts_router
from routers.emby import router as emby_router
# ti939.4.2 — appended at the END (not beside event_sync_reviews) to stay
# clear of the in-flight exclusions PR's insertion point.
from routers.event_sync_aliases import router as event_sync_aliases_router
from routers import event_sync_aliases as _event_sync_aliases
# bead r8wd3 — appended at the END to keep the integration merge mechanical.
from routers.stream_warning_exclusions import router as stream_warning_exclusions_router
# bead ppx8o — appended at the END to keep the integration merge mechanical.
from routers.dispatcharr_backups import router as dispatcharr_backups_router
# bead vw2e3 — appended at the END to keep the integration merge mechanical.
from routers.channel_health_visibility import router as channel_health_visibility_router

all_routers = [
    tasks_router,
    journal_router,
    tags_router,
    profiles_router,
    normalization_router,
    streams_router,
    alert_methods_router,
    health_router,
    notifications_router,
    stats_router,
    stream_stats_router,
    stream_preview_router,
    settings_router,
    epg_router,
    m3u_router,
    m3u_digest_router,
    channels_router,
    channel_groups_router,
    channel_merges_router,
    event_sync_reviews_router,
    profile_conflict_reviews_router,
    event_sync_exclusions_router,
    dummy_epg_router,
    cloud_targets_router,
    sync_targets_router,
    backup_router,
    client_errors_router,
    session_starts_router,
    emby_router,
    event_sync_aliases_router,
    stream_warning_exclusions_router,
    dispatcharr_backups_router,
    channel_health_visibility_router,
]

# Routers whose every route is admin-only (bead suwcv). ``main`` mounts each
# behind ``auth.require_admin_for(action)``, so the non-admin refusal names the
# action. A router module that does not otherwise import ``auth`` puts its
# writes here rather than importing ``auth`` itself, which would add an import
# cycle (every router is in one with ``auth`` through this registry).
ADMIN_WRITE_ROUTERS = [
    (_event_sync_aliases.admin_router, _event_sync_aliases.ADMIN_ACTION),
    # bead vrjwg
    (_profiles.stream_profile_admin_router, _profiles.STREAM_PROFILE_ADMIN_ACTION),
    (_profiles.channel_profile_admin_router, _profiles.CHANNEL_PROFILE_ADMIN_ACTION),
    # bead 5k016
    (_health.cache_admin_router, _health.CACHE_ADMIN_ACTION),
    (_notifications.notification_create_admin_router,
     _notifications.NOTIFICATION_CREATE_ADMIN_ACTION),
    (_notifications.notification_read_state_admin_router,
     _notifications.NOTIFICATION_READ_STATE_ADMIN_ACTION),
    (_notifications.notification_delete_admin_router,
     _notifications.NOTIFICATION_DELETE_ADMIN_ACTION),
]
