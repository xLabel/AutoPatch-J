"""原子文件写入的失败与外部修改边界。"""

import pytest

from autopatch_j import atomic_files


@pytest.mark.parametrize("failure", ["fsync", "replace", "external_edit"])
def test_atomic_write_failure_preserves_original(
    tmp_path, monkeypatch, failure
):
    path = tmp_path / "A.java"
    original = b"class A { int n = 1; }"
    path.write_bytes(original)
    before = set(tmp_path.iterdir())
    real_fsync = atomic_files.os.fsync

    def fsync(descriptor):
        if failure == "fsync":
            raise OSError("fsync failed")
        if failure == "external_edit":
            path.write_bytes(b"external change")
        real_fsync(descriptor)

    def replace(*unused_args):
        raise OSError("replace failed")

    monkeypatch.setattr(atomic_files.os, "fsync", fsync)
    if failure == "replace":
        monkeypatch.setattr(atomic_files.os, "replace", replace)
    with pytest.raises((OSError, atomic_files.ConcurrentWriteError)):
        atomic_files.atomic_write(path, b"new bytes", expected=original)
    assert path.read_bytes() == (
        b"external change" if failure == "external_edit" else original
    )
    assert set(tmp_path.iterdir()) == before
