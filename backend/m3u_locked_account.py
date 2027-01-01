"""Dispatcharr's locked "custom" M3U account (bead enhancedchannelmanager-dfg1k).

Dispatcharr seeds one M3U account named ``custom`` with ``locked: true``. It
owns custom streams (a stream saved without an account is attached to it),
and from Dispatcharr 0.33 it also gains a ``channel_groups`` row for every
group created through the API and every group given a channel that is not
``auto_created``. ``GET /api/m3u/accounts/`` returns it alongside the real
providers, and on a fresh install it has the lowest id.

It is not a provider. Its group rows record that a group is user-owned, not
that a provider serves it, so ECM leaves them out of derived group settings,
orphan detection and every write. Dispatcharr refuses PATCH, PUT and DELETE on
the account (400) but accepts a group-settings PATCH on it.

Recorded evidence: ``tests/fixtures/dispatcharr_locked_custom_account_recorded.json``.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional


def is_locked_m3u_account(account: Any) -> bool:
    """True for an M3U account dict that Dispatcharr marks ``locked: true``.

    Only an explicit boolean ``True`` counts. The name is not consulted: an
    operator may name their own account "custom".
    """
    return isinstance(account, dict) and account.get("locked") is True


def locked_m3u_account_ids(accounts: Optional[Iterable[Any]]) -> frozenset[int]:
    """The integer ids of the locked accounts in an M3U account list.

    Used on an ARCHIVED list (bead mkhk1): a stream archived under the source's
    locked account is a custom stream, which a restore must never pair with a
    provider stream by name. A row without a plain integer id is left out.
    """
    ids: set[int] = set()
    for account in accounts or []:
        if not is_locked_m3u_account(account):
            continue
        account_id = account.get("id")
        if isinstance(account_id, int) and not isinstance(account_id, bool):
            ids.add(account_id)
    return frozenset(ids)


def provider_m3u_accounts(accounts: Optional[Iterable[Any]]) -> list:
    """The accounts from a ``GET /api/m3u/accounts/`` list that are real providers."""
    return [account for account in accounts or [] if not is_locked_m3u_account(account)]
