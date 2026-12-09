"""Alpine's packaged FFmpeg against the recorded original owned corpus.

PO decision 2026-12-09 (bead enhancedchannelmanager-fvbx4): ECM installs Alpine
v3.24's signed ``ffmpeg`` package (8.1.4-r0 or later) instead of its own build.
The corpus still requires every capability the owned build had, except the
documented accepted losses, and still compares decoded frames exactly.
"""

import gzip
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
CATEGORIES = {"encoders", "decoders", "demuxers", "muxers", "filters", "protocols"}
ACCEPTED_LOSSES = {
    "encoders": {
        "hap",
        "libcodec2",
        "libgsm",
        "libgsm_ms",
        "libopenjpeg",
        "libshine",
        "libspeex",
        "libtwolame",
    },
    "decoders": {"libcodec2", "libgsm", "libgsm_ms", "librsvg", "libspeex"},
    "demuxers": {"libgme"},
    "muxers": set(),
    "filters": set(),
    "protocols": set(),
}


@pytest.fixture
def verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_alpine_ffmpeg", ROOT / "scripts/verify_alpine_ffmpeg.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def original():
    """Recorded original owned-build outputs (identical on both architectures)."""
    data = (
        ROOT / "docs/design/evidence/stable-alpine-native-original-arm64-20261109.json.gz"
    ).read_bytes()
    assert (
        hashlib.sha256(data).hexdigest()
        == "1f78673968199bf91cbf3ad06ddcea30a9babef19669606bd5e1e5b3d190dda3"
    )
    return json.loads(gzip.decompress(data))["media"]


def test_reference_is_pinned_and_names_the_alpine_package_floor(verifier):
    reference = verifier.load_reference()
    assert reference["schema_version"] == 2
    assert reference["provider"]["package"] == "ffmpeg"
    assert reference["provider"]["origin"] == "ffmpeg"
    assert reference["provider"]["minimum_version"] == "8.1.4-r0"
    assert set(reference["required_capabilities"]) == CATEGORIES
    assert set(reference["frames"]) == {"synthetic.jxl", "synthetic.mod"}
    assert set(reference["accepted_frame_losses"]) == {
        "synthetic.c2",
        "synthetic.svg",
        "synthetic.vgm",
    }
    assert all(reason for reason in reference["accepted_frame_losses"].values())


def test_reference_identity_change_is_refused(verifier, tmp_path, monkeypatch):
    changed = tmp_path / "ffmpeg-baseline.json"
    document = json.loads(
        (ROOT / "docker/alpine-native/ffmpeg-baseline.json").read_text()
    )
    document["required_capabilities"]["decoders"].remove("h264")
    changed.write_text(json.dumps(document))
    monkeypatch.setattr(verifier, "REFERENCE", changed)
    with pytest.raises(verifier.VerificationError, match="reference identity"):
        verifier.load_reference()


def test_accepted_capability_losses_are_exactly_the_po_list(verifier):
    reference = verifier.load_reference()
    assert {
        kind: set(names)
        for kind, names in reference["accepted_capability_losses"].items()
    } == ACCEPTED_LOSSES
    assert all(
        reason
        for names in reference["accepted_capability_losses"].values()
        for reason in names.values()
    )


def test_required_capabilities_are_every_original_owned_one_but_accepted_losses(
    verifier, original
):
    """Not weakened: everything the owned build had, minus only the PO list."""
    reference = verifier.load_reference()
    for kind in CATEGORIES:
        owned = verifier.listing_names(kind, original["capabilities"][kind])
        assert ACCEPTED_LOSSES[kind] <= owned, kind
        assert set(reference["required_capabilities"][kind]) == (
            owned - ACCEPTED_LOSSES[kind]
        ), kind
    assert len(reference["required_capabilities"]["decoders"]) == 519


def test_listing_parser_reads_real_registrations_not_legend_lines(verifier, original):
    decoders = verifier.listing_names("decoders", original["capabilities"]["decoders"])
    assert {"h264", "hevc", "aac", "libdav1d", "libjxl"} <= decoders
    assert "=" not in decoders and "------" not in decoders
    protocols = verifier.listing_names(
        "protocols", original["capabilities"]["protocols"]
    )
    assert {"input:https", "input:crypto", "output:http"} <= protocols
    with pytest.raises(verifier.VerificationError, match="listing"):
        verifier.listing_names("decoders", "no separator line\n V....D h264 H.264\n")


def test_missing_required_capability_fails_but_alpine_additions_do_not(
    verifier, original
):
    reference = verifier.load_reference()
    listings = dict(original["capabilities"])
    # Additions in Alpine's build (VA-API, Vulkan, devices) are not losses.
    listings["decoders"] += " V....D h264_qsv             H264 QSV wrapper\n"
    result = verifier.validate_capabilities(listings, reference)
    assert "h264_qsv" in result["decoders"]["additional"]
    assert result["decoders"]["required"] == 519
    without_h264 = listings["decoders"].replace(" VFS..D h264 ", " VFS..D h264x ")
    assert without_h264 != listings["decoders"]
    with pytest.raises(verifier.VerificationError, match="decoders: h264$"):
        verifier.validate_capabilities({**listings, "decoders": without_h264}, reference)
    with pytest.raises(verifier.VerificationError, match="listing"):
        verifier.validate_capabilities(
            {k: v for k, v in listings.items() if k != "protocols"}, reference
        )


def test_mod_frames_are_unchanged_from_the_original_owned_build(verifier, original):
    reference = verifier.load_reference()
    normalized = verifier.normalize_frames(original["frames"]["synthetic.mod"])
    assert "#software:" not in normalized
    assert reference["frames"]["synthetic.mod"] == verifier.digest(normalized.encode())
    # The only difference the Alpine 8.1.4 build makes is the Lavf identity line.
    alpine = original["frames"]["synthetic.mod"].replace(
        "#software: Lavf62.12.103", "#software: Lavf62.12.104"
    )
    verifier.validate_frames({"synthetic.mod": alpine}, reference, ["synthetic.mod"])


def test_frame_comparison_is_exact_except_the_lavf_identity_line(verifier, original):
    reference = verifier.load_reference()
    frames = original["frames"]["synthetic.mod"]
    data_line = next(
        line for line in frames.splitlines() if line and not line.startswith("#")
    )
    changed = frames.replace(data_line, data_line[:-1] + "0", 1)
    assert changed != frames
    with pytest.raises(verifier.VerificationError, match="frames"):
        verifier.validate_frames({"synthetic.mod": changed}, reference, ["synthetic.mod"])
    with pytest.raises(verifier.VerificationError, match="frames"):
        verifier.validate_frames(
            {"synthetic.mod": frames.replace("#tb 0:", "#tb 1:")},
            reference,
            ["synthetic.mod"],
        )


def test_jxl_is_rebaselined_because_owned_libjxl_0_12_bytes_are_an_accepted_loss(
    verifier, original
):
    reference = verifier.load_reference()
    owned = verifier.digest(
        verifier.normalize_frames(original["frames"]["synthetic.jxl"]).encode()
    )
    assert reference["frames"]["synthetic.jxl"] != owned
    assert "0.11" in reference["frame_provenance"]["synthetic.jxl"]
    with pytest.raises(verifier.VerificationError, match="frames"):
        verifier.validate_frames(
            {"synthetic.jxl": original["frames"]["synthetic.jxl"]},
            reference,
            ["synthetic.jxl"],
        )


def test_fixture_and_adapter_identities_are_pinned(verifier):
    for name, expected in verifier.FIXTURE_HASHES.items():
        actual = hashlib.sha256(
            (ROOT / "tests/native_image" / name).read_bytes()
        ).hexdigest()
        assert actual == expected, name
    assert set(verifier.FIXTURE_HASHES) == {
        "runtime_checks.py",
        "rare_inputs.json",
        "alpine_runtime_metadata.py",
    }


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "path-resolves-to-usr-local",
        "owned-usr-local-ffprobe",
        "owned-usr-local-libavcodec",
        "owned-usr-local-lib64-libswscale",
        "missing-ffprobe",
    ],
)
def test_vendor_executables_are_alpines_not_an_owned_usr_local_copy(
    verifier, tmp_path, defect
):
    assert verifier.EXECUTABLES == {
        "ffmpeg": "/usr/bin/ffmpeg",
        "ffprobe": "/usr/bin/ffprobe",
    }
    found = dict(verifier.EXECUTABLES)
    if defect == "path-resolves-to-usr-local":
        found["ffmpeg"] = "/usr/local/bin/ffmpeg"
    elif defect == "owned-usr-local-ffprobe":
        (tmp_path / "usr/local/bin").mkdir(parents=True)
        (tmp_path / "usr/local/bin/ffprobe").write_bytes(b"owned copy")
    elif defect == "owned-usr-local-libavcodec":
        (tmp_path / "usr/local/lib").mkdir(parents=True)
        (tmp_path / "usr/local/lib/libavcodec.so.62").write_bytes(b"owned copy")
    elif defect == "owned-usr-local-lib64-libswscale":
        (tmp_path / "usr/local/lib64").mkdir(parents=True)
        (tmp_path / "usr/local/lib64/libswscale.so.9").write_bytes(b"owned copy")
    elif defect == "missing-ffprobe":
        found["ffprobe"] = None
    if defect is None:
        assert verifier.vendor_executables(tmp_path, found.get) == found
    else:
        with pytest.raises(verifier.VerificationError, match="Alpine ffmpeg"):
            verifier.vendor_executables(tmp_path, found.get)
