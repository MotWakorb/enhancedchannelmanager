"""bead enhancedchannelmanager-097r7: one test's registered tasks do not reach the next.

The task registry is process-wide. Creating a sync target registers a
``dbas_sync_<id>`` task class at runtime, so any later test that enumerated the
registry saw it, and passed or failed by test order. The autouse
``_isolate_task_registry`` fixture in tests/conftest.py snapshots the registry
before each test and restores it afterwards, through the helpers tested here.

One registration has to survive the restore: a task class registered by
``@register_task`` when a test first imports ``tasks``. The module is then
cached, so the decorator never runs again, and dropping the entry would empty
the registry for the rest of the process.
"""

import sys

import pytest

from task_registry import TaskRegistry, get_registry
from task_scheduler import TaskScheduler
from tests._task_registry_isolation import (
    is_import_time_registration,
    restore_registry,
    snapshot_registry,
)


class _Stub(TaskScheduler):
    task_id = "stub_097r7"
    task_name = "Stub"
    task_description = "Stub"

    async def execute(self):  # pragma: no cover - never run
        raise AssertionError


def _dynamic(task_id: str) -> type:
    """A class built the way tasks.dbas_sync.make_sync_task_class builds one."""
    return type("Dynamic%s" % task_id, (_Stub,), {"task_id": task_id})


def test_a_task_registered_during_the_test_is_removed():
    registry = TaskRegistry()
    registry.register(_dynamic("before"))
    saved = snapshot_registry(registry)

    registry.register(_dynamic("dbas_sync_7"))
    registry.get_task_instance("dbas_sync_7")
    restore_registry(registry, saved)

    assert registry.list_task_ids() == ["before"]
    assert registry.get_task_class("dbas_sync_7") is None
    assert "dbas_sync_7" not in registry._instances


def test_a_task_removed_or_replaced_during_the_test_comes_back():
    registry = TaskRegistry()
    original, other = _dynamic("kept"), _dynamic("gone")
    registry.register(original)
    registry.register(other)
    saved = snapshot_registry(registry)

    registry.register(_dynamic("kept"))  # replaced
    registry.unregister("gone")
    restore_registry(registry, saved)

    assert registry.get_task_class("kept") is original
    assert registry.get_task_class("gone") is other


def test_instances_and_the_initialised_flag_are_restored():
    registry = TaskRegistry()
    registry.register(_dynamic("t"))
    before = registry.get_task_instance("t")
    saved = snapshot_registry(registry)

    registry._instances["t"] = object()
    registry._initialized = True
    restore_registry(registry, saved)

    assert registry.get_task_instance("t") is before
    assert registry._initialized is False


def test_a_task_class_registered_at_import_survives():
    """The ``import tasks`` inside a test case."""
    import tasks.journal_noise_purge as module

    registry = TaskRegistry()
    saved = snapshot_registry(registry)
    registry.register(module.JournalNoisePurgeTask)
    restore_registry(registry, saved)

    assert registry.get_task_class("journal_noise_purge") is module.JournalNoisePurgeTask


@pytest.mark.parametrize(
    "cls",
    [
        _Stub,  # a module-level class, but in a test module
        _dynamic("dbas_sync_3"),  # built at runtime, not a module attribute
    ],
    ids=["test-module-class", "runtime-class"],
)
def test_classes_that_are_not_import_time_registrations(cls):
    assert not is_import_time_registration(cls)


def test_the_application_task_classes_are_import_time_registrations():
    import tasks  # noqa: F401 - registers every task class

    for task_id in get_registry().list_task_ids():
        cls = get_registry().get_task_class(task_id)
        assert is_import_time_registration(cls), task_id


def test_a_per_target_sync_class_is_not_an_import_time_registration():
    from tasks.dbas_sync import make_sync_task_class

    cls = make_sync_task_class(5, "five")
    assert cls.__module__ in sys.modules
    assert not is_import_time_registration(cls)


class TestTheAutouseFixtureRestoresTheSharedRegistry:
    """Two tests in order, the way the leak happened. The second sees only
    what the first found, with the first's runtime registration gone."""

    seen: dict = {}

    def test_1_registers_a_per_target_task(self):
        from tasks.dbas_sync import make_sync_task_class

        TestTheAutouseFixtureRestoresTheSharedRegistry.seen["before"] = set(
            get_registry().list_task_ids()
        )
        get_registry().register(make_sync_task_class(97, "leak"))
        assert get_registry().is_registered("dbas_sync_97")

    def test_2_does_not_see_it(self):
        if "before" not in self.seen:
            pytest.skip("runs only after test_1 in the same process")
        assert not get_registry().is_registered("dbas_sync_97")
        assert set(get_registry().list_task_ids()) == self.seen["before"]
