"""Alpine's packaged FFmpeg against the recorded original owned corpus.

PO decision 2026-12-09 (bead enhancedchannelmanager-fvbx4): ECM installs Alpine
v3.24's signed ``ffmpeg`` package (8.1.4-r0 or later) instead of its own build.
The corpus still requires every capability the owned build had, except the
documented accepted losses, and still compares decoded frames exactly, except
the JPEG XL frame, which libjxl's run-time SIMD dispatch makes CPU-dependent and
which is compared within a recorded bound.
"""

import base64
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
    assert reference["schema_version"] == 3
    assert reference["provider"]["package"] == "ffmpeg"
    assert reference["provider"]["origin"] == "ffmpeg"
    assert reference["provider"]["minimum_version"] == "8.1.4-r0"
    assert set(reference["required_capabilities"]) == CATEGORIES
    assert set(reference["frames"]) == {"synthetic.mod"}
    assert set(reference["bounded_frames"]) == {"synthetic.jxl"}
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


def test_exact_comparison_names_every_mismatching_input(verifier, original):
    reference = dict(verifier.load_reference())
    reference["frames"] = {
        "synthetic.mod": reference["frames"]["synthetic.mod"],
        "synthetic.other": "0" * 64,
    }
    frames = {"synthetic.mod": "changed\n", "synthetic.other": "changed\n"}
    with pytest.raises(
        verifier.VerificationError, match="synthetic.mod, synthetic.other$"
    ):
        verifier.validate_frames(frames, reference, sorted(frames))


# Alpine ffmpeg 8.1.4-r0 with libjxl 0.11.2-r1 decoding synthetic.jxl. libjxl
# picks a SIMD path at run time. The FMA x86 paths (AVX2, AVX-512) reproduce
# the reference pixels; the no-FMA x86 paths (SSE2, SSE4, AVX) and the aarch64
# paths tried under QEMU (NEON, SVE, SVE2) give these pixels: 13 of 768 rgb24
# samples one step away.
JXL_HEADER = (
    "#format: frame checksums\n#version: 2\n#hash: MD5\n"
    "#software: Lavf62.12.104\n#tb 0: 1/25\n#media_type 0: video\n"
    "#codec_id 0: rawvideo\n#dimensions 0: 16x16\n#sar 0: 0/1\n"
    "#stream#, dts,        pts, duration,     size, hash\n"
)
JXL_NO_FMA_RGB24 = base64.b64decode(
    "JWaqJmerJWaqJmerJWaqJWerJGaqJGerI2aqJGerI2eqI2erImeqI2erImeqImerJmerJWaq"
    "JmerJWeqJWerJWeqJWerJGeqJGerI2eqJGerI2erI2erImeqI2erImerJWaqJmerJWaqJWer"
    "JWaqJWerJGaqJGerJGeqJGerI2eqI2erImeqI2erImeqImerJmerJWeqJmerJWeqJWerJWer"
    "JWerJGeqJGerI2erJGerI2eqI2erI2erI2erImerJWaqJWerJWaqJWerJGaqJGerJGaqJGer"
    "I2aqI2erI2eqI2erImeqI2erImeqI2erJWerJWeqJWerJWeqJWerJGeqJGerJGeqJGerI2eq"
    "JGerI2erI2erImeqI2erImerJGeqJWerJGaqJGerJGeqJGerI2aqJGerI2eqJGerI2eqI2er"
    "I2eqI2erImeqI2erJWerJGerJWerJGeqJGerJGerJGerI2eqJGerI2erI2erI2erI2erI2er"
    "I2erImeqI2aqJGerI2eqJGerI2aqJGerI2eqJGerI2aqI2erI2eqI2erImeqI2erImeqI2er"
    "JGerI2eqJGerI2erJGerI2eqJGerI2erI2erI2eqI2erI2erI2erI2eqI2erI2erI2eqI2er"
    "I2eqI2erI2eqI2erI2eqI2erI2eqI2erI2eqI2erI2eqI2erImeqI2erI2erI2erI2erI2eq"
    "I2erI2erI2erI2eqI2erI2erI2erI2eqI2erI2erI2erI2eqImeqI2erImeqI2erImeqI2er"
    "ImeqI2erImeqI2erI2eqI2erImaqI2erI2eqI2erI2erImeqI2erImerI2erImeqI2erI2er"
    "I2erI2eqI2erI2erI2erI2eqI2erI2erImeqI2erImeqI2erImeqI2erImeqI2erImeqI2er"
    "ImeqI2erI2eqI2erI2eqI2erI2irImerI2erImerI2erImerI2erImeqI2erI2erI2erI2er"
    "I2erI2erI2erI2eq"
)


def jxl_framemd5(pixels: bytes, header: str = JXL_HEADER) -> str:
    md5 = hashlib.md5(pixels, usedforsecurity=False).hexdigest()
    return header + (
        "0,          0,          0,        1,      "
        + str(len(pixels))
        + ", "
        + md5
        + "\n"
    )


@pytest.fixture
def jxl(verifier):
    reference = verifier.load_reference()
    spec = reference["bounded_frames"]["synthetic.jxl"]
    return spec, base64.b64decode(spec["reference_base64"])


def test_jxl_is_rebaselined_because_owned_libjxl_0_12_bytes_are_an_accepted_loss(
    verifier, original, jxl
):
    reference = verifier.load_reference()
    spec, _ = jxl
    owned = verifier.digest(
        verifier.normalize_frames(original["frames"]["synthetic.jxl"]).encode()
    )
    assert owned not in spec["observed_outputs"]
    assert "0.11" in reference["frame_provenance"]["synthetic.jxl"]


def test_jxl_is_the_only_bounded_frame_and_its_bound_is_tight(verifier, jxl):
    reference = verifier.load_reference()
    assert set(reference["frames"]) == {"synthetic.mod"}
    assert set(reference["bounded_frames"]) == {"synthetic.jxl"}
    spec, pixels = jxl
    assert (spec["pix_fmt"], spec["width"], spec["height"]) == ("rgb24", 16, 16)
    assert spec["bytes_per_pixel"] == 3 and len(pixels) == 768
    assert hashlib.sha256(pixels).hexdigest() == spec["reference_sha256"]
    assert spec["max_sample_difference"] == 1
    assert spec["max_differing_samples"] == 38
    assert len(spec["observed_outputs"]) == 2
    assert all(spec["observed_outputs"].values())
    provenance = reference["frame_provenance"]["synthetic.jxl"]
    assert "unconfirmed" in provenance and "aarch64" in provenance


@pytest.mark.parametrize("variant", ["fma", "no-fma"])
def test_jxl_observed_simd_outputs_pass_within_the_bound(verifier, jxl, variant):
    spec, pixels = jxl
    raw = pixels if variant == "fma" else JXL_NO_FMA_RGB24
    framemd5 = jxl_framemd5(raw)
    result = verifier.validate_bounded_frame("synthetic.jxl", framemd5, raw, spec)
    assert result["sha256"] == verifier.digest(
        verifier.normalize_frames(framemd5).encode()
    )
    assert result["known_output"] == spec["observed_outputs"][result["sha256"]]
    if variant == "fma":
        assert (result["max_sample_difference"], result["differing_samples"]) == (0, 0)
    else:
        assert (result["max_sample_difference"], result["differing_samples"]) == (1, 13)


def _shift(pixels: bytes, count: int, step: int) -> bytes:
    data = bytearray(pixels)
    for index in range(count):
        data[index] = (data[index] + step) % 256
    return bytes(data)


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("two-step-sample", "sample difference 2 exceeds 1"),
        ("too-many-samples", "39 differing samples exceed 38"),
        ("header", "framemd5 header differs"),
        ("dimensions", "framemd5 header differs"),
        ("two-frames", "exactly one frame"),
        ("short-frame", "frame size differs"),
        ("raw-is-another-frame", "raw frame is not the framemd5 frame"),
    ],
)
def test_jxl_frames_outside_the_bound_are_refused(verifier, jxl, defect, reason):
    spec, pixels = jxl
    raw = pixels
    framemd5 = jxl_framemd5(raw)
    if defect == "two-step-sample":
        raw = _shift(pixels, 1, 2)
        framemd5 = jxl_framemd5(raw)
    elif defect == "too-many-samples":
        raw = _shift(pixels, 39, 1)
        framemd5 = jxl_framemd5(raw)
    elif defect == "header":
        framemd5 = jxl_framemd5(raw, JXL_HEADER.replace("1/25", "1/24"))
    elif defect == "dimensions":
        framemd5 = jxl_framemd5(raw, JXL_HEADER.replace("16x16", "16x15"))
    elif defect == "two-frames":
        framemd5 = jxl_framemd5(raw) + framemd5.splitlines(keepends=True)[-1]
    elif defect == "short-frame":
        raw = pixels[:-3]
        framemd5 = jxl_framemd5(raw)
    elif defect == "raw-is-another-frame":
        raw = JXL_NO_FMA_RGB24
    with pytest.raises(verifier.VerificationError, match="frames mismatch") as info:
        verifier.validate_bounded_frame("synthetic.jxl", framemd5, raw, spec)
    assert reason in str(info.value)


def test_jxl_reference_pixels_are_pinned(verifier, jxl):
    spec, _ = jxl
    forged = dict(spec, reference_base64=base64.b64encode(JXL_NO_FMA_RGB24).decode())
    with pytest.raises(verifier.VerificationError, match="reference identity"):
        verifier.validate_bounded_frame(
            "synthetic.jxl", jxl_framemd5(JXL_NO_FMA_RGB24), JXL_NO_FMA_RGB24, forged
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


# --- Alpine additions are pinned, not just recorded (bead enhancedchannelmanager-zazmk.4) ---
#
# Alpine's ffmpeg registers capabilities ECM's owned build never had: QSV,
# VA-API, Vulkan and V4L2 M2M codecs, capture devices, and the SRT, RIST, SFTP,
# ZeroMQ and Blu-ray protocols. ECM runs ffmpeg on untrusted IPTV input, so a
# new package release that adds anything else must fail the image gate until it
# is reviewed and pinned, instead of only appearing in the behaviour record.

ALPINE_LISTINGS = (
    ROOT
    / "docs/design/evidence/stable-alpine-ffmpeg-8.1.4-r0-amd64-listings-20261209.json.gz"
)
ALPINE_LISTINGS_SHA256 = (
    "67407fa258f4cb332555fb426182190775d847901b8362028cfa71a526300d70"
)


@pytest.fixture
def alpine():
    """Real ``ffmpeg -<kind>`` listings from Alpine v3.24 ffmpeg 8.1.4-r0 (amd64)."""
    data = ALPINE_LISTINGS.read_bytes()
    assert hashlib.sha256(data).hexdigest() == ALPINE_LISTINGS_SHA256
    return json.loads(gzip.decompress(data))


def test_recorded_alpine_listings_are_the_8_1_4_r0_package(alpine):
    assert "ffmpeg-8.1.4-r0" in alpine["packages"]
    assert alpine["base_image"].startswith("python:3.12-alpine3.24@sha256:")
    x86 = set(alpine["configure"]["x86_64"].split())
    arm = set(alpine["configure"]["aarch64"].split())
    # aarch64 differs only by lacking Intel QSV, so its additions are a subset.
    assert x86 - arm == {"--enable-libvpl"} and arm <= x86


def test_pinned_additions_are_exactly_what_alpine_8_1_4_adds(verifier, alpine):
    reference = verifier.load_reference()
    pinned = reference["pinned_capability_additions"]
    assert set(pinned) == CATEGORIES
    for kind in CATEGORIES:
        available = verifier.listing_names(kind, alpine["capabilities"][kind])
        expected = (
            available
            - set(reference["required_capabilities"][kind])
            - set(reference["accepted_capability_losses"][kind])
        )
        assert pinned[kind] == sorted(expected), kind
        assert not set(pinned[kind]) & set(reference["required_capabilities"][kind])
        assert not set(pinned[kind]) & set(reference["accepted_capability_losses"][kind])
    assert pinned["protocols"] == [
        "input:bluray",
        "input:rist",
        "input:sftp",
        "input:srt",
        "input:zmq",
        "output:rist",
        "output:sftp",
        "output:srt",
        "output:zmq",
    ]


def test_recorded_alpine_listings_pass_the_capability_gate(verifier, alpine):
    reference = verifier.load_reference()
    result = verifier.validate_capabilities(alpine["capabilities"], reference)
    for kind in CATEGORIES:
        assert result[kind]["additional"] == reference["pinned_capability_additions"][kind]
        assert result[kind]["pinned_additions_absent"] == []


def test_pinned_additions_absent_on_aarch64_do_not_fail(verifier, alpine):
    """aarch64 has no QSV; a pinned addition that is absent is not a loss."""
    reference = verifier.load_reference()
    listings = dict(alpine["capabilities"])
    listings["decoders"] = "".join(
        line
        for line in listings["decoders"].splitlines(keepends=True)
        if "_qsv " not in line
    )
    result = verifier.validate_capabilities(listings, reference)
    assert "h264_qsv" in result["decoders"]["pinned_additions_absent"]
    assert "h264_qsv" not in result["decoders"]["additional"]


@pytest.mark.parametrize(
    ("kind", "line", "name"),
    [
        ("protocols", None, "input:whip"),
        ("decoders", " V....D h264_amf             AMD AMF H.264 decoder\n", "h264_amf"),
        ("demuxers", " D d decklink         Blackmagic DeckLink input\n", "decklink"),
        ("muxers", "  Ed sdl,sdl2        SDL2 output device\n", "sdl,sdl2"),
        ("filters", " .. zmqx              V->V       New filter\n", "zmqx"),
        ("encoders", " V....D av1_amf              AMD AMF AV1 encoder\n", "av1_amf"),
    ],
)
def test_a_capability_alpine_newly_adds_fails_the_gate(verifier, alpine, kind, line, name):
    reference = verifier.load_reference()
    listings = dict(alpine["capabilities"])
    if kind == "protocols":
        listings[kind] = listings[kind].replace("\nOutput:\n", "\n  whip\nOutput:\n", 1)
    else:
        listings[kind] += line
    assert name in verifier.listing_names(kind, listings[kind])
    with pytest.raises(
        verifier.VerificationError, match="unreviewed FFmpeg " + kind + ": " + name + "$"
    ):
        verifier.validate_capabilities(listings, reference)


def test_frame_library_versions_are_recorded(verifier):
    """Alpine's libjxl/libopenmpt decide the compared frames; record their versions."""
    rows = [
        {"name": "libjxl", "version": "0.11.2-r1", "origin": "libjxl", "arch": "x"},
        {"name": "libopenmpt", "version": "0.8.10-r0", "origin": "libopenmpt"},
    ]
    calls = []

    def command(*args):
        calls.append(args)
        return json.dumps(rows)

    assert verifier.frame_library_versions(command) == {
        "libjxl": {"version": "0.11.2-r1", "origin": "libjxl"},
        "libopenmpt": {"version": "0.8.10-r0", "origin": "libopenmpt"},
    }
    assert calls == [
        (
            "/sbin/apk",
            "query",
            "--from",
            "installed",
            "--format",
            "json",
            "libjxl",
            "libopenmpt",
        )
    ]


@pytest.mark.parametrize(
    "rows, library",
    [
        ([{"name": "libopenmpt", "version": "0.8.10-r0"}], "libjxl"),
        ([{"name": "libjxl", "version": "0.11.2-r1"}], "libopenmpt"),
        (
            [
                {"name": "libjxl", "version": "0.11.2-r1"},
                {"name": "libjxl", "version": "0.11.2-r1"},
                {"name": "libopenmpt", "version": "0.8.10-r0"},
            ],
            "libjxl",
        ),
        (
            [{"name": "libjxl"}, {"name": "libopenmpt", "version": "0.8.10-r0"}],
            "libjxl",
        ),
        ([], "libjxl"),
    ],
)
def test_frame_library_versions_need_exactly_one_installed_package(
    verifier, rows, library
):
    with pytest.raises(
        verifier.VerificationError, match="exactly one installed " + library + " package"
    ):
        verifier.frame_library_versions(lambda *args: json.dumps(rows))
