"""Every committed image must appear in the image credential-review record.

Bead enhancedchannelmanager-wfz8z. Secret scanners read bytes, so a credential
rendered as pixels in a screenshot is invisible to them. The review record
``docs/security/image-credential-review.md`` lists every image blob that was
reviewed by eye. This guard fails when a tracked image's content (hashed as a
git blob, so an edited image counts as new) has no row there, which keeps the
coverage from decaying as screenshots are added or re-shot.
"""

import hashlib
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RECORD = ROOT / "docs" / "security" / "image-credential-review.md"

IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".avif", ".tif", ".tiff"}
)

# A review-table row starts with the backticked 40-hex blob SHA.
_ROW = re.compile(r"^\|\s*`([0-9a-f]{40})`\s*\|")


def git_blob_sha(data: bytes) -> str:
    """The SHA git assigns to ``data`` as a blob (what ``git hash-object`` prints)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def reviewed_blob_shas(record_text: str) -> set[str]:
    return {m.group(1) for line in record_text.splitlines() if (m := _ROW.match(line))}


def unreviewed_images(images: dict[str, bytes], reviewed: set[str]) -> list[str]:
    """Paths whose content is not a reviewed blob, as ``path (blob sha)``."""
    return sorted(
        f"{path} ({sha})"
        for path, data in images.items()
        if (sha := git_blob_sha(data)) not in reviewed
    )


def _tracked_images() -> dict[str, bytes]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    paths = [p for p in out.split("\0") if p and Path(p).suffix.lower() in IMAGE_SUFFIXES]
    # Working-tree bytes, so an image edited but not yet committed is checked too.
    return {p: (ROOT / p).read_bytes() for p in paths if (ROOT / p).is_file()}


@pytest.mark.docs_content
def test_every_tracked_image_has_a_review_record_row():
    try:
        images = _tracked_images()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
        return
    assert images, "no tracked images found; the inventory query is broken"
    missing = unreviewed_images(images, reviewed_blob_shas(RECORD.read_text(encoding="utf-8")))
    assert not missing, (
        "Images not in docs/security/image-credential-review.md. Review each one "
        "by eye for credentials rendered as pixels, then add a row keyed by its "
        "blob SHA (git hash-object <path>):\n" + "\n".join(missing)
    )


@pytest.mark.docs_content
def test_record_rows_parse():
    reviewed = reviewed_blob_shas(RECORD.read_text(encoding="utf-8"))
    # 211 blobs were reviewed in the initial sweep; the table only grows.
    assert len(reviewed) >= 211


def test_blob_sha_matches_git():
    # `printf 'hello\n' | git hash-object --stdin`
    assert git_blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_guard_flags_an_image_missing_from_the_record():
    reviewed = {git_blob_sha(b"reviewed image bytes")}
    images = {
        "docs/images/ok.png": b"reviewed image bytes",
        "docs/images/new-screenshot.png": b"never reviewed",
    }
    assert unreviewed_images(images, reviewed) == [
        f"docs/images/new-screenshot.png ({git_blob_sha(b'never reviewed')})"
    ]
