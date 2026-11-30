"""Container diagnostics for /api/health (bead enhancedchannelmanager-02w5y).

``classify_config_storage`` is the Python twin of ``config_dir_storage`` in
``backend/entrypoint.sh`` (nearest mount wins, a later line wins a tie, the
filesystem type after the `` - `` separator decides, octal escapes in the
mount point are decoded). The entrypoint cannot hand its answer to the app
without a new persistence mechanism, so the app recomputes it from the same
source, the kernel's mount table. Only classifications leave this module:
never a path, a mount source or an environment value.
"""
from pathlib import Path

import pytest

import container_diagnostics as cd

OVERLAY_ROOT = "1 0 0:1 / / rw - overlay overlay rw\n"


def _mountinfo(tmp_path, *lines):
    path = tmp_path / "mountinfo"
    path.write_text(OVERLAY_ROOT + "".join(line + "\n" for line in lines))
    return str(path)


class TestClassifyConfigStorage:
    def test_bind_or_named_volume_is_volume(self, tmp_path):
        info = _mountinfo(tmp_path, "2 1 8:1 / /config rw - ext4 /dev/sda1 rw")
        assert cd.classify_config_storage("/config", info) == "volume"

    def test_no_mount_is_the_container_layer(self, tmp_path):
        info = _mountinfo(tmp_path, "2 1 8:1 / /data rw - ext4 /dev/sda1 rw")
        assert cd.classify_config_storage("/config", info) == "layer"

    @pytest.mark.parametrize("fstype", ["tmpfs", "ramfs"])
    def test_in_memory_mounts_are_memory(self, tmp_path, fstype):
        info = _mountinfo(tmp_path, f"2 1 0:50 / /config rw - {fstype} {fstype} rw")
        assert cd.classify_config_storage("/config", info) == "memory"

    def test_subdirectory_of_a_mount_uses_that_mount(self, tmp_path):
        info = _mountinfo(tmp_path, "2 1 0:50 / /config rw - tmpfs tmpfs rw")
        assert cd.classify_config_storage("/config/sub", info) == "memory"

    def test_nearest_mount_wins(self, tmp_path):
        info = _mountinfo(
            tmp_path,
            "2 1 8:1 / /srv rw - ext4 /dev/sda1 rw",
            "3 2 0:50 / /srv/config rw - tmpfs tmpfs rw",
        )
        assert cd.classify_config_storage("/srv/config", info) == "memory"

    def test_a_sibling_prefix_is_not_a_parent(self, tmp_path):
        info = _mountinfo(tmp_path, "2 1 0:50 / /config-old rw - tmpfs tmpfs rw")
        assert cd.classify_config_storage("/config", info) == "layer"

    def test_later_line_wins_on_the_same_mount_point(self, tmp_path):
        info = _mountinfo(
            tmp_path,
            "2 1 8:1 / /config rw - ext4 /dev/sda1 rw",
            "3 1 0:50 / /config rw - tmpfs tmpfs rw",
        )
        assert cd.classify_config_storage("/config", info) == "memory"

    def test_octal_escapes_in_the_mount_point_are_decoded(self, tmp_path):
        info = _mountinfo(tmp_path, r"2 1 0:50 / /my\040config rw - tmpfs tmpfs rw")
        assert cd.classify_config_storage("/my config", info) == "memory"

    def test_optional_fields_before_the_separator_are_skipped(self, tmp_path):
        info = _mountinfo(tmp_path, "2 1 0:50 / /config rw shared:1 master:2 - tmpfs tmpfs rw")
        assert cd.classify_config_storage("/config", info) == "memory"

    def test_unreadable_mount_table_is_unknown(self, tmp_path):
        assert cd.classify_config_storage("/config", str(tmp_path / "missing")) == "unknown"

    def test_output_is_only_ever_a_known_label(self, tmp_path):
        info = _mountinfo(tmp_path, "2 1 0:50 / /config rw - fuse.secret-share /dev/x rw")
        assert cd.classify_config_storage("/config", info) in cd.CONFIG_STORAGE_LABELS


def test_label_constants_match_the_published_contract():
    # /api/health/container can answer "unknown" when the diagnostic fails.
    assert set(cd.CONFIG_STORAGE_LABELS) == {"volume", "memory", "layer", "unknown"}
    assert set(cd.INTERPRETER_LABELS) == {"image_venv", "other", "unknown"}


class TestClassifyInterpreter:
    def test_the_image_virtualenv(self):
        assert cd.classify_interpreter("/opt/venv") == "image_venv"

    @pytest.mark.parametrize("prefix", ["/usr", "/home/dev/.venv", "/opt/venv2", ""])
    def test_anything_else_is_other(self, prefix):
        assert cd.classify_interpreter(prefix) == "other"


class TestContainerMetadata:
    def test_shape_and_no_paths_or_env_values(self, tmp_path, monkeypatch):
        info = _mountinfo(tmp_path, "2 1 0:50 / /config rw - tmpfs tmpfs rw")
        cd.container_metadata.cache_clear()
        monkeypatch.setattr(cd, "MOUNTINFO_PATH", info)
        monkeypatch.setattr(cd, "CONFIG_DIR", Path("/config"))
        monkeypatch.setenv("ECM_SECRET_SENTINEL", "s3cr3t-value")
        try:
            meta = cd.container_metadata()
        finally:
            cd.container_metadata.cache_clear()
        assert meta == {"config_storage": "memory", "interpreter": meta["interpreter"]}
        assert meta["interpreter"] in cd.INTERPRETER_LABELS
        flat = repr(meta)
        assert "/config" not in flat and "s3cr3t" not in flat and "tmpfs" not in flat

    def test_a_failure_degrades_to_unknown_instead_of_raising(self, monkeypatch):
        cd.container_metadata.cache_clear()

        def boom(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(cd, "classify_config_storage", boom)
        try:
            assert cd.container_metadata()["config_storage"] == "unknown"
        finally:
            cd.container_metadata.cache_clear()
