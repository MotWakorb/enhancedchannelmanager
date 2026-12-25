"""``main.startup_event`` runs the legacy Dispatcharr account audit (bead
enhancedchannelmanager-fp9p1, following c6e0u).

The audit itself is tested in ``test_c6e0u_legacy_dispatcharr_external_id``.
These tests pin the startup wiring: the audit runs once on a session of its
own, the session is closed, and an audit that raises is logged and does not
stop the rest of startup.
"""
from __future__ import annotations

import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main


def _startup_patches(stack: ExitStack) -> None:
    """The minimum the lifecycle tests patch to run startup_event offline."""
    settings = MagicMock()
    settings.is_configured.return_value = False
    settings.backend_log_level = None
    settings.url = ""
    for target, kwargs in (
        ("main.install_persistent_json_logging", {}),
        ("main.init_db", {}),
        ("main.get_settings", {"return_value": settings}),
        ("main.set_log_level", {}),
        ("tls.https_server.is_https_subprocess", {"return_value": False}),
        ("main.asyncio", {}),
        ("tls.settings.get_tls_settings", {"return_value": MagicMock(enabled=False)}),
        ("tls.https_server.start_https_if_configured", {"new_callable": AsyncMock}),
    ):
        stack.enter_context(patch(target, **kwargs))


@pytest.mark.asyncio
async def test_startup_runs_the_audit_once_on_its_own_session_and_closes_it():
    sessions: list[MagicMock] = []

    def new_session():
        sessions.append(MagicMock(name=f"session{len(sessions)}"))
        return sessions[-1]

    with ExitStack() as stack:
        _startup_patches(stack)
        stack.enter_context(patch("main.get_session", side_effect=new_session))
        audit = stack.enter_context(patch("auth.routes.audit_legacy_dispatcharr_accounts"))

        await main.startup_event()

    audit.assert_called_once()
    [audit_session] = audit.call_args.args
    assert audit_session in sessions
    audit_session.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_an_audit_that_raises_is_logged_and_startup_continues(caplog):
    caplog.set_level(logging.WARNING, logger="main")
    sessions: list[MagicMock] = []

    def new_session():
        sessions.append(MagicMock())
        return sessions[-1]

    with ExitStack() as stack:
        _startup_patches(stack)
        stack.enter_context(patch("main.get_session", side_effect=new_session))
        audit = stack.enter_context(patch(
            "auth.routes.audit_legacy_dispatcharr_accounts",
            side_effect=RuntimeError("fp9p1 audit failure"),
        ))

        await main.startup_event()

    [audit_session] = audit.call_args.args
    audit_session.close.assert_called_once_with()
    messages = [record.getMessage() for record in caplog.records if record.name == "main"]
    assert any("Legacy Dispatcharr account audit failed" in message for message in messages)
    # Sessions opened after the audit's show startup went on past it.
    assert sessions.index(audit_session) < len(sessions) - 1
