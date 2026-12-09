"""A broken Dispatcharr connection never reads as "already gone" on any
rollback path (bead enhancedchannelmanager-hjtln.39).

Bead hjtln.36 made the snapshot restore trust a channel 404 only when the
404 is on the channel's own URL and a one-row channel-list read shows the
connection works. Two paths still took any 404 at its word:

* deleting the channels and groups a run created counted any 404 as
  "already deleted", a login 404 included;
* the no-snapshot rollback (field writes, stream-list writes, the
  journal-driven unmerge) checked the URL but not the connection, so in
  API-key mode a wrong URL prefix, which 404s every channel's own URL too,
  read as every channel having been deleted.

Either way the rollback could finish (``rolled_back``, the
``rollback_incomplete`` flag cleared, retained data released for cleanup)
while nothing was written. Now every rollback path counts a 404 as "gone"
only when it is on the entity's own resource URL AND the connection check
passes. The check runs at most once per rollback or restore, and requires a
real channel-list page (an object with a ``results`` list).

These tests go through the real ``rollback_execution`` and
``restore_snapshot`` on a real SQLite database, with the real
``DispatcharrClient`` over a mock transport where the URL matters.
"""
from types import SimpleNamespace

import httpx
import pytest

import channel_pipeline_engine as engine_module
from channel_pipeline_engine import ChannelPipelineEngine
from tests.unit.test_hjtln9_planned_rollback_readds_removed_streams import (  # noqa: F401 - db is a fixture
    CHANNEL, _commit_planned_run, _merge_entity, _status, db,
)
from tests.unit.test_hjtln17_rollback_failure_stays_retryable import _record_run
from tests.unit.test_hjtln36_snapshot_restore_deleted_channel import (
    GONE, _everything_404, _flag, _real_client,
)

NEW_CHANNEL = 50
NEW_GROUP = 7

CREATED = [
    {"type": "group", "id": NEW_GROUP, "name": "New Group"},
    {"type": "channel", "id": NEW_CHANNEL, "name": "New Channel"},
]


def _field_record(channel_id, name="ch-3"):
    return {
        "type": "channel", "id": channel_id, "name": name,
        "previous": {"tvg_id": "old.us"}, "written": {"tvg_id": "new.us"},
    }


def _all_reasons(result):
    """Every reason any list of the result reports."""
    reasons = []
    for key in (
        "entities_not_reverted", "skipped_field_restores", "streams_not_restored",
        "skipped_channels",
    ):
        reasons.extend(item.get("reason") for item in result.get(key) or [])
    return reasons


class Dispatcharr:
    """A healthy Dispatcharr behind a mock transport, mounted at ``prefix``.

    ``missing`` paths (relative to the prefix) answer 404; the channel list
    answers ``list_body``; every other request lands. Requests are recorded.
    """

    def __init__(self, missing=(), prefix="", list_body=None, list_status=200):
        self.prefix = prefix
        self.missing = set(missing)
        self.list_body = (
            {"count": 1, "next": None, "previous": None, "results": [{"id": CHANNEL}]}
            if list_body is None else list_body
        )
        self.list_status = list_status
        self.requests: list[tuple[str, str]] = []

    def list_reads(self):
        return [r for r in self.requests if r == ("GET", "/api/channels/channels/")]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith(self.prefix + "/api/"):
            return httpx.Response(404, text="<html>Not Found</html>")
        path = path[len(self.prefix):]
        self.requests.append((request.method, path))
        if path in self.missing:
            return httpx.Response(404, json={"detail": "Not found."})
        if request.method == "GET" and path == "/api/channels/channels/":
            return httpx.Response(self.list_status, json=self.list_body)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET" and path.startswith("/api/channels/channels/"):
            channel_id = int(path.rstrip("/").rsplit("/", 1)[1])
            return httpx.Response(200, json={
                "id": channel_id, "name": f"ch-{channel_id}", "tvg_id": "new.us", "streams": [],
            })
        return httpx.Response(200, json={"id": CHANNEL})


async def _rollback(client, execution_id, *, snapshot=False):
    engine = ChannelPipelineEngine(client)
    try:
        if snapshot:
            return await engine.restore_snapshot(execution_id)
        return await engine.rollback_execution(execution_id)
    finally:
        await client._client.aclose()


# ---------------------------------------------------------------------------
# A wrong URL prefix (API-key mode) on the no-snapshot rollback
# ---------------------------------------------------------------------------


class TestNoSnapshotRollbackAtAWrongPrefix:

    @pytest.mark.asyncio
    async def test_nothing_is_counted_as_deleted_or_gone(self, db):
        # Every request 404s, the channel's own URLs included (their paths
        # still end in /api/channels/channels/{id}/). Only the connection
        # check tells this from a run whose entities were all deleted.
        execution_id = _record_run(db, created=CREATED, modified=[_field_record(CHANNEL)])
        client = _real_client(_everything_404, url="http://dispatcharr.test/wrong-prefix")

        result = await _rollback(client, execution_id)

        assert result["success"] is False
        assert result["retryable"] is True
        assert result["entities_removed"] == 0
        assert "channel_deleted" not in _all_reasons(result)
        assert sorted(
            (e["entityType"], e["entityId"], e["reason"]) for e in result["entities_not_reverted"]
        ) == [
            ("channel", CHANNEL, "restore_failed"),
            ("channel", NEW_CHANNEL, "delete_failed"),
            ("group", NEW_GROUP, "delete_failed"),
        ]
        assert [s["reason"] for s in result["skipped_field_restores"]] == ["restore_failed"]
        flagged, left = _flag(db, execution_id)
        assert flagged is True
        assert len(left["entities_not_reverted"]) == 3
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_the_journal_driven_unmerge_reports_nothing_as_deleted(self, db):
        execution_id = _commit_planned_run(
            db, writes=[[10, 30, 40]], before_streams=[10, 20, 30],
            modified_entities=_merge_entity([10, 20, 30]),
        )
        client = _real_client(_everything_404, url="http://dispatcharr.test/wrong-prefix")

        result = await _rollback(client, execution_id)

        assert result["success"] is False
        assert result["retryable"] is True
        assert sorted((s["streamId"], s["reason"]) for s in result["streams_not_restored"]) == [
            (20, "restore_failed"), (40, "remove_failed"),
        ]
        assert _flag(db, execution_id)[0] is True
        assert _status(db, execution_id) == "completed"


# ---------------------------------------------------------------------------
# Created entities under a broken connection
# ---------------------------------------------------------------------------


class TestCreatedEntitiesUnderABrokenConnection:

    @pytest.mark.asyncio
    async def test_a_login_404_removes_nothing_and_the_run_stays_open(self, db):
        execution_id = _record_run(db, created=CREATED)
        client = _real_client(_everything_404, auth_method="password")

        result = await _rollback(client, execution_id)

        assert result["success"] is False
        assert result["retryable"] is True
        assert result["entities_removed"] == 0
        assert sorted(
            (e["entityId"], e["reason"]) for e in result["entities_not_reverted"]
        ) == [(NEW_GROUP, "delete_failed"), (NEW_CHANNEL, "delete_failed")]
        assert _flag(db, execution_id)[0] is True
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["login_404", "wrong_prefix"])
    async def test_the_snapshot_restore_removes_nothing_either(self, db, kind):
        execution_id = _record_run(
            db, created=CREATED,
            snapshot_channels=[{"id": CHANNEL, "name": "ch-3", "stream_ids": [10]}],
        )
        if kind == "login_404":
            client = _real_client(_everything_404, auth_method="password")
        else:
            client = _real_client(_everything_404, url="http://dispatcharr.test/wrong-prefix")

        result = await _rollback(client, execution_id, snapshot=True)

        assert result["success"] is False
        assert result["removed_channels"] == 0
        assert result["skipped_channels"] == []
        assert sorted(f["id"] for f in result["failed_channels"]) == sorted(
            [NEW_GROUP, NEW_CHANNEL, CHANNEL]
        )
        assert _flag(db, execution_id)[0] is True
        assert _status(db, execution_id) == "completed"

    @pytest.mark.asyncio
    async def test_a_404_on_another_url_is_not_the_entity_gone(self, db):
        # Healthy connection, but the 404 is on a different resource than
        # the one being deleted, so it says nothing about the group.
        execution_id = _record_run(db, created=[{"type": "group", "id": NEW_GROUP, "name": "g"}])
        dispatcharr = Dispatcharr()
        client = _real_client(dispatcharr)

        async def delete_group_404s_elsewhere(group_id):
            request = httpx.Request("DELETE", "http://dispatcharr.test/api/channels/groups/")
            raise httpx.HTTPStatusError(
                "404", request=request, response=httpx.Response(404, request=request),
            )

        client.delete_channel_group = delete_group_404s_elsewhere

        result = await _rollback(client, execution_id)

        assert result["success"] is False
        assert result["entities_removed"] == 0
        assert [e["reason"] for e in result["entities_not_reverted"]] == ["delete_failed"]


# ---------------------------------------------------------------------------
# A healthy connection with a genuine 404 still counts as gone
# ---------------------------------------------------------------------------


class TestAHealthyConnectionStillTrustsTheEntitysOwn404:

    @pytest.mark.asyncio
    async def test_created_entities_already_gone_count_as_removed(self, db):
        execution_id = _record_run(db, created=CREATED, modified=[_field_record(GONE, "Gone")])
        dispatcharr = Dispatcharr(missing={
            f"/api/channels/channels/{NEW_CHANNEL}/",
            f"/api/channels/groups/{NEW_GROUP}/",
            f"/api/channels/channels/{GONE}/",
        })
        client = _real_client(dispatcharr)

        result = await _rollback(client, execution_id)

        assert result["success"] is True
        assert result["entities_removed"] == 2
        assert result["entities_not_reverted"] == []
        assert [s["reason"] for s in result["skipped_field_restores"]] == ["channel_deleted"]
        assert _status(db, execution_id) == "rolled_back"
        assert _flag(db, execution_id) == (False, None)
        # Each 404 is trusted only after a check made for it.
        assert len(dispatcharr.list_reads()) == 3

    @pytest.mark.asyncio
    async def test_the_snapshot_restore_counts_them_too(self, db):
        execution_id = _record_run(
            db, created=CREATED,
            snapshot_channels=[{"id": GONE, "name": "Gone", "stream_ids": [30]}],
        )
        dispatcharr = Dispatcharr(missing={
            f"/api/channels/channels/{NEW_CHANNEL}/",
            f"/api/channels/groups/{NEW_GROUP}/",
            f"/api/channels/channels/{GONE}/",
        })
        client = _real_client(dispatcharr)

        result = await _rollback(client, execution_id, snapshot=True)

        assert result["success"] is True
        assert result["removed_channels"] == 1
        assert result["failed_channels"] == []
        assert [s["id"] for s in result["skipped_channels"]] == [GONE]
        assert len(dispatcharr.list_reads()) == 3

    @pytest.mark.asyncio
    async def test_a_rollback_without_a_404_does_not_check(self, db):
        execution_id = _record_run(db, created=CREATED, modified=[_field_record(CHANNEL)])
        dispatcharr = Dispatcharr()
        client = _real_client(dispatcharr)

        result = await _rollback(client, execution_id)

        assert result["success"] is True
        assert dispatcharr.list_reads() == []

    @pytest.mark.asyncio
    async def test_a_failed_check_is_asked_again_on_the_retry(self, db):
        execution_id = _record_run(db, created=[{"type": "channel", "id": NEW_CHANNEL, "name": "n"}])
        dispatcharr = Dispatcharr(
            missing={f"/api/channels/channels/{NEW_CHANNEL}/"}, list_status=502,
            list_body={"detail": "bad gateway"},
        )
        client = _real_client(dispatcharr)
        engine = ChannelPipelineEngine(client)
        try:
            first = await engine.rollback_execution(execution_id)
            assert first["success"] is False
            assert _flag(db, execution_id)[0] is True

            # The connection is back: the retry checks again and trusts the 404.
            dispatcharr.list_status = 200
            dispatcharr.list_body = {"count": 0, "next": None, "previous": None, "results": []}
            second = await engine.rollback_execution(execution_id)
        finally:
            await client._client.aclose()

        assert second["success"] is True
        assert second["entities_removed"] == 1
        assert len(dispatcharr.list_reads()) == 2
        assert _status(db, execution_id) == "rolled_back"


# ---------------------------------------------------------------------------
# N1: the connection check needs a real channel-list page
# ---------------------------------------------------------------------------


class TestTheConnectionCheckNeedsTheListShape:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [
        {"detail": "ok"},
        [],
        [{"id": 1}],
        {"results": None},
        {"results": {"id": 1}},
        {"count": 0},
        "ok",
    ], ids=["detail", "empty-list", "bare-list", "results-null", "results-object", "no-results", "string"])
    async def test_a_200_of_the_wrong_shape_does_not_confirm_the_connection(self, db, body):
        execution_id = _record_run(
            db, created=[{"type": "channel", "id": NEW_CHANNEL, "name": "n"}],
            snapshot_channels=[{"id": GONE, "name": "Gone", "stream_ids": [30]}],
        )
        dispatcharr = Dispatcharr(
            missing={f"/api/channels/channels/{NEW_CHANNEL}/", f"/api/channels/channels/{GONE}/"},
            list_body=body,
        )
        client = _real_client(dispatcharr)

        result = await _rollback(client, execution_id, snapshot=True)

        assert result["success"] is False
        assert result["removed_channels"] == 0
        assert result["skipped_channels"] == []
        assert sorted(f["id"] for f in result["failed_channels"]) == [GONE, NEW_CHANNEL]
        assert _flag(db, execution_id)[0] is True
        # A failed check holds for the rest of the restore: two 404s, one read.
        assert len(dispatcharr.list_reads()) == 1

    @pytest.mark.asyncio
    async def test_an_empty_results_page_confirms_it(self):
        dispatcharr = Dispatcharr(list_body={"count": 0, "next": None, "previous": None, "results": []})
        client = _real_client(dispatcharr)
        try:
            assert await ChannelPipelineEngine(client)._dispatcharr_channels_readable() is True
        finally:
            await client._client.aclose()


# ---------------------------------------------------------------------------
# N2: a base URL with a path prefix still recognises an own-URL 404
# ---------------------------------------------------------------------------


class TestABaseUrlPathPrefix:

    @pytest.mark.asyncio
    async def test_the_snapshot_restore_skips_a_channel_its_own_url_404s(self, db):
        execution_id = _record_run(db, snapshot_channels=[
            {"id": CHANNEL, "name": "ch-3", "stream_ids": [10]},
            {"id": GONE, "name": "Gone", "stream_ids": [30]},
        ])
        dispatcharr = Dispatcharr(prefix="/dispatcharr", missing={f"/api/channels/channels/{GONE}/"})
        client = _real_client(dispatcharr, url="http://dispatcharr.test/dispatcharr/")

        result = await _rollback(client, execution_id, snapshot=True)

        assert result["success"] is True
        assert result["restored_channels"] == 1
        assert [s["id"] for s in result["skipped_channels"]] == [GONE]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_the_no_snapshot_rollback_counts_a_created_channel_gone(self, db):
        execution_id = _record_run(db, created=CREATED)
        dispatcharr = Dispatcharr(prefix="/dispatcharr", missing={
            f"/api/channels/channels/{NEW_CHANNEL}/", f"/api/channels/groups/{NEW_GROUP}/",
        })
        client = _real_client(dispatcharr, url="http://dispatcharr.test/dispatcharr")

        result = await _rollback(client, execution_id)

        assert result["success"] is True
        assert result["entities_removed"] == 2
        assert _status(db, execution_id) == "rolled_back"


# ---------------------------------------------------------------------------
# The own-URL rule, per created entity type
# ---------------------------------------------------------------------------


def _error_at(status, path, method="DELETE"):
    request = httpx.Request(method, f"http://dispatcharr.test{path}")
    return httpx.HTTPStatusError(
        f"{status} error", request=request, response=httpx.Response(status, request=request),
    )


class TestTheOwnUrlRulePerEntityType:

    @pytest.mark.parametrize("entity_type,entity_id,path", [
        ("channel", 5, "/api/channels/channels/5/"),
        ("group", 5, "/api/channels/groups/5/"),
        ("group", 5, "/dispatcharr/api/channels/groups/5/"),
    ])
    def test_the_entitys_own_url(self, entity_type, entity_id, path):
        assert engine_module._is_entity_not_found(_error_at(404, path), entity_type, entity_id) is True

    @pytest.mark.parametrize("entity_type,entity_id,path", [
        ("group", 5, "/api/channels/channels/5/"),
        ("channel", 5, "/api/channels/groups/5/"),
        ("group", 5, "/api/channels/groups/15/"),
        ("group", 5, "/api/channels/groups/"),
        ("group", 5, "/api/accounts/token/"),
        ("group", None, "/api/channels/groups/None/"),
        ("group", True, "/api/channels/groups/True/"),
        ("logo", 5, "/api/channels/logos/5/"),
    ])
    def test_anything_else(self, entity_type, entity_id, path):
        assert engine_module._is_entity_not_found(_error_at(404, path), entity_type, entity_id) is False

    def test_only_a_404(self):
        assert engine_module._is_entity_not_found(_error_at(410, "/api/channels/groups/5/"), "group", 5) is False

    def test_a_404_without_a_request(self):
        error = RuntimeError("404")
        error.response = SimpleNamespace(status_code=404)
        assert engine_module._is_entity_not_found(error, "group", 5) is False


# ---------------------------------------------------------------------------
# A passed check is not kept: a connection that breaks mid-revert
# ---------------------------------------------------------------------------


class FlakyListDispatcharr(Dispatcharr):
    """Answers the channel-list read for the first ``healthy_reads`` reads,
    then 404s it, as a proxy does once its upstream route disappears."""

    def __init__(self, healthy_reads, **kwargs):
        super().__init__(**kwargs)
        self.healthy_reads = healthy_reads

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/channels/channels/":
            self.requests.append(("GET", "/api/channels/channels/"))
            if len(self.list_reads()) > self.healthy_reads:
                return httpx.Response(404, text="<html>404 page not found</html>")
            return httpx.Response(200, json=self.list_body)
        return super().__call__(request)


class TestAConnectionThatBreaksMidRevert:

    @pytest.mark.asyncio
    async def test_a_later_404_on_the_no_snapshot_rollback_is_not_gone(self, db):
        # Created entities are deleted newest first: the channel, then the group.
        execution_id = _record_run(db, created=CREATED)
        dispatcharr = FlakyListDispatcharr(healthy_reads=1, missing={
            f"/api/channels/channels/{NEW_CHANNEL}/", f"/api/channels/groups/{NEW_GROUP}/",
        })
        client = _real_client(dispatcharr)

        result = await _rollback(client, execution_id)

        assert result["success"] is False
        assert result["entities_removed"] == 1
        assert [(e["entityId"], e["reason"]) for e in result["entities_not_reverted"]] == [
            (NEW_GROUP, "delete_failed"),
        ]
        assert _flag(db, execution_id)[0] is True
        assert _status(db, execution_id) == "completed"
        assert len(dispatcharr.list_reads()) == 2

    @pytest.mark.asyncio
    async def test_a_later_404_on_the_snapshot_restore_is_not_skipped(self, db):
        execution_id = _record_run(db, snapshot_channels=[
            {"id": GONE, "name": "Gone", "stream_ids": [30]},
            {"id": 12, "name": "Gone News", "stream_ids": [31]},
        ])
        dispatcharr = FlakyListDispatcharr(healthy_reads=1, missing={
            f"/api/channels/channels/{GONE}/", "/api/channels/channels/12/",
        })
        client = _real_client(dispatcharr)

        result = await _rollback(client, execution_id, snapshot=True)

        assert result["success"] is False
        assert [s["id"] for s in result["skipped_channels"]] == [GONE]
        assert [f["id"] for f in result["failed_channels"]] == [12]
        assert _flag(db, execution_id)[0] is True
        assert _status(db, execution_id) == "completed"


# ---------------------------------------------------------------------------
# A failed check is kept only within one revert or preview
# ---------------------------------------------------------------------------


class TestAFailedCheckDoesNotOutliveItsRun:

    @pytest.mark.asyncio
    async def test_the_snapshot_restore_asks_again_on_the_retry(self, db):
        execution_id = _record_run(db, snapshot_channels=[{"id": GONE, "name": "Gone", "stream_ids": [30]}])
        dispatcharr = Dispatcharr(
            missing={f"/api/channels/channels/{GONE}/"}, list_status=502,
            list_body={"detail": "bad gateway"},
        )
        client = _real_client(dispatcharr)
        engine = ChannelPipelineEngine(client)
        try:
            first = await engine.restore_snapshot(execution_id)
            assert first["success"] is False
            assert [f["id"] for f in first["failed_channels"]] == [GONE]

            dispatcharr.list_status = 200
            dispatcharr.list_body = {"count": 0, "next": None, "previous": None, "results": []}
            second = await engine.restore_snapshot(execution_id)
        finally:
            await client._client.aclose()

        assert second["success"] is True
        assert [s["id"] for s in second["skipped_channels"]] == [GONE]
        assert _status(db, execution_id) == "rolled_back"

    @pytest.mark.asyncio
    async def test_the_preview_asks_again(self, db):
        execution_id = _record_run(db, modified=[_field_record(GONE, "Gone")])
        dispatcharr = Dispatcharr(
            missing={f"/api/channels/channels/{GONE}/"}, list_status=502,
            list_body={"detail": "bad gateway"},
        )
        client = _real_client(dispatcharr)
        engine = ChannelPipelineEngine(client)
        try:
            first = await engine.preview_rollback(execution_id)
            dispatcharr.list_status = 200
            dispatcharr.list_body = {"count": 0, "next": None, "previous": None, "results": []}
            second = await engine.preview_rollback(execution_id)
        finally:
            await client._client.aclose()

        # Under a failed check the 404 is an unread channel, not a deleted one.
        assert [s["reason"] for s in first["skipped_field_restores"]] == []
        assert [s["reason"] for s in second["skipped_field_restores"]] == ["channel_deleted"]
