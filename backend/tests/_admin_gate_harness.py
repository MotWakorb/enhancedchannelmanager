"""Shared harness for route admin-gate tests (beads suwcv, vrjwg).

Drives a request through the real ASGI app, the real auth middleware and real
signed JWTs for real user rows, under a patched auth posture. The principals
are the ones every admin-gate test in this suite checks:

* anonymous, auth on      -> 401
* non-admin, auth on      -> 403 with the gate's named refusal
* admin, auth on          -> reaches the handler
* MCP sidecar principal   -> reaches the handler where ``auth.mcp_capabilities``
                             lists the route; refused by the middleware elsewhere
* anonymous, auth off     -> reaches the handler (auth-disabled posture)

A 403 whose body is the gate's own refusal proves the handler did not run:
FastAPI resolves every route dependency before it calls the endpoint.
"""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from auth.mcp_service import MCP_CLAIM_HEADER, MCPServiceCredentials, issue_test_claim
from auth.tokens import create_access_token
from models import User

# Placeholder sidecar credentials. Angle-bracket form per
# docs/pytest_conventions.md -> "Credential Fixtures in Security Tests".
SIDECAR_CREDENTIALS = MCPServiceCredentials(
    "<synthetic-backend-key-admin-gate>", "<synthetic-confirmation-key-admin-gate>"
)


class UpstreamNotReached(RuntimeError):
    """Raised by every dead-client call: an admitted probe never reaches Dispatcharr."""


class DeadClient:
    """A Dispatcharr client whose every call raises."""

    def __getattr__(self, name):
        async def _refuse(*_args, **_kwargs):
            raise UpstreamNotReached(name)

        return _refuse


def seed_user(session, username, *, is_admin):
    user = User(
        username=username,
        email=f"{username}@example.com",
        is_admin=is_admin,
        is_active=True,
        auth_provider="local",
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def bearer(user):
    return {"Authorization": f"Bearer {create_access_token(user.id, user.username)}"}


def sidecar_headers(method, path, body):
    return {
        "Authorization": f"Bearer {SIDECAR_CREDENTIALS.backend_key}",
        MCP_CLAIM_HEADER: issue_test_claim(SIDECAR_CREDENTIALS, method, path, body),
    }


class Posture:
    """Patch the auth posture at both seams, plus any extra patches a case needs.

    ``extra`` is an iterable of ``patch(...)`` context managers entered after
    the posture, for example a dead Dispatcharr client.
    """

    def __init__(self, *, require_auth=True, sidecar=False, extra=()):
        self.require_auth = require_auth
        self.sidecar = sidecar
        self.extra = tuple(extra)
        self._stack = ExitStack()

    def __enter__(self):
        posture = SimpleNamespace(require_auth=self.require_auth, setup_complete=True)
        enter = self._stack.enter_context
        enter(patch("main.get_auth_settings", return_value=posture))
        enter(patch("auth.dependencies.get_auth_settings", return_value=posture))
        if self.sidecar:
            enter(patch("main.load_mcp_service_credentials", return_value=SIDECAR_CREDENTIALS))
            enter(patch("auth.dependencies.load_mcp_service_credentials",
                        return_value=SIDECAR_CREDENTIALS))
            enter(patch("main.get_settings", return_value=SimpleNamespace(mcp_api_key="")))
            enter(patch("auth.dependencies.get_settings",
                        return_value=SimpleNamespace(mcp_api_key="")))
        for extra in self.extra:
            enter(extra)
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)
