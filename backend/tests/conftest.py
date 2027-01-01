"""
Pytest configuration and shared fixtures for backend tests.
"""
import inspect
import json
import logging
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Add backend directory to Python path
backend_dir = Path(__file__).parent.parent
sys.path.insert(0, str(backend_dir))

# Create a new, explicit test posture before importing application modules.
# Never reuse CONFIG_DIR from the host: auth settings are persistent state and
# a stale developer/runner directory can silently turn broad API tests into an
# authenticated deployment (and make the suite order-dependent).
from tests._config_harness import cleanup_test_config, initialize_test_config

_TEST_CONFIG_DIR = initialize_test_config()
# Disable rate limiting in tests
os.environ["RATE_LIMIT_ENABLED"] = "0"

import database
import models  # noqa: F401 — registers all tables with SQLAlchemy Base
import export_models  # noqa: F401 — registers export tables with SQLAlchemy Base
# Reference side-effect imports so static analysis sees them as used
assert models and export_models


@pytest.fixture(autouse=True)
def _isolate_registered_sensitive_values():
    """Keep the process-lifetime log redactor isolated between tests.

    ``DispatcharrClient.__init__`` (and other credential holders) register
    their values with ``log_utils.register_sensitive_values``; production
    never forgets them, by design. In the test process that means one test's
    synthetic credential rewrites another test's ordinary log text (a one-
    character key turned ``sequence-1`` into ``seq***REDACTED***ence-1`` and
    broke the persistent-log rotation test on CI; PR #1010 / #1014 reviews).
    Snapshot the registry before each test and restore it afterwards, so a
    test only ever sees what was registered before it started.
    """
    import log_utils

    with log_utils._sensitive_values_lock:
        before = set(log_utils._sensitive_value_forms)
    try:
        yield
    finally:
        with log_utils._sensitive_values_lock:
            log_utils._sensitive_value_forms.clear()
            log_utils._sensitive_value_forms.update(before)


@pytest.fixture(autouse=True)
def _isolate_pipeline_revert_run_mutex():
    """Start and end every test with no pipeline run or revert in flight.

    The revert/run mutex (beads hjtln.20, hjtln.26) is process-lifetime
    state in ``channel_pipeline_engine``. A test whose event loop closes with
    a supervised background run never stepped would leave its claim behind,
    and every later revert test would get a 409. Only touches the module
    when a test already imported it.
    """
    engine = sys.modules.get("channel_pipeline_engine")
    if engine is not None:
        engine._RUNS_IN_FLIGHT.clear()
        engine._REVERTS_IN_PROGRESS.clear()
    yield
    engine = sys.modules.get("channel_pipeline_engine")
    if engine is not None:
        engine._RUNS_IN_FLIGHT.clear()
        engine._REVERTS_IN_PROGRESS.clear()


def _live_task_registry():
    """The process's task registry, if a test has created it; never creates one."""
    module = sys.modules.get("task_registry")
    if module is None:
        return None
    registry = getattr(module, "_registry", None)
    return registry if isinstance(registry, module.TaskRegistry) else None


@pytest.fixture(autouse=True)
def _isolate_task_registry():
    """Leave the task registry as each test found it (bead 097r7).

    Creating a sync target registers a ``dbas_sync_<id>`` task in the
    process-wide registry, so a later test that enumerated registered tasks
    passed or failed by test order. Task classes a test registered by first
    importing their module are kept; see tests/_task_registry_isolation.py.
    Only touches the registry when a test already created it.
    """
    from tests._task_registry_isolation import (
        RegistrySnapshot,
        restore_registry,
        snapshot_registry,
    )

    registry = _live_task_registry()
    saved = snapshot_registry(registry) if registry is not None else None
    yield
    registry = _live_task_registry()
    if registry is not None:
        restore_registry(registry, saved or RegistrySnapshot({}, {}, False))


@pytest.fixture(autouse=True)
def _no_replaced_pipeline_engine_accessor(request):
    """Fail any test that leaves ``get_channel_pipeline_engine`` replaced.

    Every Channel Pipeline caller reaches the engine through
    ``channel_pipeline_engine.get_channel_pipeline_engine``. A test that
    ``patch``-es it and then ``monkeypatch``-es it again inside the ``with``
    gets the mock back when monkeypatch undoes after the ``with`` exits, so
    every later pipeline run talks to that test's stand-in engine (an
    M3U-refresh run then evaluates 0 streams; bead
    enhancedchannelmanager-q0xgi). Put the real accessor back, then fail the
    test that leaked it. Only touches the module when it is already loaded.
    """
    engine = sys.modules.get("channel_pipeline_engine")
    before = getattr(engine, "get_channel_pipeline_engine", None)
    yield
    if before is None:
        return
    current = engine.get_channel_pipeline_engine
    if current is not before:
        engine.get_channel_pipeline_engine = before
        pytest.fail(
            f"{request.node.nodeid} left channel_pipeline_engine."
            f"get_channel_pipeline_engine replaced by {current!r}. Patch it "
            "once per test, or retarget the existing patch's return_value.",
            pytrace=False,
        )


def _persisted_run_on_refresh_breaker() -> bool:
    """Whether the shared test settings.json has the breaker tripped."""
    import config

    try:
        raw = json.loads(config.CONFIG_FILE.read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and raw.get("auto_creation_run_on_refresh_disabled") is True


def _cached_run_on_refresh_breaker() -> bool:
    import config

    cached = config._cached_settings
    return bool(getattr(cached, "auto_creation_run_on_refresh_disabled", False))


@pytest.fixture(autouse=True)
def _reset_run_on_refresh_circuit_breaker():
    """Untrip the run-on-refresh circuit breaker a test leaves tripped.

    The breaker is ``auto_creation_run_on_refresh_disabled`` in settings,
    persisted to the process-wide test settings.json and held in the
    ``config`` settings cache. The startup crash sentinel
    (``task_engine._abandon_orphaned_auto_creation_executions``) trips it
    for real, so a test that runs the sentinel without patching the trip
    leaves every later test with a tripped breaker: a refresh preview then
    answers 409 ``refresh_suppressed`` and an M3U-refresh run skips its
    rules (bead enhancedchannelmanager-q0xgi). Restore the untripped state
    in both places, only when this test tripped it.
    """
    persisted_before = _persisted_run_on_refresh_breaker()
    cached_before = _cached_run_on_refresh_breaker()
    yield
    import config

    if not persisted_before and _persisted_run_on_refresh_breaker():
        settings = config.get_settings()
        settings.auto_creation_run_on_refresh_disabled = False
        config.save_settings(settings)
    if not cached_before and _cached_run_on_refresh_breaker():
        config._cached_settings.auto_creation_run_on_refresh_disabled = False


def _logger_levels() -> dict:
    """Level, propagate and disabled for root and every existing logger."""
    state = {None: (logging.root.level, logging.root.propagate, logging.root.disabled)}
    for name, item in list(logging.root.manager.loggerDict.items()):
        if isinstance(item, logging.Logger):
            state[name] = (item.level, item.propagate, item.disabled)
    return state


@pytest.fixture(autouse=True)
def _restore_logger_levels():
    """Put back the level, propagate and disabled flag of every logger.

    ``config.set_log_level`` (called by ``main.startup_event`` and by a
    settings save that changes the backend log level) sets the level of
    EVERY existing logger. A test that runs it leaves, for example,
    ``routers.backup`` at INFO, so a later test that asks ``caplog`` for
    DEBUG records sees none (bead enhancedchannelmanager-q0xgi).

    A logger created during the test is reset only when it carries
    ``set_log_level``'s mark: the test changed the root level and the new
    logger has exactly that level. Otherwise it is left alone, because a
    module imported for the first time may level its own loggers on purpose
    (``main`` pins ``sqlalchemy``, ``httpcore`` and ``httpx`` at WARNING).
    """
    before = _logger_levels()
    yield
    root_level = logging.root.level
    if root_level != before[None][0]:
        for name, item in list(logging.root.manager.loggerDict.items()):
            if name not in before and isinstance(item, logging.Logger) and item.level == root_level:
                item.setLevel(logging.NOTSET)
    for name, (level, propagate, disabled) in before.items():
        target = logging.root if name is None else logging.getLogger(name)
        if (target.level, target.propagate, target.disabled) != (level, propagate, disabled):
            target.setLevel(level)
            target.propagate = propagate
            target.disabled = disabled


# The one real ``database.get_session``, captured before any test can patch it.
_REAL_GET_SESSION = database.get_session
_BACKEND_PREFIX = os.path.join(os.path.realpath(backend_dir), "")


def _foreign_get_session_bindings():
    """Map each loaded backend module whose ``get_session`` is not the real one.

    ``database`` is the only backend module that defines ``get_session``;
    every other backend module binds it with ``from database import
    get_session``. Third-party packages (``botocore.session``, for one) define
    their own, so only modules loaded from the backend tree are considered.
    Reads module ``__dict__`` directly so lazy ``__getattr__`` hooks never run.
    """
    found = {}
    for name, mod in list(sys.modules.items()):
        namespace = getattr(mod, "__dict__", None)
        if type(namespace) is not dict:
            continue
        bound = namespace.get("get_session", _REAL_GET_SESSION)
        if bound is _REAL_GET_SESSION:
            continue
        path = os.path.realpath(namespace.get("__file__") or os.devnull)
        if path.startswith(_BACKEND_PREFIX) and "site-packages" not in path:
            found[name] = bound
    return found


@pytest.fixture(autouse=True)
def _no_foreign_get_session_leaks(request):
    """Fail any test that leaves a module bound to a non-real ``get_session``.

    A module first imported while ``database.get_session`` is patched binds
    the stand-in through ``from database import get_session`` and keeps it
    after the patch exits, breaking every later test that reads the database
    through that module (beads wf6dq.13, wf6dq.17). Only bindings that are new
    or changed during this test are reported, so a binding a test patches and
    restores, or one a wider-scoped fixture holds for its whole scope, passes.
    """
    before = _foreign_get_session_bindings()
    yield
    leaked = sorted(
        name for name, bound in _foreign_get_session_bindings().items()
        if before.get(name) is not bound
    )
    if leaked:
        pytest.fail(
            f"{request.node.nodeid} left a non-real get_session bound in "
            f"{len(leaked)} module(s): {', '.join(leaked)}. Import those "
            "modules before patching database.get_session.",
            pytrace=False,
        )


def pytest_configure(config):
    """Load the docs-only lane guard in every backend run (bead wf6dq.29).

    It fails any test that reads an allowlisted docs path without the
    ``docs_content`` marker, which is what keeps ``pytest -m docs_content``
    (the docs-only CI lane) complete. See tests/_docs_lane_guard.py.
    """
    from tests import _docs_lane_guard

    if not config.pluginmanager.hasplugin(_docs_lane_guard.PLUGIN_NAME):
        config.pluginmanager.register(_docs_lane_guard, _docs_lane_guard.PLUGIN_NAME)


def pytest_sessionfinish(session, exitstatus):
    """Clean up only the uniquely marked directory this process created."""
    del session, exitstatus
    cleanup_test_config(_TEST_CONFIG_DIR)


def patch_ssrf_dns(*ips: str):
    """Pin the SSRF chokepoint's resolver so host policy tests are deterministic.

    ``security.ssrf`` resolves a hostname once and rejects the whole URL if ANY
    returned record is denied (threat model §9.4 item 3). Whether ``localhost``
    resolves dual-stack therefore decides the outcome — and that depends on the
    runner's ``/etc/hosts``: a ``network_mode: host`` box answers ``127.0.0.1``
    only, while Docker's generated hosts file answers ``::1`` THEN
    ``127.0.0.1``. GH #754 was only reproducible on the latter, so tests that
    care about host policy pin the record set explicitly instead of inheriting
    whatever the runner happens to be.

    Args:
        *ips: the records the resolver should return, in order.
    """
    import ipaddress
    from unittest.mock import patch

    from security import ssrf

    return patch.object(
        ssrf, "_resolve",
        lambda host, port: [ipaddress.ip_address(i) for i in ips],
    )


@pytest.fixture
def smtp_host_resolves():
    """Every chokepoint lookup answers one public address (bead nnqqz).

    ``security.smtp_outbound.open_smtp`` checks the SMTP host before
    ``smtplib`` connects, and fails closed on a name that does not resolve, so
    a test that mocks ``smtplib`` with a made-up host name needs the name to
    resolve. ``smtplib`` is then handed this address, not the name.
    """
    with patch_ssrf_dns("93.184.216.34"):
        yield


_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


@pytest.fixture(autouse=True)
def _real_dns_guard(request):
    """No test looks a name up on the real resolver (bead 2of26).

    Many tests use made-up host names (``dispatcharr``, ``emby.other``,
    ``rebind.evil.test``) that reach ``socket.getaddrinfo`` through the SSRF
    chokepoint, httpx or websockets. On a machine with working DNS the lookup
    fails fast as an unknown name; in CI's network-less sandbox getaddrinfo is
    slow to fail, and a Dispatcharr call then ran past the 30 s gateway timeout
    (``test_import_round_trips_flag`` on both Alpine arches). So by default a
    lookup of a name fails at once as an unknown name (``EAI_NONAME``), the
    answer those tests already expect. A numeric address and ``localhost``
    are passed to the real getaddrinfo, which looks nothing up for them.

    ``ECM_TEST_DNS`` changes the default: ``slow`` waits 2 s and then fails as
    a dead resolver does (``EAI_AGAIN``), to find tests that depend on a lookup
    (``ECM_TEST_DNS_LOG`` names a file each one is appended to); ``real``
    leaves getaddrinfo alone. Tests that patch ``security.ssrf._resolve``
    (``no_real_dns``, ``patch_ssrf_dns``) or ``socket.getaddrinfo`` themselves
    win, as they patch after this.
    """
    import socket
    import time

    mode = os.environ.get("ECM_TEST_DNS", "unknown")
    if mode == "real":
        yield
        return
    real = socket.getaddrinfo
    log_path = os.environ.get("ECM_TEST_DNS_LOG")

    def guarded(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name is None or name.lower().rstrip(".") in _LOOPBACK_NAMES:
            return real(host, port, *args, **kwargs)
        try:
            real(host, port, flags=socket.AI_NUMERICHOST)
        except (socket.gaierror, UnicodeError, TypeError):
            pass
        else:
            return real(host, port, *args, **kwargs)
        if log_path:
            with open(log_path, "a", encoding="utf-8") as log:
                log.write("%s\t%s\n" % (request.node.nodeid, name))
        if mode == "slow":
            time.sleep(2)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    # Not monkeypatch: requesting it here would create the test's monkeypatch
    # before the other autouse fixtures and so undo the test's own patches
    # only after their teardown (a test that patches Path.open then broke the
    # settings cleanup).
    socket.getaddrinfo = guarded
    try:
        yield
    finally:
        socket.getaddrinfo = real


@pytest.fixture
def no_real_dns(monkeypatch):
    """Every SSRF chokepoint lookup fails as an unknown name does, with no network.

    Bead 1pqgo: every settings restore now checks an archived outbound URL as
    ``POST /api/settings`` does, one DNS lookup included, and a name that does
    not resolve passes, as on Save. Restore tests that use made-up hostnames
    (``emby.other``, ``restored``) apply this so that lookup never leaves the
    host. A numeric host (``2852039166``, ``0xa9fea9fe``) is read the way
    getaddrinfo reads it, with ``AI_NUMERICHOST`` so nothing is looked up;
    only a name is unknown. Tests that need a resolved name patch
    ``security.ssrf._resolve`` themselves (``patch_ssrf_dns``), which wins.
    """
    import ipaddress
    import socket

    from security import ssrf

    def unknown(host, port):
        try:
            infos = socket.getaddrinfo(
                host, port, flags=socket.AI_NUMERICHOST, proto=socket.IPPROTO_TCP,
            )
        except (socket.gaierror, UnicodeError):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
        return [ipaddress.ip_address(info[4][0]) for info in infos]

    monkeypatch.setattr(ssrf, "_resolve", unknown)


def closing_create_task_mock() -> MagicMock:
    """Return a MagicMock drop-in for ``asyncio.create_task`` that does not leak.

    Endpoints that fire-and-forget background work call
    ``asyncio.create_task(some_coro())``. Python evaluates ``some_coro()`` —
    creating a coroutine object — *before* the (patched-out) ``create_task`` ever
    sees it. A bare ``MagicMock`` discards that coroutine without awaiting or
    closing it, so it survives until garbage collection and then emits
    ``RuntimeWarning: coroutine '...' was never awaited``.

    That warning fires at ``gc.collect()`` time, which is non-deterministic and
    can be attributed by pytest's unraisable-exception plugin to whatever test
    happens to be running when GC fires — causing order-dependent, flaky
    failures in *unrelated* later tests (bead enhancedchannelmanager-gqtyf).

    This mock closes the coroutine it receives (``coro.close()``), which is the
    correct way to dispose of a coroutine that will never be awaited. The mock
    still records the call, so ``assert_called_once()`` / ``assert_not_called()``
    assertions on the returned mock keep working unchanged.

    Usage::

        with patch("asyncio.create_task", new=closing_create_task_mock()) as m:
            ...
        m.assert_called_once()
    """
    mock = MagicMock(name="create_task")

    def _close_coro(coro=None, *args, **kwargs):
        if inspect.iscoroutine(coro):
            coro.close()
        return MagicMock(name="task")

    mock.side_effect = _close_coro
    return mock


def auto_advancing_clock(step: float):
    """Return a monotonic clock that advances ``step`` seconds per call.

    ADR-013 §D2 / bead 312nk.3 wired a ``telemetry_write_interval`` throttle and
    a wall-clock-based watch-time accrual into ``BandwidthTracker``, both read
    through the injectable ``now_fn`` clock. The tracker reads the clock exactly
    once per observation (``_process_channel_snapshot``). BandwidthTracker unit
    tests drive that method back-to-back without sleeping, so a real monotonic
    clock would report ~0s between observations — throttling every poll after
    the first and zeroing watch-time accrual.

    This factory makes each successive observation land exactly ``step`` seconds
    (the poll interval) after the previous one, so the throttle is always due
    (matching today's per-poll write cadence) and watch-time accrues exactly the
    poll interval per continuing poll — i.e. the pre-throttle behavior the
    existing assertions encode, with no test-by-test clock bookkeeping.
    """
    state = {"t": 0.0}

    def _clock() -> float:
        state["t"] += step
        return state["t"]

    return _clock


@pytest.fixture
def telemetry_clock():
    """An auto-advancing 10s monotonic clock for BandwidthTracker unit tests.

    Inject as ``BandwidthTracker(..., now_fn=telemetry_clock)`` so back-to-back
    ``_collect_stats`` / ``_process_channel_snapshot`` calls each land one poll
    interval apart — keeping the ADR-013 §D2 throttle due every poll and the
    watch-time accrual at one poll interval per poll, matching the pre-throttle
    behavior the existing assertions encode. See ``auto_advancing_clock``.
    """
    return auto_advancing_clock(10.0)


@pytest.fixture
def empty_stream_journal():
    """A readable, empty stream journal for the channel pipeline rollback.

    Bead hjtln.9 review F2: the legacy (no-snapshot) rollback reads the
    run's ``merge_stream`` / ``remove_stream`` journal before any write and
    refuses when it cannot. Rollback tests that model runs with no journaled
    stream changes, and never set up the journal database, used to pass
    because that read failed silently. They opt in to this fixture, which
    states their precondition explicitly. A test that journals rows patches
    ``journal.get_entries`` itself, which takes precedence.
    """
    with patch(
        "channel_pipeline_engine.journal.get_entries",
        return_value={"results": [], "count": 0},
    ):
        yield


@pytest.fixture(scope="function")
def test_engine():
    """Create an in-memory SQLite engine for testing."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )
    # Create all tables
    database.Base.metadata.create_all(bind=engine)
    yield engine
    # Cleanup
    database.Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def restore_pool_is_tmp_path(tmp_path, monkeypatch):
    """Make ``tmp_path`` the private DBAS restore pool for this test.

    ``DbasRestoreTask`` reads and cleans up only files inside the pool (bead
    iuf0f). Task-level tests that write their artifact into ``tmp_path`` opt in
    with ``pytest.mark.usefixtures("restore_pool_is_tmp_path")``, as a real
    upload temp would sit in the pool. Out-of-pool refusal is covered in
    tests/routers/test_iuf0f_restore_artifact_pool.py.
    """
    from routers import backup

    monkeypatch.setattr(backup, "_DBAS_RESTORE_TMP_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def vlc_stream_user_agent(monkeypatch):
    """Legacy probe tests select VLC explicitly; UA resolution has its own coverage."""
    from config import get_settings
    monkeypatch.setattr(get_settings(), "stream_user_agent", "vlc")


def unlimited_probe_stream(prober, stream_id: int, url: str) -> dict:
    """Recorded explicit-zero account + synthetic URL/ID for media/security tests.

    The real policy, route and SSRF checks all run; no admission helper is mocked.
    """
    import json

    account = json.loads((Path(__file__).parent / "fixtures/bd_igqcy/dispatcharr_v0272_m3u_account.json").read_text())
    stream = {"id": stream_id, "url": url, "m3u_account": account["id"]}
    prober.client.get_stream = AsyncMock(return_value=dict(stream))
    prober.client.get_m3u_accounts = AsyncMock(return_value=[account])
    prober.client.get_channel_stats = AsyncMock(return_value={"channels": []})
    return stream


@pytest.fixture(scope="function")
def test_session(test_engine):
    """Create a test database session."""
    # expire_on_commit=False allows accessing object attributes after commit/close
    # This is needed because production code commits and closes the session,
    # but tests need to verify attributes on returned objects
    TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False)
    session = TestSessionLocal()
    yield session
    session.close()


@pytest.fixture(scope="function")
def override_get_session(test_session):
    """
    Fixture that provides a function to override the get_session dependency.
    Use with FastAPI's dependency_overrides.
    """
    def _get_test_session():
        return test_session
    return _get_test_session


@pytest.fixture(scope="function")
async def async_client(test_session, test_engine):
    """
    Create an async test client for the FastAPI app.
    Uses FastAPI's dependency_overrides to inject the test session.
    Also patches database module internals for endpoints that call get_session() directly.
    """
    from httpx import AsyncClient, ASGITransport
    from main import app

    # Override the get_session dependency with a function that yields test_session
    def override_get_session():
        try:
            yield test_session
        finally:
            pass  # Don't close - the test_session fixture handles cleanup

    # Use FastAPI's dependency_overrides
    app.dependency_overrides[database.get_session] = override_get_session

    # Also patch database module internals for endpoints that call get_session() directly
    # (rather than using Depends(get_session))
    original_session_local = database._SessionLocal
    TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False)
    database._SessionLocal = TestSessionLocal

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        # Clear overrides after test
        app.dependency_overrides.clear()
        # Restore original session local
        database._SessionLocal = original_session_local


@pytest.fixture
def non_admin_client(async_client, test_session):
    """An authenticated NON-admin client (auth enabled, require_auth + setup).

    Closes the kgz3k test gap: there was no non-admin fixture, so the
    field-level admin gate on POST /api/settings could only be exercised
    against an admin/auth-disabled caller — a vacuous test. This fixture
    forces auth-ENABLED at the settings router's admin-resolver and binds the
    resolver's ``get_current_user`` to a real, non-admin ``User`` so the
    gate's 403 path actually bites.

    ``routers.settings._resolve_settings_admin`` reads ``get_auth_settings``
    and ``get_current_user`` as module-level names in ``routers.settings``, so
    we patch them there (a direct call, not a FastAPI sub-dependency, so
    ``dependency_overrides`` would NOT apply). Yields the ``AsyncClient``.
    """
    from unittest.mock import AsyncMock, patch
    from models import User

    non_admin = User(
        id=4242,
        username="regular-user",
        is_admin=False,
        is_active=True,
        auth_provider="local",
    )

    auth_patch = patch("routers.settings.get_auth_settings")
    user_patch = patch(
        "routers.settings.get_current_user",
        new=AsyncMock(return_value=non_admin),
    )
    auth_mock = auth_patch.start()
    user_patch.start()
    auth_mock.return_value.require_auth = True
    auth_mock.return_value.setup_complete = True
    try:
        yield async_client
    finally:
        auth_patch.stop()
        user_patch.stop()


@pytest.fixture
def admin_client(async_client, test_session):
    """An authenticated ADMIN client (auth enabled), companion to
    :func:`non_admin_client`.

    Proves the field-level admin gate ALLOWS an admin to change admin-only
    fields when auth is enabled — the positive control for the 403 tests.
    """
    from unittest.mock import AsyncMock, patch
    from models import User

    admin = User(
        id=4243,
        username="admin-user",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )

    auth_patch = patch("routers.settings.get_auth_settings")
    user_patch = patch(
        "routers.settings.get_current_user",
        new=AsyncMock(return_value=admin),
    )
    auth_mock = auth_patch.start()
    user_patch.start()
    auth_mock.return_value.require_auth = True
    auth_mock.return_value.setup_complete = True
    try:
        yield async_client
    finally:
        auth_patch.stop()
        user_patch.stop()


@pytest.fixture
def debug_bundle_admin():
    """Authorize debug-bundle endpoint tests with a stable human principal."""
    from auth.dependencies import require_authenticated_human_admin
    from main import app
    from models import User

    admin = User(
        id=5150,
        username="debug-bundle-admin",
        is_admin=True,
        is_active=True,
        auth_provider="local",
    )
    app.dependency_overrides[require_authenticated_human_admin] = lambda: admin
    try:
        yield admin
    finally:
        app.dependency_overrides.pop(require_authenticated_human_admin, None)


@pytest.fixture
def sample_journal_entry(test_session):
    """Create a sample journal entry for testing."""
    from datetime import datetime
    entry = JournalEntry(
        timestamp=datetime.utcnow(),
        category="channel",
        action="create",
        target_type="channel",
        target_id=1,
        target_name="Test Channel",
        details={"channel_number": 100},
    )
    test_session.add(entry)
    test_session.commit()
    test_session.refresh(entry)
    return entry


@pytest.fixture
def sample_notification(test_session):
    """Create a sample notification for testing."""
    from datetime import datetime
    notification = Notification(
        created_at=datetime.utcnow(),
        category="task",
        title="Test Notification",
        message="This is a test notification",
        level="info",
        is_read=False,
    )
    test_session.add(notification)
    test_session.commit()
    test_session.refresh(notification)
    return notification


@pytest.fixture
def sample_alert_method(test_session):
    """Create a sample alert method for testing."""
    from datetime import datetime
    alert_method = AlertMethod(
        created_at=datetime.utcnow(),
        name="Test Discord",
        method_type="discord",
        enabled=True,
        config={"webhook_url": "https://discord.com/api/webhooks/test"},
        alert_sources=["task_success", "task_failure"],
    )
    test_session.add(alert_method)
    test_session.commit()
    test_session.refresh(alert_method)
    return alert_method


@pytest.fixture(scope="function")
def ci_seed_db(tmp_path):
    """
    Opt-in CI fixture that materializes a tmp SQLite database seeded from
    `tests/fixtures/ci_seed.sql`.

    Yields a tuple of `(engine, session)`. The underlying database file lives
    at `tmp_path / "ecm-test.db"` so the filesystem interaction is exercised
    (matching the CI layout where pytest runs against a tmp SQLite rather
    than an in-memory DB). The in-memory `test_engine`/`test_session`
    fixtures remain the default for speed.

    Usage:
        def test_read_seeded_row(ci_seed_db):
            engine, session = ci_seed_db
            ...
    """
    db_path = tmp_path / "ecm-test.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )
    database.Base.metadata.create_all(bind=engine)

    seed_path = Path(__file__).parent / "fixtures" / "ci_seed.sql"
    seed_sql = seed_path.read_text()
    with engine.begin() as conn:
        for statement in seed_sql.split(";"):
            stripped = statement.strip()
            if not stripped or stripped.upper() in {"BEGIN TRANSACTION", "COMMIT"}:
                continue
            conn.exec_driver_sql(stripped)

    TestSessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=engine,
        expire_on_commit=False,
    )
    session = TestSessionLocal()
    try:
        yield engine, session
    finally:
        session.close()
        database.Base.metadata.drop_all(bind=engine)
        engine.dispose()


# Pytest-asyncio configuration
@pytest.fixture(scope="session")
def event_loop_policy():
    """Use the default event loop policy."""
    import asyncio
    return asyncio.DefaultEventLoopPolicy()


def _shut_down_loop(loop):
    """Close ``loop`` the way ``asyncio.Runner`` does: cancel what is left
    pending, finish async generators and the default executor, then close.
    A loop that is already closed, or still running in another thread, is
    left alone."""
    import asyncio

    if loop.is_closed() or loop.is_running():
        return
    try:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
    finally:
        loop.close()


@pytest.fixture(scope="session", autouse=True)
def _ambient_event_loop():
    """The main thread's current loop outside any one test (bead
    enhancedchannelmanager-9lwaq).

    Class, module and session fixtures run before the per-test loop below
    exists, and some of them drive coroutines with
    ``asyncio.get_event_loop()``. Holding one loop here means they always
    find one, whatever the previous test did to the loop slot. A list, so the
    per-test fixture can replace a loop that something closed.
    """
    import asyncio

    holder = [asyncio.new_event_loop()]
    asyncio.set_event_loop(holder[0])
    yield holder
    asyncio.set_event_loop(None)
    _shut_down_loop(holder[0])


@pytest.fixture(autouse=True)
def _fresh_event_loop(_ambient_event_loop):
    """Give every test its own current event loop, and close it afterwards
    (bead enhancedchannelmanager-9lwaq).

    Many sync tests call ``asyncio.get_event_loop().run_until_complete(...)``.
    ``asyncio.run()`` ends with ``set_event_loop(None)``, after which
    ``get_event_loop()`` raises "There is no current event loop", so one test
    using it used to break every later test of that kind, and which tests
    failed depended on file order. A loop shared across the session also let
    a task one test left pending run inside a later test.

    Async tests are unaffected: pytest-asyncio swaps in its own policy and
    runs them on its own loop.
    """
    import asyncio

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        yield loop
    finally:
        _shut_down_loop(loop)
        if _ambient_event_loop[0].is_closed():
            _ambient_event_loop[0] = asyncio.new_event_loop()
        asyncio.set_event_loop(_ambient_event_loop[0])


@pytest.fixture(autouse=True)
def _backup_temp_locks_released():
    """Fail any test that leaves a backup temp lock held, then release it.

    ``routers.backup._HELD_TEMP_LOCKS`` is process-wide: every scrub copy and
    decrypted restore copy holds an open, flock'ed descriptor there until
    ``_unlink_sqlite_files`` / ``_release_temp_lock`` removes it (bead 4khr9).
    A test that cleaned up with a plain ``Path.unlink()`` left its entry
    behind, and a later test on the same xdist worker that checked the dict
    failed, depending on how xdist split the files (CI run 51341486730).

    This only compares against the entries held when the test began, so it
    never blames a test for another's lock, and it FAILS rather than quietly
    releasing: a production path that returned or raised with a lock still
    held fails whichever test drove it. The release afterwards only keeps one
    leak from cascading into the rest of the worker.
    """
    backup_mod = sys.modules.get("routers.backup")
    before = set(backup_mod._HELD_TEMP_LOCKS) if backup_mod is not None else set()
    yield
    backup_mod = sys.modules.get("routers.backup")
    if backup_mod is None:
        return
    leaked = sorted(set(backup_mod._HELD_TEMP_LOCKS) - before)
    for path in leaked:
        backup_mod._release_temp_lock(Path(path))
    if leaked:
        pytest.fail(
            "backup temp lock(s) left held: %s; remove the copy with "
            "_unlink_sqlite_files or _release_temp_lock" % leaked,
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _dispatcharr_backup_stub(request):
    """Stand in for the Dispatcharr backup risky operations now take first (bead ppx8o).

    A DBAS restore apply and a bulk commit touching 50 or more channels call
    ``dispatcharr_backups.ensure_backup_before``, which asks the connected
    Dispatcharr for a backup and waits for it. Tests of those operations are
    not about the backup, and no test talks to a real Dispatcharr, so every
    test sees an instantly completed backup here (nothing journaled, no
    retention). Tests OF the backup opt out with
    ``@pytest.mark.real_dispatcharr_backup`` and drive the real code against
    a fake client (tests/routers/test_ppx8o_dispatcharr_native_backup.py).
    """
    if request.node.get_closest_marker("real_dispatcharr_backup"):
        yield
        return
    import dispatcharr_backups

    async def _taken(client, *, kind, trigger):
        return {
            "state": "completed", "filename": "dispatcharr-backup-test-stub.zip",
            "size_bytes": 0, "reason": None, "task_id": "00000000-0000-0000-0000-000000000000",
        }

    dispatcharr_backups._coverage.clear()
    with patch.object(dispatcharr_backups, "take_backup_and_wait", side_effect=_taken):
        yield
    dispatcharr_backups._coverage.clear()
