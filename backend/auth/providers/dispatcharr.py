"""
Dispatcharr authentication provider.

Authenticates users against a Dispatcharr instance using its JWT token API.
"""
import logging
from dataclasses import dataclass
from typing import Optional

import httpx  # ssrf-ok: every request goes through security.stream_outbound.SSRFPinnedTransport

from config import get_settings
from log_utils import redact_exception_text
from security.ssrf import SSRFError, outbound_refusal_message
from security.stream_outbound import SSRFPinnedTransport


logger = logging.getLogger(__name__)


@dataclass
class DispatcharrAuthResult:
    """Result of Dispatcharr authentication."""
    user_id: str  # External user identifier
    username: str
    email: Optional[str] = None
    display_name: Optional[str] = None


class DispatcharrAuthError(Exception):
    """Base exception for Dispatcharr auth errors."""
    pass


class DispatcharrConnectionError(DispatcharrAuthError):
    """Connection to Dispatcharr failed."""
    pass


class DispatcharrAuthenticationError(DispatcharrAuthError):
    """Authentication with Dispatcharr failed."""
    pass


class DispatcharrUserLookupError(DispatcharrConnectionError):
    """The password was accepted but Dispatcharr did not say whose it is (bead mzsi9).

    ``GET /api/accounts/users/me/`` failed or answered with something that is
    not a user record. The login fails: ECM finds the local account by the
    Dispatcharr user id, and without one it has no account it may sign in.
    A subclass of :class:`DispatcharrConnectionError`, so every caller that
    maps a connection failure (503) maps this one too.
    """
    pass


class DispatcharrRateLimitError(DispatcharrAuthError):
    """Dispatcharr rate-limited the login (HTTP 429).

    Dispatcharr 0.23.0+ limits login attempts to 3/minute per IP across both
    /api/accounts/token/ and /api/accounts/auth/login/ (shared throttle scope).
    Because ECM proxies logins through its own container IP, this bucket is
    shared by every ECM user.
    """
    pass


class DispatcharrNetworkPolicyError(DispatcharrAuthError):
    """Dispatcharr denied the request by network policy (HTTP 403).

    Dispatcharr's token and token-refresh endpoints gate on
    network_access_allowed(request, "UI"). If ECM's container IP is not in
    Dispatcharr's UI allow-list, logins are rejected before credentials are
    evaluated.
    """
    pass


class DispatcharrClient:
    """
    Client for authenticating users against Dispatcharr.

    Uses Dispatcharr's JWT token endpoint to validate credentials.
    """

    def __init__(self, base_url: Optional[str] = None):
        """
        Initialize Dispatcharr auth client.

        Args:
            base_url: Dispatcharr instance URL. If not provided, uses settings.
        """
        if base_url:
            self._base_url = base_url.rstrip("/")
        else:
            settings = get_settings()
            if not settings.url:
                raise DispatcharrConnectionError(
                    "Dispatcharr URL not configured. Please set the Dispatcharr URL in Settings."
                )
            self._base_url = settings.url.rstrip("/")

        # Bead 8mpbh: the user's password goes to this address, and the name
        # can resolve differently from when it was saved (DNS rebinding), so
        # every request resolves once under the live outbound mode and
        # connects to the checked address.
        self._client = httpx.AsyncClient(timeout=30.0, transport=SSRFPinnedTransport())

    async def close(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()

    async def __aenter__(self) -> "DispatcharrClient":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    async def authenticate(self, username: str, password: str) -> DispatcharrAuthResult:
        """
        Authenticate a user against Dispatcharr.

        Args:
            username: Dispatcharr username
            password: Dispatcharr password

        Returns:
            DispatcharrAuthResult with user information

        Raises:
            DispatcharrAuthenticationError: Invalid credentials
            DispatcharrConnectionError: Connection failed
            TimeoutError: Request timed out
        """
        logger.info("[AUTH-DISPATCHARR] Authenticating user '%s' against Dispatcharr at %s", username, self._base_url)

        try:
            # Authenticate to get JWT token
            response = await self._client.post(
                f"{self._base_url}/api/accounts/token/",
                json={
                    "username": username,
                    "password": password,
                },
            )

            if response.status_code == 401:
                logger.warning("[AUTH-DISPATCHARR] Dispatcharr auth failed for user '%s': Invalid credentials", username)
                raise DispatcharrAuthenticationError("Invalid username or password")

            if response.status_code == 429:
                logger.warning(
                    "[AUTH-DISPATCHARR] Dispatcharr rate-limited login for user '%s' (HTTP 429). "
                    "Dispatcharr 0.23.0+ allows 3 logins/minute per IP, shared across all ECM users.",
                    username,
                )
                raise DispatcharrRateLimitError(
                    "Dispatcharr is rate-limiting login attempts (3/minute). Please wait a minute and try again."
                )

            if response.status_code == 403:
                logger.error(
                    "[AUTH-DISPATCHARR] Dispatcharr denied login for user '%s' by network policy (HTTP 403). "
                    "Check Dispatcharr's UI network allow-list — it must include this ECM server's IP.",
                    username,
                )
                raise DispatcharrNetworkPolicyError(
                    "Dispatcharr rejected this server by network policy. Ask your Dispatcharr admin to allow this ECM server in the UI access list."
                )

            if response.status_code != 200:
                logger.error("[AUTH-DISPATCHARR] Dispatcharr auth failed: HTTP %s", response.status_code)
                raise DispatcharrAuthenticationError(
                    f"Authentication failed with status {response.status_code}"
                )

            data = response.json()
            access_token = data.get("access")

            if not access_token:
                logger.error("[AUTH-DISPATCHARR] Dispatcharr response missing access token")
                raise DispatcharrAuthenticationError("Invalid response from Dispatcharr")

            # Bead mzsi9: who the token belongs to. Required: any failure here
            # fails the login (see _get_user_info).
            user_info = await self._get_user_info(access_token)

            logger.info("[AUTH-DISPATCHARR] Successfully authenticated user '%s' via Dispatcharr", username)

            return DispatcharrAuthResult(
                user_id=user_info["id"],
                username=user_info["username"],
                email=user_info.get("email"),
                display_name=user_info.get("display_name") or user_info.get("first_name"),
            )

        except SSRFError as e:
            logger.warning(
                "[AUTH-DISPATCHARR] Login request refused before connecting: %s",
                redact_exception_text(e),
            )
            raise DispatcharrConnectionError(outbound_refusal_message("Dispatcharr", e)) from e

        except httpx.TimeoutException:
            logger.error("[AUTH-DISPATCHARR] Dispatcharr connection timed out: %s", self._base_url)
            raise TimeoutError("Connection to Dispatcharr timed out")

        except httpx.ConnectError as e:
            logger.error("[AUTH-DISPATCHARR] Cannot connect to Dispatcharr: %s", e)
            raise DispatcharrConnectionError(f"Cannot connect to Dispatcharr: {e}")

        except (
            DispatcharrAuthenticationError,
            DispatcharrConnectionError,
            DispatcharrRateLimitError,
            DispatcharrNetworkPolicyError,
            TimeoutError,
        ):
            raise

        except Exception as e:
            logger.exception("[AUTH-DISPATCHARR] Unexpected error during Dispatcharr auth: %s", e)
            raise DispatcharrAuthError(f"Authentication error: {e}")

    async def _get_user_info(self, access_token: str) -> dict:
        """The Dispatcharr user ``access_token`` belongs to, or raise.

        ``GET /api/accounts/users/me/``, the users viewset's ``me`` action,
        which Dispatcharr has served since v0.6.0 (ECM's floor is 0.23.0).
        ECM finds the local account by the ``id`` this returns, so there is
        no fallback (bead mzsi9). The one this replaced came with the first
        auth module (2b9e67502) for "some Dispatcharr versions" and pointed at
        ``/api/accounts/me/``, which is no Dispatcharr API route; it read any
        failure as ``external_id = "dispatcharr:<typed username>"``. A miss
        an attacker can cause (an outbound refusal between the two requests)
        then signed the caller in as that account, or created one.

        An outbound refusal, timeout or connection error propagates to
        :meth:`authenticate`, which reports it as it reports one on the token
        POST. A 401 or 403 is :class:`DispatcharrAuthenticationError`. Any other
        status, and a body that is not a user record with a non-empty ``id``
        (text or a whole number) and ``username``, is
        :class:`DispatcharrUserLookupError`.
        """
        response = await self._client.get(
            f"{self._base_url}/api/accounts/users/me/",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if response.status_code in (401, 403):
            logger.warning(
                "[AUTH-DISPATCHARR] Dispatcharr refused the user lookup with the token it issued (HTTP %s)",
                response.status_code,
            )
            raise DispatcharrAuthenticationError("Dispatcharr did not accept the session it issued")
        if response.status_code != 200:
            logger.error(
                "[AUTH-DISPATCHARR] Dispatcharr user lookup failed: HTTP %s", response.status_code,
            )
            raise DispatcharrUserLookupError(
                f"Dispatcharr user lookup failed with status {response.status_code}"
            )
        try:
            user_data = response.json()
        except ValueError:
            user_data = None
        user_id = user_data.get("id") if isinstance(user_data, dict) else None
        user_name = user_data.get("username") if isinstance(user_data, dict) else None
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, (int, str))
            or str(user_id).strip() == ""
            or not isinstance(user_name, str)
            or not user_name.strip()
        ):
            logger.error("[AUTH-DISPATCHARR] Dispatcharr user lookup returned no usable user record")
            raise DispatcharrUserLookupError("Dispatcharr returned no usable user record")
        return {
            "id": str(user_id),
            "username": user_name,
            "email": user_data.get("email"),
            "display_name": user_data.get("display_name"),
            "first_name": user_data.get("first_name"),
        }
