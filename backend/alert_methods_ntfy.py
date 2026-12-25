"""ntfy alert method using the HTTP publish API.

The server URL is operator-supplied, so it is held to the outbound address
policy the generic webhook URL is (bead tr6mh):

* **Save time.** :meth:`NtfyMethod.validate_config` runs the shared SSRF
  chokepoint, :func:`security.ssrf.validate_outbound_url`: the always-on
  denylist (IMDS, link-local, multicast) in every mode, the LAN band
  (RFC1918, loopback, IPv6 ULA) only under ``lan_friendly``, and every DNS
  record of a hostname. The DBAS restore runs the same check.
* **Send time.** Every publish goes through
  :class:`security.stream_outbound.SSRFPinnedTransport`, which resolves and
  validates again and connects to the validated IP, so a row written before
  the policy existed, restored from a full backup, or whose name was rebound
  never reaches a denied address. Redirects are never followed.
"""
import asyncio
import logging
import re
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

# The only outbound path here is the SSRF-pinned transport built by
# _transport(); httpx is imported to drive it.
import httpx  # ssrf-ok: every request goes through security.stream_outbound.SSRFPinnedTransport

from alert_methods import AlertMessage, AlertMethod, register_method
from security import ssrf
from security.stream_outbound import SSRFPinnedTransport

logger = logging.getLogger(__name__)

_TOPIC_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
_PRIORITIES = {"info": "3", "success": "3", "warning": "4", "error": "5"}
_API_MASK = "********"
_TIMEOUT_SECONDS = 10


def _transport() -> httpx.AsyncBaseTransport:
    """The SSRF-pinned transport every ntfy publish uses (patched in tests)."""
    return SSRFPinnedTransport(mode=ssrf.get_ssrf_mode())


@register_method
class NtfyMethod(AlertMethod):
    """Publish alerts to ntfy.sh or a self-hosted ntfy server."""

    method_type = "ntfy"
    display_name = "ntfy"
    required_config_fields = ["server_url", "topic"]
    optional_config_fields = {"access_token": ""}

    @classmethod
    def check_shape(cls, config: Any) -> tuple[bool, str]:
        """Every rule except the outbound address policy (no network)."""
        if not isinstance(config, dict):
            return False, "ntfy config must be an object"

        server_url = config.get("server_url")
        if not isinstance(server_url, str) or not server_url:
            return False, "server_url is required and must be an absolute HTTP(S) server URL"
        if any(char.isspace() for char in server_url) or "\\" in server_url:
            return False, "Invalid ntfy server URL"

        try:
            parsed = urlsplit(server_url)
            _ = parsed.port
            hostname = parsed.hostname
        except ValueError:
            return False, "Invalid ntfy server URL"
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            return False, "Invalid ntfy server URL"

        topic = config.get("topic")
        if not isinstance(topic, str) or not _TOPIC_RE.fullmatch(topic):
            return False, "topic must match ^[-_A-Za-z0-9]{1,64}$"

        if "access_token" in config:
            token = config["access_token"]
            if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
                return False, "access_token must be a non-empty string without line breaks"
            if token == _API_MASK:
                return False, "access_token cannot be the masked API value"
            if parsed.scheme != "https":
                return False, "access_token requires an HTTPS ntfy server URL"

        return True, ""

    @classmethod
    def validate_config(cls, config: Dict[str, Any]) -> tuple[bool, str]:
        """Shape rules, then the shared SSRF chokepoint (resolves DNS; blocking)."""
        ok, error = cls.check_shape(config)
        if not ok:
            return ok, error
        refusal = cls.destination_refusal(config)
        if refusal is None:
            return True, ""
        if isinstance(refusal, ssrf.DNSResolutionError):
            return False, "The ntfy server host could not be resolved; check the server URL"
        return False, ssrf.refusal_operator_text("The ntfy server URL", refusal)

    # The destination in a restore note (bead lbkez): "its server URL".
    destination_noun = "server"

    @classmethod
    def destination_refusal(cls, config: Dict[str, Any]) -> Optional[ssrf.SSRFError]:
        """The outbound policy's refusal of a shape-checked config, or None.

        Resolves DNS (blocking). The refusal's own message names the host and
        address, so it goes to the log only (bead 54kos); callers show
        :func:`security.ssrf.refusal_operator_text`.
        """
        try:
            ssrf.validate_outbound_url(config["server_url"], ssrf.get_ssrf_mode())
        except ssrf.SSRFError as exc:
            from stream_prober import log_safe_detail

            logger.info(
                "[ALERTS-NTFY] ntfy server refused by the outbound policy: %s",
                log_safe_detail(exc) or type(exc).__name__,
            )
            return exc
        return None

    async def send(self, message: AlertMessage) -> bool:
        # The shape only: the address policy runs inside the pinned transport,
        # against the address actually connected to, off the event loop's DNS.
        valid, _ = self.check_shape(self.config)
        if not valid:
            logger.error("[ALERTS-NTFY] Method %s has invalid configuration", self.name)
            return False

        if not isinstance(message.message, str) or not message.message:
            logger.error("[ALERTS-NTFY] Method %s cannot send an empty message", self.name)
            return False
        try:
            body = message.message.encode("utf-8")
        except UnicodeEncodeError:
            logger.error("[ALERTS-NTFY] Method %s message is not valid UTF-8", self.name)
            return False

        url = f"{self.config['server_url'].rstrip('/')}/{self.config['topic']}"
        headers = {
            "Title": message.title or "ECM Notification",
            "Priority": _PRIORITIES.get(message.notification_type, "3"),
        }
        token = self.config.get("access_token")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        async def _exchange() -> int:
            async with httpx.AsyncClient(
                transport=_transport(),
                follow_redirects=False,
                timeout=httpx.Timeout(_TIMEOUT_SECONDS),
            ) as client:
                # Streamed and never read: the upstream body is not needed
                # and is not logged.
                async with client.stream("POST", url, content=body, headers=headers) as response:
                    return response.status_code

        try:
            # One deadline over the whole publish: httpx.Timeout is per phase.
            status = await asyncio.wait_for(_exchange(), _TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.error("[ALERTS-NTFY] Method %s timed out", self.name)
            return False
        except ssrf.SSRFError:
            logger.error(
                "[ALERTS-NTFY] Method %s: server refused by the outbound address policy",
                self.name,
            )
            return False
        except httpx.TimeoutException:
            logger.error("[ALERTS-NTFY] Method %s timed out", self.name)
            return False
        except httpx.HTTPError:
            logger.error("[ALERTS-NTFY] Method %s could not connect", self.name)
            return False
        except Exception:
            # Do not log exception text: header-construction failures can echo
            # the bearer value supplied by the operator.
            logger.error("[ALERTS-NTFY] Method %s failed unexpectedly", self.name)
            return False

        if status == 200:
            logger.debug("[ALERTS-NTFY] Message sent successfully via %s", self.name)
            return True
        logger.warning(
            "[ALERTS-NTFY] Method %s failed with HTTP status %s",
            self.name,
            status,
        )
        return False

    async def test_connection(self) -> tuple[bool, str]:
        test_message = AlertMessage(
            title="Connection Test",
            message=(
                "This is a test notification from Enhanced Channel Manager. "
                "If you see this, your ntfy target is configured correctly!"
            ),
            notification_type="info",
            source="ECM Alert Test",
        )
        if await self.send(test_message):
            return True, "Test notification sent successfully"
        return (
            False,
            "Failed to send test notification; check the server URL, topic, token, and server availability",
        )
