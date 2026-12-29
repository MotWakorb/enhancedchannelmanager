"""Native migration evidence cannot publish or masquerade as final acceptance."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def test_native_evidence_uses_real_hosts_and_no_publication_or_required_check_aliases():
    path = ROOT / ".github/workflows/alpine-native.yml"
    text = path.read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert workflow["permissions"] == {"contents": "read"}
    assert "${{ github.sha }}" in workflow["concurrency"]["group"]
    # Bead fvbx4: FFmpeg is Alpine's package; no owned codec/JPEG XL/FFmpeg
    # build, codec matrix or FFmpeg evidence context remains.
    assert "run_alpine_codec_matrix.py" not in text
    assert "Dockerfile.packages" in text
    for retired in [
        "ffmpeg-evidence",
        "codec-evidence",
        "jxl-evidence",
        "ffmpeg-cache",
        # The owned librsvg security component is removed (bead zazmk.3).
        "security-evidence",
        "security-cache",
        "Dockerfile.security-libraries",
        # The owned gosu and its Go toolchain are removed (bead zazmk.2):
        # Alpine's signed su-exec package drops privileges instead.
        "gosu",
        "Dockerfile.gosu",
        "gosu-evidence",
        "Alpine Go",
    ]:
        assert retired not in text, retired
    assert "--build-context resdet-evidence=" in text
    assert "Dockerfile.resdet" in text
    assert 'tar -C "$RUNNER_TEMP/alpine-evidence" -czf' in text
    assert "path: ${{ runner.temp }}/alpine-native-${{ matrix.arch }}.tar.gz" in text
    job = workflow["jobs"]["native-components"]
    assert job["strategy"]["matrix"]["include"] == [
        {"arch": "amd64", "machine": "x86_64", "runner": "ubuntu-24.04"},
        {"arch": "arm64", "machine": "aarch64", "runner": "ubuntu-24.04-arm"},
    ]
    assert "not final-image acceptance" in job["name"]
    assert 'test "$(uname -m)" = "$EXPECTED_MACHINE"' in text
    assert (
        "setup-qemu" not in text
        and "docker push" not in text
        and "packages: write" not in text
    )
    assert (
        "Backend Tests" not in text
        and "Frontend Tests" not in text
        and "CodeQL Analysis" not in text
    )
    steps = job["steps"]
    assert all(
        re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])
        for step in steps
        if "uses" in step
    )
    assert {
        name
        for name in [
            "Dockerfile.codecs",
            "Dockerfile.security-libraries",
            "Dockerfile.libjxl",
            "Dockerfile.ffmpeg",
            "Dockerfile.gosu",
        ]
        if name in text
    } == set()
    assert not (ROOT / ".github/workflows/codec2-numeric-diagnostic.yml").exists()


def test_native_compilation_runs_only_on_manual_dispatch():
    # 1bg2c (policy decision of 2026-11-28): the job was red on every PR once the
    # pinned original artifacts expired; it now runs only when dispatched.
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert workflow["on"] == {"workflow_dispatch": ""}
    assert set(workflow["jobs"]) == {"native-components"}
    job = workflow["jobs"]["native-components"]
    # Artifact downloads were the only reason for actions: read.
    assert job["permissions"] == {"contents": "read"}
    assert "if" not in job


RETIRED_BASELINE_FILES = (
    "scripts/fetch_original_baseline.py",
    "scripts/prepare_alpine_baseline.py",
    "scripts/compare_alpine_baseline.py",
    "docker/alpine-native/original-baselines.json",
    "docker/alpine-native/Dockerfile.baseline",
)


def test_expired_original_baseline_comparison_stays_retired():
    # 1bg2c: the original-baseline comparison depended on Actions artifacts
    # that expired; the PO retired it rather than re-pinning new copies.
    text = (ROOT / ".github/workflows/alpine-native.yml").read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    commands = "\n".join(
        step.get("run", "")
        for job in workflow["jobs"].values()
        for step in job["steps"]
    )
    for retired in RETIRED_BASELINE_FILES:
        assert retired not in commands, retired
        assert not (ROOT / retired).exists(), retired
    for marker in (
        "historical_package_diagnostic",
        "GH_TOKEN",
        "actions/artifacts",
        "verify-loaded",
        "paired-packages",
        "current-original",
        "retained-original-image-",
        "alpine-original-baseline-",
    ):
        assert marker not in text, marker


def test_full_application_candidate_uses_current_components_and_retains_real_gate_failures():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["native-components"]["steps"]
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "--file docker/alpine-native/Dockerfile.candidate" in commands
    assert (
        '--build-context native-packages="$RUNNER_TEMP/alpine-evidence/packages"'
        in commands
    )
    # BusyBox is Alpine's signed package (bead zazmk.1): no owned build/context.
    assert "busybox" not in commands
    assert '--build-context proof-wheels="$RUNNER_TEMP/application-wheels"' in commands
    assert "prepare_musllinux_wheels.py" in commands
    assert (
        "scripts/native_image_gate.py" in commands
        and "--phase bootstrap" in commands
        and "--phase runtime" in commands
    )
    runtime = next(step for step in steps if "--phase runtime" in step.get("run", ""))
    assert "steps.application-candidate.outcome == 'success'" in runtime["if"]
    assert "continue-on-error" not in runtime
    assert "|| true" not in runtime["run"]
    assert commands.index("verify_alpine_application_source.py") < commands.index(
        "prepare_alpine_native_cache.py"
    )
    assert "application/runtime-inventory.json" in commands
    assert "--pull never --network none --read-only --cap-drop ALL" in commands


def test_external_source_gate_rechecks_actual_immutable_image_without_replacing_the_full_gate():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["native-components"]["steps"]
    source = next(
        step
        for step in steps
        if "verify_alpine_external_sources" in step.get("run", "")
    )
    command = source["run"]
    assert "application/external-sources.json" in command
    assert "--pull never --network none --read-only --cap-drop ALL" in command
    assert 'Path("/lib/apk/db/installed").read_text()' in command
    assert '"/sbin/apk","query","--from","installed"' in command
    assert "/usr/share/ecm/sources/apk" in command
    assert "continue-on-error" not in source and "|| true" not in command
    runtime = next(step for step in steps if "--phase runtime" in step.get("run", ""))
    assert "always()" in runtime["if"] and "continue-on-error" not in runtime


def test_python_base_source_gate_compares_live_installed_files_not_just_preparation_status():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["native-components"]["steps"]
    source = next(s for s in steps if "verify_alpine_python_base" in s.get("run", ""))
    command = source["run"]
    assert "--pull never --network none --read-only --cap-drop ALL" in command
    assert "--user 1000:1000" in command
    assert "/usr/share/ecm/sources/python-base" in command and 'Path("/")' in command
    assert "application/python-base-sources.json" in command
    assert "continue-on-error" not in source and "|| true" not in command


def test_rust_source_gate_reauthenticates_live_subject_and_selected_installed_elfs():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["native-components"]["steps"]
    source = next(s for s in steps if "verify_alpine_rust_sources" in s.get("run", ""))
    command = source["run"]
    assert "--pull never --network none --read-only --cap-drop ALL" in command
    assert "--user 1000:1000" in command
    assert (
        'Path("/lib/apk/db/installed").read_text()' in command
        and '"/sbin/apk","query","--from","installed"' in command
    )
    assert (
        "/usr/share/ecm/sources/rust" in command
        and "/usr/share/ecm/sources/apk" in command
        and 'Path("/")' in command
    )
    assert "application/rust-sources.json" in command
    assert "continue-on-error" not in source and "|| true" not in command


def test_owned_consumer_uses_trusted_readonly_checkout_and_immutable_image_before_full_gate():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["native-components"]["steps"]
    source = next(s for s in steps if "verify_alpine_owned_sources" in s.get("run", ""))
    command = source["run"]
    assert "image=$(jq -er '.[0].Id'" in command
    assert (
        '--mount type=bind,src="$GITHUB_WORKSPACE/scripts",dst=/proof/scripts,readonly'
        in command
    )
    assert '--entrypoint /usr/local/bin/python "$image" -B -I -c' in command
    assert 'sys.path.insert(0,"/proof/scripts")' in command
    assert "application/owned-sources.json" in command
    assert "--user 1000:1000" in command
    assert "--pull never --network none --read-only --cap-drop ALL" in command
    assert "continue-on-error" not in source and "|| true" not in command
    # Reuse an existing verifier step without changing reviewed control indices.
    # Do not put this into application-candidate: failures must not skip full gate.
    assert (
        "verify_alpine_external_sources" in command
        and source.get("id") != "application-candidate"
    )
    runtime = next(s for s in steps if "--phase runtime" in s.get("run", ""))
    assert steps.index(source) < steps.index(runtime)
    assert "always()" in runtime["if"] and "continue-on-error" not in runtime


def test_gnu_source_delivery_and_final_wheel_consumer_do_not_replace_the_aggregate_gate():
    workflow = yaml.load(
        (ROOT / ".github/workflows/alpine-native.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["native-components"]["steps"]
    preparation = next(
        s for s in steps if "prepare_musllinux_gnu_sources.py" in s.get("run", "")
    )
    assert "--receipt-file" in preparation["run"]
    build = next(s for s in steps if s.get("id") == "application-candidate")
    assert '--build-context gnu-sources="$RUNNER_TEMP/gnu-sources"' in build["run"]
    gate = next(s for s in steps if "verify_alpine_wheel_sources" in s.get("run", ""))
    assert "image=$(jq -er '.[0].Id'" in gate["run"]
    assert (
        '--mount type=bind,src="$GITHUB_WORKSPACE/scripts",dst=/proof/scripts,readonly'
        in gate["run"]
    )
    assert '--entrypoint /usr/local/bin/python "$image" -B -I -c' in gate["run"]
    assert (
        "--user 1000:1000" in gate["run"]
        and "--read-only --cap-drop ALL" in gate["run"]
    )
    assert "application/wheel-sources.json" in gate["run"]
    assert "continue-on-error" not in gate and "|| true" not in gate["run"]
    runtime = next(s for s in steps if "--phase runtime" in s.get("run", ""))
    assert (
        steps.index(preparation)
        < steps.index(build)
        < steps.index(gate)
        < steps.index(runtime)
    )
    assert "always()" in runtime["if"] and "continue-on-error" not in runtime
