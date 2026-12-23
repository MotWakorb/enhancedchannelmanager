"""
Alert Methods Framework.

Provides abstract base class and registry for external notification methods
(Discord, Telegram, SMTP, etc.).

Supports notification batching/digest mode: when multiple notifications arrive
within a short window, they are combined into a single digest message.
"""
import asyncio
import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional, Dict, Any, Type, List

from log_utils import redact_exception

logger = logging.getLogger(__name__)

# Default digest window in seconds - alerts within this window are batched together
DEFAULT_DIGEST_WINDOW_SECONDS = 30

# Alert categories (GH #1026). Every alert carries one category, and each alert
# method's ``alert_sources`` JSON can switch categories off for that method. A
# category with no section in ``alert_sources`` is enabled. The first three
# take extra filters (EPG source / M3U account lists, a probe-failure
# threshold); the rest are plain on/off sections: ``{"enabled": false}``.
ENTITY_FILTER_ALERT_CATEGORIES: Dict[str, str] = {
    # category -> the alert_sources key holding its selected entity ids
    "epg_refresh": "source_ids",
    "m3u_refresh": "account_ids",
}
TOGGLE_ALERT_CATEGORIES = frozenset({
    "task_results",
    "channel_pipeline",
    "dbas_backup",
    "dbas_sync",
    "emby",
    "profile_conflicts",
    "other",
})
ALERT_CATEGORIES = frozenset(
    set(ENTITY_FILTER_ALERT_CATEGORIES) | {"probe_failures"} | TOGGLE_ALERT_CATEGORIES
)
# An alert raised without a category is filed under "other", so switching
# "other" off really drops everything that is not in a named category.
DEFAULT_ALERT_CATEGORY = "other"

# Scheduled tasks whose result alerts belong to a feature category rather than
# the generic "task_results". Both stream-probe schedulers share the
# probe-failure filter.
_TASK_ALERT_CATEGORIES: Dict[str, str] = {
    "stream_probe": "probe_failures",
    "failed_stream_reprobe": "probe_failures",
    "auto_creation": "channel_pipeline",
    "dbas_backup": "dbas_backup",
    "dbas_restore": "dbas_backup",
}


def alert_category_for_task(task_id: str) -> str:
    """The alert category for a scheduled task's start and result alerts."""
    return _TASK_ALERT_CATEGORIES.get(task_id, "task_results")


def truncate_text(text: str, limit: int) -> str:
    """Trim ``text`` to at most ``limit`` characters, marking the cut with "…".

    Used by methods whose upstream rejects an over-long message outright
    (Discord embeds, Telegram's 4096-character text), so a large digest is
    shortened instead of lost.
    """
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _scrub_outbound(value: Any) -> Any:
    """``value`` with every string scrubbed of credentials, structure kept.

    Alert text leaves ECM (Discord, Telegram, ntfy, SMTP, webhooks) and can
    quote provider-supplied names and upstream error text, which can carry a
    credential-bearing URL. Strings go through
    :func:`log_utils.redact_stored_credentials`; dicts, lists and tuples are
    copied with their strings scrubbed; anything else is returned as it is
    (enhancedchannelmanager-f88y3.26).
    """
    if isinstance(value, str):
        from log_utils import redact_stored_credentials

        return redact_stored_credentials(value)
    if isinstance(value, dict):
        return {key: _scrub_outbound(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_outbound(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_outbound(item) for item in value)
    return value


class AlertMessage:
    """Represents a message to be sent through alert methods.

    The title, message, source and metadata strings are scrubbed of
    credentials here, once, so every alert method and the digest built from
    these messages sends the scrubbed text (:func:`_scrub_outbound`).
    """

    def __init__(
        self,
        title: str,
        message: str,
        notification_type: str = "info",
        source: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        alert_category: Optional[str] = None,
    ):
        self.title = _scrub_outbound(title)
        self.message = _scrub_outbound(message)
        self.notification_type = notification_type  # info, success, warning, error
        self.source = _scrub_outbound(source)
        self.metadata = _scrub_outbound(metadata or {})
        # The ALERT_CATEGORIES key the manager filed this alert under; the
        # generic webhook publishes it as ``category`` (GH #1026 part 2).
        self.alert_category = alert_category
        self.timestamp = datetime.utcnow()

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "message": self.message,
            "type": self.notification_type,
            "source": self.source,
            "metadata": self.metadata,
            "timestamp": self.timestamp.isoformat() + "Z",
        }


class AlertMethod(ABC):
    """Abstract base class for alert methods."""

    # Method type identifier (e.g., "discord", "telegram", "smtp")
    method_type: str = ""

    # Human-readable name
    display_name: str = ""

    # Required config fields for this method type
    required_config_fields: List[str] = []

    # Optional config fields with defaults
    optional_config_fields: Dict[str, Any] = {}

    def __init__(self, method_id: int, name: str, config: Dict[str, Any]):
        self.method_id = method_id
        self.name = name
        self.config = config

    @abstractmethod
    async def send(self, message: AlertMessage) -> bool:
        """
        Send a message through this method.

        Args:
            message: The AlertMessage to send

        Returns:
            True if sent successfully, False otherwise
        """
        pass

    @abstractmethod
    async def test_connection(self) -> tuple[bool, str]:
        """
        Test the method connection/credentials.

        Returns:
            Tuple of (success, message)
        """
        pass

    @classmethod
    def validate_config(cls, config: Dict[str, Any]) -> tuple[bool, str]:
        """
        Validate the configuration for this method type.

        Returns:
            Tuple of (is_valid, error_message)
        """
        missing = []
        for field in cls.required_config_fields:
            if field not in config or not config[field]:
                missing.append(field)

        if missing:
            return False, f"Missing required fields: {', '.join(missing)}"

        return True, ""

    def format_message(self, message: AlertMessage) -> str:
        """
        Format a message for this method. Override in subclasses for
        method-specific formatting (e.g., Markdown for Discord).
        """
        parts = []
        if message.title:
            parts.append(f"**{message.title}**")
        parts.append(message.message)
        if message.source:
            parts.append(f"Source: {message.source}")
        return "\n".join(parts)

    def get_emoji(self, notification_type: str) -> str:
        """Get an emoji for the notification type."""
        return {
            "info": "ℹ️",
            "success": "✅",
            "warning": "⚠️",
            "error": "❌",
        }.get(notification_type, "📢")

    async def send_digest(self, messages: List[AlertMessage]) -> bool:
        """
        Send a digest of multiple messages.

        Default implementation combines messages and sends as one.
        Subclasses can override for method-specific digest formatting.

        Args:
            messages: List of AlertMessages to send as a digest

        Returns:
            True if sent successfully, False otherwise
        """
        if not messages:
            return True

        if len(messages) == 1:
            # Single message, just send normally
            return await self.send(messages[0])

        # Build a combined digest message
        digest = self._build_digest(messages)
        return await self.send(digest)

    def _build_digest(self, messages: List[AlertMessage]) -> AlertMessage:
        """Build a digest AlertMessage from multiple messages."""
        # Count by type
        counts = {"success": 0, "error": 0, "warning": 0, "info": 0}
        for msg in messages:
            counts[msg.notification_type] = counts.get(msg.notification_type, 0) + 1

        # Determine overall status
        if counts["error"] > 0:
            overall_type = "error"
        elif counts["warning"] > 0:
            overall_type = "warning"
        elif counts["success"] > 0:
            overall_type = "success"
        else:
            overall_type = "info"

        # Build summary
        summary_parts = []
        if counts["success"]:
            summary_parts.append(f"{counts['success']} succeeded")
        if counts["error"]:
            summary_parts.append(f"{counts['error']} failed")
        if counts["warning"]:
            summary_parts.append(f"{counts['warning']} warnings")
        if counts["info"]:
            summary_parts.append(f"{counts['info']} info")

        # Build message body
        body_parts = []
        for msg in messages:
            emoji = self.get_emoji(msg.notification_type)
            body_parts.append(f"{emoji} {msg.title}: {msg.message}")

        return AlertMessage(
            title=f"ECM Digest ({', '.join(summary_parts)})",
            message="\n".join(body_parts),
            notification_type=overall_type,
            source="ECM Digest",
            metadata={"message_count": len(messages), "counts": counts},
        )


# Method type registry
_method_registry: Dict[str, Type[AlertMethod]] = {}


def register_method(method_class: Type[AlertMethod]) -> Type[AlertMethod]:
    """Decorator to register an alert method type."""
    if not method_class.method_type:
        raise ValueError(f"Method class {method_class.__name__} must define method_type")

    _method_registry[method_class.method_type] = method_class
    logger.info("[ALERTS] Registered alert method type: %s", method_class.method_type)
    return method_class


def get_method_types() -> List[Dict[str, Any]]:
    """Get list of available method types with their metadata."""
    logger.debug("[ALERTS] Getting method types, registry has %s types: %s", len(_method_registry), list(_method_registry.keys()))
    return [
        {
            "type": cls.method_type,
            "display_name": cls.display_name,
            "required_fields": cls.required_config_fields,
            "optional_fields": cls.optional_config_fields,
        }
        for cls in _method_registry.values()
    ]


def register_alert_method_secrets(method_type: str, config: Any) -> None:
    """Register an alert method's credentials with the value-based log scrubber.

    Since GH #1026 the Discord webhook URL and Telegram bot token live only in
    ``alert_methods.config`` (not in settings, whose values are registered at
    load), so they are registered here, the way ``DispatcharrClient``
    registers the settings. Uses the backup artifact's credential key rules
    (``credential_sentinel.collect_credential_values``): webhook_url,
    bot_token, password, api_key, access_token and an ntfy topic. Identity
    values are deliberately left out: on a Discord row ``username`` is the
    display name, and scrubbing "ECM Alerts" would redact ordinary log text.
    An SMTP row sends with the shared SMTP settings, so the shared
    ``smtp_password`` is registered with it. Never raises.
    """
    try:
        from credential_sentinel import collect_credential_values
        from log_utils import register_sensitive_values

        secrets, _identities = collect_credential_values(
            {"method_type": method_type, "config": config if isinstance(config, dict) else {}}
        )
        values = set(secrets)
        if method_type == "smtp":
            from config import get_settings

            values.add(get_settings().smtp_password)
        register_sensitive_values(*values)
    except Exception as e:  # noqa: BLE001 - registration must never block loading a method
        logger.warning("[ALERTS] Could not register alert-method credentials with the log scrubber: %s", type(e).__name__)


def create_method(
    method_type: str,
    method_id: int,
    name: str,
    config: Dict[str, Any],
    *,
    register_secrets: bool = True,
) -> Optional[AlertMethod]:
    """Create an alert method instance from type and config.

    Every path that loads or tests a stored method builds it here, so this is
    where its credentials are registered with the log scrubber. The create and
    update routes pass ``register_secrets=False`` because they build the
    instance only to validate a config that may yet be refused, and register
    after the save succeeds (security review W-1): registration is permanent
    for the process, so a refused value must never reach it.
    """
    logger.debug("[ALERTS] Creating method instance: type=%s, id=%s, name=%s", method_type, method_id, name)
    if register_secrets:
        register_alert_method_secrets(method_type, config)
    method_class = _method_registry.get(method_type)
    if not method_class:
        logger.error("[ALERTS] Unknown alert method type: %s. Available types: %s", method_type, list(_method_registry.keys()))
        return None

    logger.debug("[ALERTS] Created method instance: %s (%s)", name, method_type)
    return method_class(method_id, name, config)


class AlertMethodManager:
    """
    Manages alert methods and sends notifications to them.

    Supports notification batching: alerts are buffered for a short window
    (default 30 seconds) and then sent as a single digest message.
    """

    def __init__(self, digest_window_seconds: int = DEFAULT_DIGEST_WINDOW_SECONDS):
        self._methods: Dict[int, AlertMethod] = {}
        self._digest_window = digest_window_seconds
        # Buffer: method_id -> list of (AlertMessage, method_model_snapshot)
        self._alert_buffer: Dict[int, List[AlertMessage]] = {}
        # method_id -> (method_type, config) as last loaded; see load_methods.
        self._identities: Dict[int, tuple] = {}
        self._flush_task: Optional[asyncio.Task] = None
        self._buffer_lock = asyncio.Lock()

    @staticmethod
    def _identity(method_type: str, config: Any) -> tuple:
        """What makes a loaded method the same destination across a reload."""
        return (method_type, json.dumps(config, sort_keys=True, default=str))

    def load_methods(self) -> None:
        """Load all enabled alert methods from database.

        Disabled rows are not loaded, but their credentials are still
        registered with the log scrubber (security review nit). Alerts already
        buffered for a row id survive the reload only when that id still holds
        the same destination: a restore can put a different row behind a
        reused id, and a queued alert must not flush to it.
        """
        from database import get_session
        from models import AlertMethod as AlertMethodModel

        logger.debug("[ALERTS] Loading alert methods from database")
        previous_identities = dict(getattr(self, "_identities", {}))
        session = get_session()
        try:
            all_rows = session.query(AlertMethodModel).all()
            methods = [row for row in all_rows if row.enabled]
            for row in all_rows:
                if not row.enabled:
                    try:
                        register_alert_method_secrets(
                            row.method_type, json.loads(row.config) if row.config else {},
                        )
                    except (json.JSONDecodeError, TypeError, ValueError):
                        # An unparseable disabled row holds no readable
                        # credential to register; loading carries on.
                        logger.debug(
                            "[ALERTS] Disabled alert method %s has an unreadable config; nothing to register",
                            row.id,
                        )
            logger.debug("[ALERTS] Found %s enabled methods in database", len(methods))

            self._methods.clear()
            self._identities = {}
            for method_model in methods:
                try:
                    config = json.loads(method_model.config) if method_model.config else {}
                    self._identities[method_model.id] = self._identity(method_model.method_type, config)
                    method = create_method(
                        method_model.method_type,
                        method_model.id,
                        method_model.name,
                        config
                    )
                    if method:
                        self._methods[method_model.id] = method
                        logger.debug("[ALERTS] Loaded alert method: %s (%s)", method_model.name, method_model.method_type)
                    else:
                        logger.warning("[ALERTS] Failed to create method instance for: %s (%s)", method_model.name, method_model.method_type)
                except Exception as e:
                    logger.error("[ALERTS] Error loading method %s: %s", method_model.name, redact_exception(e))

            logger.info("[ALERTS] Loaded %s alert methods", len(self._methods))
            stale = [
                method_id for method_id in self._alert_buffer
                if previous_identities.get(method_id) is None
                or self._identities.get(method_id) != previous_identities.get(method_id)
            ]
            for method_id in stale:
                dropped = self._alert_buffer.pop(method_id)
                logger.warning(
                    "[ALERTS] Dropped %d buffered alert(s) for alert method id %s: the row "
                    "behind that id changed or went away on reload",
                    len(dropped), method_id,
                )
        except Exception as e:
            logger.error("[ALERTS] Error loading alert methods: %s", redact_exception(e))
        finally:
            session.close()

    def reload_method(self, method_id: int) -> None:
        """Reload a specific method from database."""
        from database import get_session
        from models import AlertMethod as AlertMethodModel

        session = get_session()
        try:
            method_model = session.query(AlertMethodModel).filter(
                AlertMethodModel.id == method_id
            ).first()

            if not method_model or not method_model.enabled:
                # Remove from active methods
                self._methods.pop(method_id, None)
                return

            config = json.loads(method_model.config) if method_model.config else {}
            method = create_method(
                method_model.method_type,
                method_model.id,
                method_model.name,
                config
            )
            if method:
                self._methods[method_id] = method
                # An edit of the same row keeps its buffered alerts.
                if not hasattr(self, "_identities"):
                    self._identities = {}
                self._identities[method_id] = self._identity(method_model.method_type, config)
        finally:
            session.close()

    @staticmethod
    def _should_alert_for_source(
        alert_sources_json: Optional[str],
        alert_category: Optional[str],
        entity_id: Optional[int],
        failed_count: int = 0,
    ) -> bool:
        """
        Check if an alert should be sent based on granular source filtering.

        Args:
            alert_sources_json: JSON string with filter config (or None for "send all")
            alert_category: One of ALERT_CATEGORIES, e.g. "epg_refresh" or "emby"
            entity_id: Source ID (EPG source ID or M3U account ID)
            failed_count: For probe_failures, the number of failures

        Returns:
            True if alert should be sent, False otherwise
        """
        # If no alert_sources configured, send all (backwards compatible)
        if not alert_sources_json:
            return True

        # If no category specified, send the alert (general notification)
        if not alert_category:
            return True

        try:
            alert_sources = json.loads(alert_sources_json)
        except (json.JSONDecodeError, TypeError):
            # Invalid JSON, default to send all
            return True
        if not isinstance(alert_sources, dict):
            return True

        # A category with no section, or an unknown category, is sent.
        config = alert_sources.get(alert_category)
        if not isinstance(config, dict):
            return True
        if not config.get("enabled", True):
            return False

        if alert_category in ENTITY_FILTER_ALERT_CATEGORIES:
            filter_mode = config.get("filter_mode", "all")
            selected_ids = config.get(ENTITY_FILTER_ALERT_CATEGORIES[alert_category], [])

            if filter_mode == "only_selected":
                return entity_id in selected_ids if entity_id else False
            elif filter_mode == "all_except":
                return entity_id not in selected_ids if entity_id else True
            return True

        if alert_category == "probe_failures":
            min_failures = config.get("min_failures", 1)
            # Always send success notifications (probe complete with no failures);
            # only apply min_failures threshold to warning/error notifications
            if failed_count == 0:
                return True
            return failed_count >= min_failures

        # A plain on/off category that is enabled
        return True

    async def send_alert(
        self,
        title: str,
        message: str,
        notification_type: str = "info",
        source: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        alert_category: Optional[str] = None,
        entity_id: Optional[int] = None,
        channel_settings: Optional[Dict[str, bool]] = None,
    ) -> Dict[int, bool]:
        """
        Queue an alert to be sent to all applicable methods.

        Alerts are buffered and sent as a digest after the digest window expires.
        This prevents notification flooding when multiple events occur quickly.

        Args:
            title: Alert title
            message: Alert message
            notification_type: One of info, success, warning, error
            source: Source of the notification
            metadata: Additional metadata
            alert_category: Category for granular filtering, one of
                ALERT_CATEGORIES. None is filed under DEFAULT_ALERT_CATEGORY.
            entity_id: Source/account ID for filtering (EPG source ID or M3U account ID)
            channel_settings: Per-task channel settings keyed by send_to_<method>.
                             If None, all channels are allowed.

        Returns:
            Dict mapping method_id to queued status (True = queued successfully)
        """
        from database import get_session
        from models import AlertMethod as AlertMethodModel

        alert_category = alert_category or DEFAULT_ALERT_CATEGORY

        alert_message = AlertMessage(
            title=title,
            message=message,
            notification_type=notification_type,
            source=source,
            metadata=metadata,
            alert_category=alert_category,
        )

        results = {}
        session = get_session()

        # Extract failed_count from metadata for probe_failures (threshold in _should_alert_for_source).
        # Stream-probe task alerts also emit streams_failed for readability; honor either key.
        failed_count = 0
        if metadata:

            def _coerce_failure_count(key: str) -> int:
                if key not in metadata:
                    return 0
                raw = metadata.get(key)
                if raw is None:
                    return 0
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    return 0

            if "failed_count" in metadata:
                failed_count = _coerce_failure_count("failed_count")
            elif "streams_failed" in metadata:
                failed_count = _coerce_failure_count("streams_failed")

        # Map channel_settings keys to method_type values. A key missing from
        # channel_settings admits that type.
        channel_type_map = {
            "send_to_email": "smtp",
            "send_to_discord": "discord",
            "send_to_telegram": "telegram",
            "send_to_ntfy": "ntfy",
            "send_to_webhook": "webhook",
        }

        try:
            async with self._buffer_lock:
                for method_id, method in self._methods.items():
                    # Check if this method should receive this notification type
                    method_model = session.query(AlertMethodModel).filter(
                        AlertMethodModel.id == method_id
                    ).first()

                    if not method_model:
                        continue

                    # Check per-task channel settings (if provided)
                    if channel_settings is not None:
                        method_type = method_model.method_type
                        channel_enabled = True
                        for setting_key, type_value in channel_type_map.items():
                            if method_type == type_value:
                                channel_enabled = channel_settings.get(setting_key, True)
                                break

                        if not channel_enabled:
                            logger.debug("[ALERTS] Method %s skipped: channel disabled by task settings", method.name)
                            continue

                    # Check notification type filter
                    type_enabled = {
                        "info": method_model.notify_info,
                        "success": method_model.notify_success,
                        "warning": method_model.notify_warning,
                        "error": method_model.notify_error,
                    }.get(notification_type, False)

                    if not type_enabled:
                        logger.debug("[ALERTS] Method %s skipped: %s not enabled", method.name, notification_type)
                        continue

                    # Check granular source filtering. Isolated per destination
                    # (security review F1): stored filters that make the check
                    # raise skip THIS destination, never the ones after it.
                    try:
                        accepted = self._should_alert_for_source(
                            method_model.alert_sources,
                            alert_category,
                            entity_id,
                            failed_count,
                        )
                    except Exception as e:  # noqa: BLE001 - one bad row must not silence the rest
                        from log_utils import redact_log_diagnostic

                        logger.warning(
                            "[ALERTS] Method %s skipped: its alert category filters could not be "
                            "evaluated (%s: %s); fix them in its Edit dialog",
                            method.name, type(e).__name__, redact_log_diagnostic(str(e)),
                        )
                        continue
                    if not accepted:
                        logger.debug("[ALERTS] Method %s skipped: source filter (%s, entity_id=%s)", method.name, alert_category, entity_id)
                        continue

                    # Add to buffer instead of sending immediately
                    if method_id not in self._alert_buffer:
                        self._alert_buffer[method_id] = []
                    self._alert_buffer[method_id].append(alert_message)
                    results[method_id] = True
                    logger.debug("[ALERTS] Alert queued for %s: %s (buffer size: %s)", method.name, title, len(self._alert_buffer[method_id]))

                # Schedule flush if not already scheduled
                if self._alert_buffer and (self._flush_task is None or self._flush_task.done()):
                    self._flush_task = asyncio.create_task(self._schedule_flush())
                    logger.debug("[ALERTS] Scheduled digest flush in %ss", self._digest_window)

        finally:
            session.close()

        return results

    async def _schedule_flush(self) -> None:
        """Wait for digest window then flush the buffer."""
        try:
            await asyncio.sleep(self._digest_window)
            await self._flush_buffer()
        except asyncio.CancelledError:
            logger.debug("[ALERTS] Flush task cancelled")
        except Exception as e:
            logger.error("[ALERTS] Error in scheduled flush: %s", redact_exception(e))

    async def _flush_buffer(self) -> Dict[int, bool]:
        """Flush all buffered alerts as digests."""
        from database import get_session
        from models import AlertMethod as AlertMethodModel

        results = {}

        async with self._buffer_lock:
            if not self._alert_buffer:
                return results

            logger.info("[ALERTS] Flushing alert buffer: %s alerts for %s methods", sum(len(msgs) for msgs in self._alert_buffer.values()), len(self._alert_buffer))

            session = get_session()
            try:
                for method_id, messages in list(self._alert_buffer.items()):
                    if not messages:
                        continue

                    method = self._methods.get(method_id)
                    if not method:
                        logger.warning("[ALERTS] Method %s not found, skipping %s alerts", method_id, len(messages))
                        continue

                    method_model = session.query(AlertMethodModel).filter(
                        AlertMethodModel.id == method_id
                    ).first()

                    if not method_model:
                        continue

                    # Send digest
                    try:
                        success = await method.send_digest(messages)
                        results[method_id] = success

                        if success:
                            method_model.last_sent_at = datetime.utcnow()
                            session.commit()
                            logger.info("[ALERTS] Digest sent via %s: %s alerts", method.name, len(messages))
                        else:
                            logger.warning("[ALERTS] Failed to send digest via %s", method.name)

                    except Exception as e:
                        # Per-destination: the next method still sends. The
                        # text can echo a URL with a secret in it, so scrubbed.
                        from log_utils import redact_log_diagnostic

                        logger.error(
                            "[ALERTS] Error sending digest via %s: %s: %s",
                            method.name, type(e).__name__, redact_log_diagnostic(str(e)),
                        )
                        results[method_id] = False

                # Clear the buffer
                self._alert_buffer.clear()

            finally:
                session.close()

        return results

    async def flush_now(self) -> Dict[int, bool]:
        """Force immediate flush of the buffer (for testing or shutdown)."""
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
        return await self._flush_buffer()


def method_accepts(
    method_model,
    notification_type: str,
    alert_category: Optional[str],
    entity_ids: Optional[List[int]] = None,
) -> bool:
    """Whether an alert-method row's own filters accept an alert.

    Applies the same two per-destination checks as
    :meth:`AlertMethodManager.send_alert`: the row's severity toggle for
    ``notification_type``, then its ``alert_sources`` category filter. Used by
    senders that deliver outside the manager (the M3U digest), so they route
    by the operator's filters rather than by row order.

    ``entity_ids`` covers an item that spans several sources or accounts: it
    is accepted when the category filter accepts at least one of them. With
    none, the filter sees no entity, so an ``only_selected`` list refuses it.
    """
    type_enabled = {
        "info": method_model.notify_info,
        "success": method_model.notify_success,
        "warning": method_model.notify_warning,
        "error": method_model.notify_error,
    }.get(notification_type, False)
    if not type_enabled:
        return False
    category = alert_category or DEFAULT_ALERT_CATEGORY
    ids = list(entity_ids or [])
    if not ids:
        return AlertMethodManager._should_alert_for_source(method_model.alert_sources, category, None)
    return any(
        AlertMethodManager._should_alert_for_source(method_model.alert_sources, category, entity_id)
        for entity_id in ids
    )


# Global manager instance
_manager: Optional[AlertMethodManager] = None

# Upper bound on the shutdown flush: each method's send has its own 10 s
# timeout, so this only caps how long several slow destinations can hold
# shutdown.
SHUTDOWN_FLUSH_TIMEOUT_SECONDS = 20


async def flush_pending_alerts() -> None:
    """Deliver alerts still waiting in the digest window, at shutdown.

    Every destination is batched since GH #1026 (Discord and Telegram used to
    be sent immediately), so a restart inside the window would otherwise drop
    whatever was queued. A no-op when the manager was never created.
    """
    if _manager is None:
        return
    try:
        await asyncio.wait_for(_manager.flush_now(), timeout=SHUTDOWN_FLUSH_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("[ALERTS] Shutdown flush timed out after %ss; some alerts were not delivered", SHUTDOWN_FLUSH_TIMEOUT_SECONDS)


def get_alert_manager() -> AlertMethodManager:
    """Get the global alert method manager."""
    global _manager
    if _manager is None:
        logger.debug("[ALERTS] Initializing global AlertMethodManager")
        _manager = AlertMethodManager()
        _manager.load_methods()
        logger.debug("[ALERTS] AlertMethodManager initialized with %s methods", len(_manager._methods))
    return _manager


async def send_alert(
    title: str,
    message: str,
    notification_type: str = "info",
    source: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    alert_category: Optional[str] = None,
    entity_id: Optional[int] = None,
    channel_settings: Optional[Dict[str, bool]] = None,
) -> Dict[int, bool]:
    """Convenience function to send an alert via the global manager.

    Args:
        title: Alert title
        message: Alert message
        notification_type: One of info, success, warning, error
        source: Source of the notification
        metadata: Additional metadata
        alert_category: Category for granular filtering, one of ALERT_CATEGORIES
        entity_id: Source/account ID for filtering (EPG source ID or M3U account ID)
        channel_settings: Per-task channel settings keyed by send_to_<method>.
                         If None, all channels are allowed.
    """
    manager = get_alert_manager()
    return await manager.send_alert(
        title=title,
        message=message,
        notification_type=notification_type,
        source=source,
        metadata=metadata,
        alert_category=alert_category,
        entity_id=entity_id,
        channel_settings=channel_settings,
    )
