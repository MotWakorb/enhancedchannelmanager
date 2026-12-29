"""Generic JSON webhook alert method (GH #1026 part 2, bead ``8hatb``).

POSTs one documented, versioned JSON document per alert to an operator-chosen
URL, so ECM alerts can feed Home Assistant, n8n, Gotify and similar tools. The
contract is ``ecm.alert.v1``: the JSON schema is
``docs/schemas/ecm.alert.v1.json`` and the operator guide is
``docs/user_guide/notifications/generic-webhook.md``. Evolution is additive
only: a new field may appear in v1, so receivers must ignore keys they do not
know; removing or retyping a field needs ``ecm.alert.v2``.

Security posture (the URL is operator-supplied, so it is an SSRF primitive):

* **Save time.** :meth:`WebhookMethod.validate_config` runs the shared SSRF
  chokepoint, :func:`security.ssrf.validate_outbound_url`: http/https only,
  the always-on denylist (IMDS, link-local, multicast), the
  LAN-friendly / public-only band (IPv6 ULA included, bead m1s9w), and every
  DNS record of a hostname.
* **Send time.** Every POST goes through
  :class:`security.stream_outbound.SSRFPinnedTransport`, which resolves and
  validates again and connects to the validated IP (DNS rebinding), with the
  hostname kept for SNI and ``Host``. Redirects are never followed: a 3xx is a
  failed delivery.
* **Secrets.** The URL is stored as ``webhook_url`` so it joins the existing
  alert-method credential vocabulary
  (``credential_sentinel.ALERT_METHOD_CREDENTIAL_KEYS``): masked in API reads,
  redacted in backups, merged back on restore and registered with the log
  scrubber exactly as a Discord webhook URL is. Every custom header VALUE is a
  secret too; the per-type handling for ``headers`` lives beside the Discord /
  ntfy rules in ``models.AlertMethod.to_dict``,
  ``credential_sentinel.collect_credential_values``,
  ``routers.alert_methods._preserve_stored_secrets``,
  ``routers.backup._scrub_alert_method_config`` /
  ``_merge_alert_method_creds_after_restore`` and
  ``dbas.importers.alert_methods``.
* Logs never carry the URL or a header. Failures are kept as fixed text
  (:func:`log_utils.stored_exception_text`) on :attr:`WebhookMethod.last_error`.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

# The only outbound path here is the SSRF-pinned transport built by
# _transport(); httpx is imported to drive it.
import httpx  # ssrf-ok: every request goes through security.stream_outbound.SSRFPinnedTransport

# Known import cycle, kept on purpose. A method module registers itself with
# alert_methods, so it imports alert_methods. The way back starts and ends in
# function-level imports: alert_methods -> database -> tasks (the heal's
# register_task import) -> tasks.m3u_refresh -> tasks.m3u_digest -> this
# module. Breaking it means reshaping the database/tasks hub that most of the
# backend's one large cycle runs through, out of proportion to a CodeQL note.
from alert_methods import (
    AlertMessage,
    AlertMethod,
    DEFAULT_ALERT_CATEGORY,
    register_method,
    truncate_text,
)
from credential_sentinel import CREDENTIAL_SECRET_KEYS, REDACTION_SENTINEL
from log_utils import redact_exception_text, redact_stored_credentials, stored_exception_text
from safe_detail import log_safe_detail
from security import ssrf
from security.stream_outbound import SSRFPinnedTransport

logger = logging.getLogger(__name__)

SCHEMA_ID = "ecm.alert.v1"

# The mask GET /api/alert-methods substitutes for a secret; an edit form sends
# it back for a value the operator did not retype.
MASKED_VALUE = "********"

DEFAULT_TIMEOUT_SECONDS = 10
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 30
MAX_URL_LENGTH = 2048
MAX_HEADERS = 10
MAX_HEADER_VALUE_LENGTH = 1024
# Bytes of a response body read before the connection is dropped. The body is
# never logged; reading a little lets keep-alive receivers finish cleanly.
# ECM consumes at most this many bytes (aiter_raw hands them over in exact
# chunks of this size). The transport underneath may already have received
# up to one network read more (httpcore reads 64 KiB at a time), which is
# bounded and discarded unread.
MAX_RESPONSE_BYTES = 4096
# Characters of one text field (title, message, source, entity id, a metadata
# string) in the document, cut AFTER the credential scrub: a cut credential is
# no longer recognisable to the scrubber.
MAX_TEXT_LENGTH = 4096
# Integers wider than this are published as null: ``str()`` of an integer
# over 4300 digits (about 14,280 bits) raises, and no JSON receiver keeps
# that precision anyway.
_MAX_INT_BITS = 14_000
# Events nested in one digest delivery; the rest are counted, not sent.
MAX_DIGEST_EVENTS = 50
_MAX_DETAIL_DEPTH = 8

SEVERITIES = ("info", "success", "warning", "error")

_CONFIG_KEYS = frozenset({"webhook_url", "headers", "timeout_seconds"})
# RFC 9110 token characters.
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")
# Visible ASCII, space and tab: no CR, LF or NUL (header injection).
_HEADER_VALUE_RE = re.compile(r"[\t\x20-\x7e]{1,%d}" % MAX_HEADER_VALUE_LENGTH)
# Framing and routing headers ECM sets itself, or that would let a header
# rewrite where or how the request goes.
FORBIDDEN_HEADER_NAMES = frozenset({
    "host", "content-length", "content-type", "transfer-encoding", "connection",
    "keep-alive", "te", "trailer", "upgrade", "expect", "proxy-authorization",
    "proxy-connection",
    # Proxy-forwarding headers: a webhook aimed at ECM itself (LAN mode allows
    # 127.0.0.1) could otherwise claim a client address or scheme that
    # uvicorn trusts under FORWARDED_ALLOW_IPS.
    "forwarded", "x-real-ip",
})
# Name prefixes refused for the same reason (X-Forwarded-For, -Proto, -Host...).
FORBIDDEN_HEADER_PREFIXES = ("x-forwarded-",)


def _text(value: Any) -> str:
    """A text field of the document: scrubbed, then cut to MAX_TEXT_LENGTH."""
    return truncate_text(redact_stored_credentials(value), MAX_TEXT_LENGTH)


# ---------------------------------------------------------------------------
# Payload contract
# ---------------------------------------------------------------------------
def _ecm_version() -> str:
    try:
        from services.version_check import current_version

        return current_version()
    except Exception:  # noqa: BLE001 - a version lookup must never block an alert
        return "unknown"


def _json_safe(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DETAIL_DEPTH:
        return REDACTION_SENTINEL
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if value.bit_length() <= _MAX_INT_BITS else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name.lower() in CREDENTIAL_SECRET_KEYS and item not in (None, ""):
                out[name] = REDACTION_SENTINEL
            else:
                out[name] = _json_safe(item, depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item, depth + 1) for item in value]
    # datetime, Decimal, enums and the rest: their text, scrubbed.
    return _text(str(value))


def redact_details(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """An alert's metadata as a JSON-safe object with credentials removed.

    Credential-named keys (``credential_sentinel.CREDENTIAL_SECRET_KEYS``)
    carry the redaction sentinel; every string goes through
    :func:`log_utils.redact_stored_credentials`, the helper ECM uses for the
    notification and journal text it stores (URL userinfo, credential query
    values, Xtream Codes path pairs and registered secrets). Non-finite floats
    become null so the body is strict JSON.
    """
    if not isinstance(metadata, dict):
        return {}
    return _json_safe(metadata)


Subject = Tuple[Optional[str], Optional[str]]

# The metadata keys that name the ONE item an alert is about, per category, as
# the producers really send them: routers/epg.py (``source_id`` /
# ``source_name``) and routers/m3u.py (``account_id`` / ``account_name``).
_CATEGORY_SUBJECT_KEYS: Dict[str, Tuple[str, str]] = {
    "epg_refresh": ("source_id", "source_name"),
    "m3u_refresh": ("account_id", "account_name"),
}
# task_engine._notify_task_result puts these on every scheduled-task result,
# whatever category the task files under (task_results, probe_failures,
# channel_pipeline, dbas_backup): the item is the task.
_TASK_SUBJECT_KEYS: Tuple[str, str] = ("task_id", "task_name")


def _subject_id(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value.bit_length() <= _MAX_INT_BITS else None
    if isinstance(value, str) and value.strip():
        return _text(value)
    return None


def _subject_name(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        # Names can hold a URL with credentials in it (an M3U account named
        # after its playlist URL): the same scrubbing as every metadata string.
        return _text(value)
    return None


def derive_subject(category: Optional[str], metadata: Any) -> Subject:
    """``(source, entity_id)``: the name and id of the single item an alert is about.

    Read only from keys the producers actually set (``_CATEGORY_SUBJECT_KEYS``
    for the alert's own category, then the scheduled-task pair). Nothing is
    invented: an alert about several items (a manual stream probe), an
    unmapped category, or a missing, empty or non-scalar value gives ``None``.
    The id is published as a string; the name goes through
    :func:`log_utils.redact_stored_credentials`, the helper that scrubs the
    copy kept in ``metadata``. Both values also stay in ``metadata``.
    """
    if not isinstance(metadata, dict):
        return None, None
    candidates = []
    if category in _CATEGORY_SUBJECT_KEYS:
        candidates.append(_CATEGORY_SUBJECT_KEYS[category])
    candidates.append(_TASK_SUBJECT_KEYS)
    for id_key, name_key in candidates:
        entity_id = _subject_id(metadata.get(id_key))
        source = _subject_name(metadata.get(name_key))
        if entity_id is not None or source is not None:
            return source, entity_id
    return None, None


def _severity(value: Any) -> str:
    return value if value in SEVERITIES else "info"


def _category(message: AlertMessage) -> str:
    return getattr(message, "alert_category", None) or DEFAULT_ALERT_CATEGORY


def _iso_utc(moment: datetime) -> str:
    return moment.replace(microsecond=0, tzinfo=None).isoformat() + "Z"


def build_payload(
    message: AlertMessage,
    *,
    event_id: Optional[str] = None,
    timestamp: Optional[datetime] = None,
    version: Optional[str] = None,
    category: Optional[str] = None,
    subject: Optional[Subject] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The ``ecm.alert.v1`` document for one alert.

    ``category`` is the alert's category key (``alert_methods.ALERT_CATEGORIES``;
    ``other`` when uncategorised), or ``digest`` / ``test`` / ``m3u_digest``
    (the M3U change digest, ``tasks.m3u_digest``). ``subject`` is
    ``(source, entity_id)``, derived by :func:`derive_subject` unless the
    caller supplies it, as the digests do. ``metadata`` is the redacted alert
    metadata unless a caller supplies its own (already redacted) object.
    """
    category = category or _category(message)
    source, entity_id = subject if subject is not None else derive_subject(category, message.metadata)
    return {
        "schema_version": SCHEMA_ID,
        "event_id": event_id or str(uuid.uuid4()),
        "timestamp": _iso_utc(timestamp or datetime.utcnow()),
        "severity": _severity(message.notification_type),
        "category": category,
        "source": source,
        "entity_id": entity_id,
        # AlertMessage scrubbed these already; _text cuts them to
        # MAX_TEXT_LENGTH (its scrub again is idempotent).
        "title": _text(message.title) if message.title else "",
        "message": _text(message.message) if message.message else "",
        "metadata": metadata if metadata is not None else redact_details(message.metadata),
        "ecm_version": version or _ecm_version(),
    }


def _digest_event(message: AlertMessage) -> Dict[str, Any]:
    """One alert nested in a digest: the per-alert fields of the top level."""
    category = _category(message)
    source, entity_id = derive_subject(category, message.metadata)
    return {
        "severity": _severity(message.notification_type),
        "category": category,
        "source": source,
        "entity_id": entity_id,
        # AlertMessage scrubbed these already; _text cuts them to
        # MAX_TEXT_LENGTH (its scrub again is idempotent).
        "title": _text(message.title) if message.title else "",
        "message": _text(message.message) if message.message else "",
        "metadata": redact_details(message.metadata),
    }


def _shared_subject(messages: List[AlertMessage]) -> Subject:
    """The digest's subject: set only when every alert is about the same item.

    "Same item" is the same category, name and id, so EPG source 3 and M3U
    account 3 never count as one. Every alert counts, including those past
    ``MAX_DIGEST_EVENTS``.
    """
    keys = {
        (_category(msg),) + derive_subject(_category(msg), msg.metadata)
        for msg in messages
    }
    if len(keys) != 1:
        return None, None
    _category_key, source, entity_id = next(iter(keys))
    return source, entity_id


def _transport() -> httpx.AsyncBaseTransport:
    """The SSRF-pinned transport every webhook POST uses (patched in tests)."""
    return SSRFPinnedTransport(mode=ssrf.get_ssrf_mode())


# ---------------------------------------------------------------------------
# The method
# ---------------------------------------------------------------------------
def _check_url(url: Any) -> Tuple[bool, str]:
    if not isinstance(url, str) or not url:
        return False, "webhook_url is required"
    if url in (MASKED_VALUE, REDACTION_SENTINEL):
        return False, "webhook_url still holds the masked placeholder; enter the URL again"
    if len(url) > MAX_URL_LENGTH:
        return False, f"webhook_url must be at most {MAX_URL_LENGTH} characters"
    if any(char.isspace() for char in url) or "\\" in url:
        return False, "Invalid webhook URL"
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return False, "Invalid webhook URL"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False, "Invalid webhook URL: use an absolute http:// or https:// URL"
    if parts.username is not None or parts.password is not None:
        return False, "Invalid webhook URL: put credentials in a header, not in the URL"
    if parts.fragment:
        return False, "Invalid webhook URL: a #fragment is not sent to the server"
    return True, ""


def _check_headers(headers: Any, scheme: str) -> Tuple[bool, str]:
    if headers is None:
        return True, ""
    if not isinstance(headers, dict):
        return False, "headers must be an object of header name to value"
    if len(headers) > MAX_HEADERS:
        return False, f"Use at most {MAX_HEADERS} custom headers"
    seen = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME_RE.fullmatch(name):
            return False, "Invalid header name: use letters, digits and - (for example X-Api-Key)"
        lowered = name.lower()
        if lowered in seen:
            return False, f"Header {name} is set more than once"
        seen.add(lowered)
        if lowered in FORBIDDEN_HEADER_NAMES or lowered.startswith(FORBIDDEN_HEADER_PREFIXES):
            return False, f"Header {name} cannot be set on a webhook; ECM sets it itself"
        if value in (MASKED_VALUE, REDACTION_SENTINEL):
            return False, (
                f"Header {name} still holds the masked placeholder; type its value again "
                "(saved header values are kept only while the URL is unchanged)"
            )
        if not isinstance(value, str) or not _HEADER_VALUE_RE.fullmatch(value):
            return False, (
                f"Invalid header value for {name}: 1-{MAX_HEADER_VALUE_LENGTH} printable "
                "ASCII characters, no line breaks"
            )
    if headers and scheme != "https":
        return False, "Custom headers require an https:// webhook URL"
    return True, ""


@register_method
class WebhookMethod(AlertMethod):
    """POST the ``ecm.alert.v1`` JSON contract to an operator's URL."""

    method_type = "webhook"
    display_name = "Generic webhook (JSON)"
    required_config_fields = ["webhook_url"]
    optional_config_fields = {"headers": {}, "timeout_seconds": DEFAULT_TIMEOUT_SECONDS}

    def __init__(self, method_id: int, name: str, config: Dict[str, Any]):
        super().__init__(method_id, name, config)
        #: Operator-safe text of the last failed delivery, or None.
        self.last_error: Optional[str] = None

    @classmethod
    def check_shape(cls, config: Any) -> Tuple[bool, str]:
        """Every rule except the SSRF / DNS check (no network)."""
        if not isinstance(config, dict):
            return False, "webhook config must be an object"
        unknown = sorted(str(key) for key in config if key not in _CONFIG_KEYS)
        if unknown:
            return False, f"Unknown webhook config key(s): {', '.join(unknown)}"
        ok, error = _check_url(config.get("webhook_url"))
        if not ok:
            return ok, error
        ok, error = _check_headers(config.get("headers"), urlsplit(config["webhook_url"]).scheme)
        if not ok:
            return ok, error
        if "timeout_seconds" in config:
            timeout = config["timeout_seconds"]
            if (
                not isinstance(timeout, int) or isinstance(timeout, bool)
                or not MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS
            ):
                return False, (
                    f"timeout_seconds must be a whole number from {MIN_TIMEOUT_SECONDS} "
                    f"to {MAX_TIMEOUT_SECONDS}"
                )
        return True, ""

    @classmethod
    def validate_config(cls, config: Dict[str, Any]) -> Tuple[bool, str]:
        """Shape rules, then the shared SSRF chokepoint (resolves DNS; blocking)."""
        ok, error = cls.check_shape(config)
        if not ok:
            return ok, error
        refusal = cls.destination_refusal(config)
        if refusal is None:
            return True, ""
        if isinstance(refusal, ssrf.DNSResolutionError):
            return False, "The webhook host could not be resolved; check the URL"
        return False, ssrf.refusal_operator_text("The webhook URL", refusal)

    # The destination in a restore note (bead lbkez): "its webhook URL".
    destination_noun = "webhook"

    @classmethod
    def destination_refusal(cls, config: Dict[str, Any]) -> Optional[ssrf.SSRFError]:
        """The outbound policy's refusal of a shape-checked config, or None.

        Resolves DNS (blocking). The refusal's own message names the host and
        address, so it goes to the log only (bead 54kos); callers show
        :func:`security.ssrf.refusal_operator_text`.
        """
        try:
            ssrf.validate_outbound_url(config["webhook_url"], ssrf.get_ssrf_mode())
        except ssrf.SSRFError as exc:
            logger.info(
                "[ALERTS-WEBHOOK] Webhook destination refused by the outbound policy: %s",
                log_safe_detail(exc) or type(exc).__name__,
            )
            return exc
        return None

    def _headers(self) -> Dict[str, str]:
        headers = dict(self.config.get("headers") or {})
        headers["Content-Type"] = "application/json"
        # Header names are case-insensitive: an operator's ``user-agent``
        # replaces ECM's, rather than both being sent.
        if not any(str(name).lower() == "user-agent" for name in headers):
            headers["User-Agent"] = f"EnhancedChannelManager/{_ecm_version()} (ecm.alert.v1)"
        return headers

    async def _post(self, payload: Dict[str, Any]) -> bool:
        self.last_error = None
        ok, error = self.check_shape(self.config)
        if not ok:
            self.last_error = f"Invalid webhook configuration: {error}"
            logger.error("[ALERTS-WEBHOOK] Webhook method %s has an invalid configuration", self.name)
            return False
        timeout = self.config.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)

        async def _exchange() -> int:
            async with httpx.AsyncClient(
                transport=_transport(), follow_redirects=False, timeout=httpx.Timeout(timeout),
            ) as client:
                async with client.stream(
                    "POST", self.config["webhook_url"], json=payload, headers=self._headers(),
                ) as response:
                    # Raw (undecoded) bytes, so a compressed body cannot
                    # inflate past the cap, in chunks of exactly the cap, so
                    # the read stops after the first one (see
                    # MAX_RESPONSE_BYTES). A body already held in memory (a
                    # transport that pre-read it) needs no read at all.
                    read = 0
                    if not response.is_stream_consumed:
                        async for chunk in response.aiter_raw(chunk_size=MAX_RESPONSE_BYTES):
                            read += len(chunk)
                            if read >= MAX_RESPONSE_BYTES:
                                break
                    return response.status_code

        try:
            # ONE deadline over the whole delivery (security review W-2):
            # httpx.Timeout is per phase, so a receiver dripping a byte at a
            # time never trips it, and deliveries run one after another under
            # the manager's buffer lock, so one such receiver stalled every
            # destination.
            status = await asyncio.wait_for(_exchange(), timeout)
        except asyncio.TimeoutError:
            self.last_error = f"The webhook did not finish within {timeout} seconds"
            logger.warning(
                "[ALERTS-WEBHOOK] Webhook method %s: delivery exceeded its %ss deadline",
                self.name, timeout,
            )
            return False
        except ssrf.SSRFError as exc:
            self.last_error = (
                "The webhook destination is refused by the outbound address policy "
                "(see the server log)"
            )
            logger.error(
                "[ALERTS-WEBHOOK] Webhook method %s: destination refused by the SSRF guard: %s",
                self.name, redact_exception_text(exc),
            )
            return False
        except Exception as exc:  # noqa: BLE001 - one destination must not break the flush
            self.last_error = stored_exception_text(exc)
            logger.error(
                "[ALERTS-WEBHOOK] Webhook method %s: delivery failed: %s: %s",
                self.name, type(exc).__name__, redact_exception_text(exc),
            )
            return False

        if 200 <= status < 300:
            logger.debug("[ALERTS-WEBHOOK] Delivered via %s (HTTP %s)", self.name, status)
            return True
        if 300 <= status < 400:
            self.last_error = f"The webhook answered with a redirect (HTTP {status}); redirects are not followed"
        else:
            self.last_error = f"The webhook answered HTTP {status}"
        logger.warning("[ALERTS-WEBHOOK] Webhook method %s: HTTP %s", self.name, status)
        return False

    async def send(self, message: AlertMessage) -> bool:
        return await self._post(build_payload(message))

    async def deliver(self, payload: Dict[str, Any]) -> bool:
        """POST a caller-built ``ecm.alert.v1`` document (the M3U digest).

        The same path as :meth:`send`: shape check, SSRF-pinned transport, no
        redirects, one deadline. The caller builds ``payload`` with
        :func:`build_payload` and :func:`redact_details`.
        """
        return await self._post(payload)

    async def send_digest(self, messages: List[AlertMessage]) -> bool:
        """One delivery for the digest window: a ``digest`` event nesting each alert."""
        if not messages:
            return True
        if len(messages) == 1:
            return await self.send(messages[0])
        summary = self._build_digest(messages)
        metadata = {
            "message_count": len(messages),
            "counts": summary.metadata.get("counts", {}),
            "events": [_digest_event(msg) for msg in messages[:MAX_DIGEST_EVENTS]],
            "events_omitted": max(len(messages) - MAX_DIGEST_EVENTS, 0),
        }
        return await self._post(build_payload(
            summary, category="digest", subject=_shared_subject(messages), metadata=metadata,
        ))

    async def test_connection(self) -> Tuple[bool, str]:
        test_message = AlertMessage(
            title="Connection Test",
            message=(
                "This is a test alert from Enhanced Channel Manager. If your receiver "
                "got it, this webhook is configured correctly."
            ),
            notification_type="info",
            source="ECM Alert Test",
            alert_category="test",
        )
        if await self._post(build_payload(test_message, category="test")):
            return True, "Test alert delivered"
        return False, f"Test failed: {self.last_error or 'unknown error'}"
