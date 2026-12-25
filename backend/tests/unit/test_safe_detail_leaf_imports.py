"""safe_detail stays a leaf, and its callers reach it without stream_prober.

Beads 54kos and sfmql. The alert methods, the cloud upload check and the probe
tasks used to import ``log_safe_detail`` from ``stream_prober`` inside a
function, which closed an import cycle through ``stream_prober``'s own
imports. They now import it from ``safe_detail`` at module top, and
``stream_prober`` re-exports the same objects.
"""

import ast
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]

# A leaf imports the standard library and the security package, nothing else:
# any other ECM module reaches config, and config reaches the callers. CodeQL
# counts an import inside a function as an edge too, so the walk below does.
LEAF_MODULES = ("safe_detail.py", "security/ssrf.py", "security/stream_outbound.py")
THIRD_PARTY_ALLOWED = {"anyio", "httpx", "aiohttp"}

CALLERS = (
    "alert_methods_webhook.py",
    "alert_methods_ntfy.py",
    "cloud_storage/upload_security.py",
    "tasks/black_screen_scan.py",
    "tasks/playback_probe.py",
)


def _imports(path: Path) -> list[tuple[str, list[str], bool]]:
    """(module, names, at_module_top) for every import in ``path``."""
    tree = ast.parse(path.read_text())
    top = {id(node) for node in tree.body}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.module, [a.name for a in node.names], id(node) in top))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, [], id(node) in top))
    return found


@pytest.mark.parametrize("relative", LEAF_MODULES)
def test_leaf_imports_only_the_standard_library_and_the_security_package(relative):
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    outside = sorted(
        module
        for module, _names, _top in _imports(BACKEND / relative)
        if module.split(".")[0] not in stdlib | THIRD_PARTY_ALLOWED
        and module.split(".")[0] != "security"
    )
    assert outside == [], outside
    # Third-party packages are not ECM modules, so they cannot close a cycle;
    # safe_detail itself needs none.
    if relative == "safe_detail.py":
        assert not [
            m for m, _names, _top in _imports(BACKEND / relative)
            if m.split(".")[0] in THIRD_PARTY_ALLOWED
        ]


def test_the_walk_sees_an_import_inside_a_function():
    # stream_user_agent reads config only inside a function; a top-level-only
    # walk would miss the edge that made the first safe_detail cyclic.
    nested = [
        module for module, _names, top in _imports(BACKEND / "stream_user_agent.py")
        if module == "config" and not top
    ]
    assert nested == ["config"]


def test_stream_user_agent_error_is_the_leaf_class():
    import safe_detail
    import stream_user_agent

    assert stream_user_agent.StreamUserAgentError is safe_detail.StreamUserAgentError
    assert safe_detail.StreamUserAgentError in safe_detail.OPERATOR_SAFE_EXCEPTION_TYPES


@pytest.mark.parametrize("relative", CALLERS)
def test_caller_takes_log_safe_detail_from_safe_detail_at_module_top(relative):
    imports = _imports(BACKEND / relative)
    from_stream_prober = [
        names for module, names, _top in imports
        if module == "stream_prober"
        and {"log_safe_detail", "operator_safe_detail"} & set(names)
    ]
    assert from_stream_prober == []
    assert any(
        module == "safe_detail" and "log_safe_detail" in names and top
        for module, names, top in imports
    )


@pytest.mark.parametrize(
    "relative", ["alert_methods_webhook.py", "alert_methods_ntfy.py", "cloud_storage/upload_security.py"]
)
def test_destination_check_modules_do_not_import_stream_prober(relative):
    assert not [m for m, _names, _top in _imports(BACKEND / relative) if m == "stream_prober"]


def test_stream_prober_re_exports_the_same_objects():
    import safe_detail
    import stream_prober

    for name in (
        "OPERATOR_SAFE_EXCEPTION_TYPES",
        "SSRF_REFUSAL_OPERATOR_TEXT",
        "ProbeNetworkRouteError",
        "ProbeRelayPolicyError",
        "ProbeStreamContentError",
        "ResolutionDetectionError",
        "log_safe_detail",
        "operator_safe_detail",
    ):
        assert getattr(stream_prober, name) is getattr(safe_detail, name), name
