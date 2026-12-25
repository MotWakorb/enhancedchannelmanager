"""safe_detail stays a leaf, and its callers reach it without stream_prober.

Beads 54kos and sfmql. The alert methods, the cloud upload check and the probe
tasks used to import ``log_safe_detail`` from ``stream_prober`` inside a
function, which closed an import cycle through ``stream_prober``'s own
imports. They now import it from ``safe_detail`` at module top, and
``stream_prober`` re-exports the same objects.
"""

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]

# What the leaf may import from the backend: the outbound policy modules and
# the user-agent error. Anything else could reach back into a caller.
LEAF_ALLOWED_BACKEND_IMPORTS = {"security", "security.ssrf", "security.stream_outbound", "stream_user_agent"}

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


def _backend_module(name: str) -> bool:
    first = name.split(".")[0]
    return (BACKEND / f"{first}.py").is_file() or (BACKEND / first).is_dir()


def test_safe_detail_imports_only_the_outbound_policy_and_user_agent_modules():
    backend_imports = {
        module for module, _names, _top in _imports(BACKEND / "safe_detail.py")
        if _backend_module(module)
    }
    assert backend_imports <= LEAF_ALLOWED_BACKEND_IMPORTS, backend_imports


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
