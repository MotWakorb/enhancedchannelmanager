"""Build-identity arguments come after every layer that does not need them.

``GIT_COMMIT`` changes on every commit, and ``ECM_VERSION`` and
``RELEASE_CHANNEL`` change between builds of the same tree. BuildKit puts a
stage's build arguments and ENV values into the environment of every later
RUN, so declaring them early makes each later RUN miss the cache, and every
layer built on that RUN misses with it. Declared after the last RUN and
COPY --from of the final stage, they still set the image config ENV that
``scripts/check_publish.py`` reads, without invalidating any build layer.

Stages are parsed with the same parser that enforces the reviewed recipe pin
in ``scripts/generate_sbom.py``.
"""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
IDENTITY = ("GIT_COMMIT", "ECM_VERSION", "RELEASE_CHANNEL")
FINAL_ARGS = ["GIT_COMMIT=unknown", "ECM_VERSION=unknown", "RELEASE_CHANNEL=latest"]
FINAL_ENV = "GIT_COMMIT=$GIT_COMMIT ECM_VERSION=$ECM_VERSION RELEASE_CHANNEL=$RELEASE_CHANNEL"
RECIPES = ("Dockerfile", "docker/alpine-native/Dockerfile.candidate")
REFERENCE = re.compile(r"\$\{?(?:" + "|".join(IDENTITY) + r")\b")


def _load_stages():
    spec = importlib.util.spec_from_file_location(
        "generate_sbom_for_identity_order", ROOT / "scripts/generate_sbom.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._docker_stages


_docker_stages = _load_stages()


def _declares(kind: str, args: str) -> bool:
    """ARG or ENV that sets any build-identity name (either ENV syntax)."""
    if kind == "ARG":
        return args.split("=", 1)[0] in IDENTITY
    if kind == "ENV":
        tokens = args.split()
        if "=" not in tokens[0]:
            return tokens[0] in IDENTITY
        return any(token.split("=", 1)[0] in IDENTITY for token in tokens)
    return False


def _copies_from_stage(args: str) -> bool:
    """True when any leading COPY flag is --from=, in any flag order."""
    for token in args.split():
        if not token.startswith("--"):
            return False
        if token.startswith("--from="):
            return True
    return False


def _violations(text: str, source: str) -> list[str]:
    problems = []
    for stage in _docker_stages(text, source):
        name = stage["alias"] or "final stage"
        instructions = stage["instructions"]
        first = next(
            (i for i, (kind, args, _line) in enumerate(instructions) if _declares(kind, args)),
            None,
        )
        if first is None:
            continue
        for kind, args, line in instructions[:first]:
            if REFERENCE.search(args):
                problems.append(
                    f"{name} line {line}: {kind} references a build-identity value "
                    "before its declaration"
                )
        for kind, args, line in instructions[first:]:
            if kind in {"RUN", "ADD"} or (kind == "COPY" and _copies_from_stage(args)):
                problems.append(f"{name} line {line}: {kind} after the build-identity declarations")
            elif kind == "COPY" and REFERENCE.search(args):
                problems.append(f"{name} line {line}: COPY uses a build-identity value")
    return problems


@pytest.mark.parametrize("recipe", RECIPES)
def test_build_identity_is_declared_after_every_cacheable_layer(recipe):
    assert _violations((ROOT / recipe).read_text(), recipe) == []


@pytest.mark.parametrize("recipe", RECIPES)
def test_final_stage_still_sets_the_build_identity_environment(recipe):
    final = _docker_stages((ROOT / recipe).read_text(), recipe)[-1]
    assert final["alias"] == "application-candidate"
    pairs = [(kind, args) for kind, args, _line in final["instructions"]]
    assert [args for kind, args in pairs if kind == "ARG"] == FINAL_ARGS
    assert [args for kind, args in pairs if kind == "ENV" and _declares(kind, args)] == [FINAL_ENV]
    assert pairs.index(("ENV", FINAL_ENV)) > max(pairs.index(("ARG", arg)) for arg in FINAL_ARGS)


@pytest.mark.parametrize(
    ("instruction", "message"),
    [
        ("RUN true", "RUN after"),
        ("COPY --from=python-builder /opt/venv /tmp/venv", "COPY after"),
        ("COPY --link --from=python-builder /opt/venv /tmp/venv", "COPY after"),
        ("COPY --chown=appuser --from=python-builder /opt/venv /tmp/venv", "COPY after"),
        ("COPY backend/${GIT_COMMIT} /tmp/", "COPY uses"),
    ],
)
def test_a_layer_after_the_declarations_is_rejected(instruction, message):
    recipe = (ROOT / RECIPES[1]).read_text().rstrip("\n") + "\n" + instruction + "\n"
    problems = _violations(recipe, "mutant")
    assert any(message in problem for problem in problems), problems


def test_an_add_layer_is_refused_by_the_parser_itself():
    # ADD was once caught here as a layer after the declarations; the SBOM
    # parser's fail-closed policy (enhancedchannelmanager-uzt5e) now refuses
    # ADD anywhere in a recipe, which is stricter.
    recipe = (ROOT / RECIPES[1]).read_text().rstrip("\n") + "\nADD backend/ /tmp/backend/\n"
    with pytest.raises(Exception, match="unsupported instruction ADD"):
        _violations(recipe, "mutant")


def test_a_reference_before_the_declarations_is_rejected():
    original = (ROOT / RECIPES[1]).read_text()
    mutant = original.replace("WORKDIR /app\n", "WORKDIR /app\nLABEL commit=$GIT_COMMIT\n", 1)
    assert mutant != original
    problems = _violations(mutant, "mutant")
    assert any("references a build-identity value" in problem for problem in problems), problems
