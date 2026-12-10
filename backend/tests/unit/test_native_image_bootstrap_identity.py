"""PID 1 must be the exec'd uvicorn with exactly the requested identity.

Bead enhancedchannelmanager-zazmk.2 replaced gosu with Alpine's su-exec. Both
exec in place, so the container's PID 1 is uvicorn itself, and neither adds a
supplementary group beyond the target gid (su-exec lists the primary gid
there; gosu listed none). The native image gate's bootstrap check runs this
inside the real container; these tests drive it with recorded /proc text.
"""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

UVICORN = (
    b"/opt/venv/bin/python\x00/opt/venv/bin/uvicorn\x00main:app\x00--workers\x001\x00"
    b"--host\x000.0.0.0\x00--port\x006100\x00"
)


def _status(uid=1000, gid=1000, groups="1000"):
    return (
        "Name:\tuvicorn\n"
        f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
        f"Gid:\t{gid}\t{gid}\t{gid}\t{gid}\n"
        f"Groups:\t{groups} \n"
    )


@pytest.fixture
def bootstrap():
    spec = importlib.util.spec_from_file_location(
        "bootstrap_checks", ROOT / "tests/native_image/bootstrap_checks.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "uid,gid,groups",
    [
        (1000, 1000, "1000"),  # su-exec appuser
        (1000, 1000, ""),  # gosu appuser (historical)
        (1571, 1572, "1572"),  # su-exec after PUID/PGID remap
    ],
)
def test_exec_d_uvicorn_with_the_requested_identity_passes(bootstrap, uid, gid, groups):
    result = bootstrap.pid1_identity(_status(uid, gid, groups), UVICORN, uid, gid)
    assert result == {"pid1": "uvicorn", "groups": [int(g) for g in groups.split()]}


@pytest.mark.parametrize(
    "status,cmdline,message",
    [
        (_status(uid=0), UVICORN, "PID 1 UID mismatch"),
        (_status(gid=0), UVICORN, "PID 1 GID mismatch"),
        (_status(groups="1000 0"), UVICORN, "supplementary group"),
        (_status(groups="1000 2345"), UVICORN, "supplementary group"),
        (
            _status(),
            b"/sbin/su-exec\x00appuser\x00/opt/venv/bin/uvicorn\x00main:app\x00",
            "PID 1 is not the exec'd uvicorn",
        ),
        (
            _status(),
            b"/bin/sh\x00/app/entrypoint.sh\x00",
            "PID 1 is not the exec'd uvicorn",
        ),
    ],
)
def test_wrong_identity_wrapper_or_extra_group_fails(bootstrap, status, cmdline, message):
    with pytest.raises(AssertionError, match=message):
        bootstrap.pid1_identity(status, cmdline, 1000, 1000)
