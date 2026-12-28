"""Snapshot and restore the process-wide task registry around a test.

Bead enhancedchannelmanager-097r7. Creating a sync target registers a
``dbas_sync_<id>`` task class at runtime (``tasks.dbas_sync``), and the
registry is one object for the whole test process, so a test that enumerated
it saw whatever earlier tests had left there. tests/conftest.py's autouse
``_isolate_task_registry`` fixture calls these helpers around every test.

What ``restore_registry`` keeps that the snapshot did not hold: a task class
registered by ``@register_task`` because the test imported its module for the
first time. That module stays cached, so its decorator never runs again;
dropping the entry would leave the task unregistered for the rest of the run.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import NamedTuple

_TESTS_DIR = Path(__file__).resolve().parent


class RegistrySnapshot(NamedTuple):
    tasks: dict
    instances: dict
    initialized: bool


def snapshot_registry(registry) -> RegistrySnapshot:
    return RegistrySnapshot(
        dict(registry._tasks), dict(registry._instances), registry._initialized
    )


def is_import_time_registration(task_class) -> bool:
    """Whether ``task_class`` is an application module's top-level class.

    That is what ``@register_task`` decorates. A class built at runtime (the
    per-target sync tasks) is not an attribute of its module, and a class in a
    test module is a test's own fixture.
    """
    module = sys.modules.get(getattr(task_class, "__module__", ""))
    module_file = getattr(module, "__file__", None)
    if module is None or module_file is None:
        return False
    if getattr(module, task_class.__name__, None) is not task_class:
        return False
    return _TESTS_DIR not in Path(module_file).resolve().parents


def restore_registry(registry, saved: RegistrySnapshot) -> None:
    """Put back what ``saved`` held, plus any import-time registrations."""
    imported = {
        task_id: task_class
        for task_id, task_class in registry._tasks.items()
        if task_id not in saved.tasks and is_import_time_registration(task_class)
    }
    instances = dict(saved.instances)
    instances.update(
        (task_id, registry._instances[task_id])
        for task_id in imported
        if task_id in registry._instances
    )
    registry._tasks.clear()
    registry._tasks.update(saved.tasks)
    registry._tasks.update(imported)
    registry._instances.clear()
    registry._instances.update(instances)
    registry._initialized = saved.initialized
