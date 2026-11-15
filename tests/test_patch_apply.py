"""人工应用、写入失败与进程间互斥。"""

import asyncio
import pathlib
import stat
import subprocess
import sys

import pytest

from autopatch_j import atomic_files
from autopatch_j import errors
from autopatch_j.repair import apply as patch_apply
from autopatch_j.repair import models
from autopatch_j.repair import store
from autopatch_j.repair import tasks
from tests import async_helpers
from tests import repair_helpers


@pytest.mark.parametrize(
    "encoding,bom,newline,ending",
    [
        ("utf-8", b"", "\n", ""),
        ("utf-8", b"\xef\xbb\xbf", "\r\n", "\r\n"),
        ("gbk", b"", "\r\n", ""),
    ],
)
@async_helpers.async_case
async def test_byte_preservation_roundtrip(
    tmp_path, encoding, bom, newline, ending
):
    original = bom + (
        "// 中文" + newline + "class A { int n = 1; }" + ending
    ).encode(encoding)
    path = tmp_path / "A.java"
    path.write_bytes(original)
    repair, state, applier = await repair_helpers.task(tmp_path)
    prepared = repair.prepare(
        state, (repair_helpers.edit("A.java", ("n = 1", "n = 2")),), "fix"
    )
    state = await repair.commit(state, prepared)
    restored = tasks.RepairTasks(tmp_path).store.load()
    assert restored == state
    assert (await applier.apply(restored)).status == "applied"
    assert path.read_bytes() == original.replace(b"n = 1", b"n = 2")
    assert repair.store.load().status == "applied"
    with pytest.raises(models.StateConflict):
        (await applier.apply(state))


@async_helpers.async_case
async def test_multifile_preflight_rejects_before_any_write(tmp_path):
    for name in ("A.java", "B.java"):
        (tmp_path / name).write_text(f"class {name[0]} {{ int n = 1; }}")
    repair, state, applier = await repair_helpers.task(
        tmp_path, ("A.java", "B.java")
    )
    state = await repair.commit(
        state,
        repair.prepare(
            state,
            tuple(
                repair_helpers.edit(name, ("n = 1", "n = 2"))
                for name in state.write_paths
            ),
            "完整修复",
        ),
    )
    (tmp_path / "B.java").write_text("class B { int external = 3; }")
    result = await applier.apply(state)
    assert result.status == "rejected"
    assert (tmp_path / "A.java").read_text() == "class A { int n = 1; }"
    persisted = repair.store.load()
    assert persisted.version == state.version + 1
    assert persisted.last_apply_error == result.message
    assert persisted.proposal == state.proposal
    assert persisted.status == "pending" and not persisted.progress
    assert persisted.write_paths == state.write_paths


@async_helpers.async_case
async def test_multifile_second_write_failure_stops_and_survives_restart(
    tmp_path, monkeypatch
):
    for name in ("A.java", "B.java"):
        (tmp_path / name).write_text(f"class {name[0]} {{ int n = 1; }}")
    repair, state, applier = await repair_helpers.task(
        tmp_path, ("A.java", "B.java")
    )
    state = await repair.commit(
        state,
        repair.prepare(
            state,
            tuple(
                repair_helpers.edit(name, ("n = 1", "n = 2"))
                for name in state.write_paths
            ),
            "完整修复",
        ),
    )
    real_write = atomic_files.atomic_write

    def fail_second(path, content, **kwargs):
        if path.name == "B.java":
            raise OSError("locked file")
        real_write(path, content, **kwargs)

    monkeypatch.setattr(atomic_files, "atomic_write", fail_second)
    with pytest.raises(errors.OperationError, match="locked file") as caught:
        (await applier.apply(state))
    assert "已写入：A.java" in str(caught.value) and "待核查：B.java" in str(
        caught.value
    )
    restarted = tasks.RepairTasks(tmp_path)
    persisted = restarted.store.load()
    assert persisted.status == "interrupted"
    assert (
        persisted.last_apply_error == "应用中断：B.java写入失败，locked file。"
    )
    assert [(row.path, row.status) for row in persisted.progress] == [
        ("A.java", "written"),
        ("B.java", "uncertain"),
    ]
    assert "n = 2" in (tmp_path / "A.java").read_text()
    assert "n = 1" in (tmp_path / "B.java").read_text()
    with pytest.raises(models.RepairError):
        (
            await patch_apply.PatchApplier(tmp_path, restarted.store).apply(
                persisted
            )
        )
    (await restarted.end(persisted))
    assert "n = 2" in (tmp_path / "A.java").read_text()


@async_helpers.async_case
async def test_progress_failure_blocks_replay_and_reports_writes(
    tmp_path, monkeypatch
):
    repair, state, applier = await repair_helpers.pending(tmp_path)
    real_save = repair.store.save

    def fail_after_write(value):
        if any(row.status == "written" for row in value.progress):
            raise OSError("disk full")
        real_save(value)

    monkeypatch.setattr(repair.store, "save", fail_after_write)
    with pytest.raises(errors.OperationError, match="进度保存失败") as caught:
        (await applier.apply(state))
    assert "已写入" in str(caught.value)
    persisted = tasks.RepairTasks(tmp_path).store.load()
    assert persisted.status == "applying"
    assert "等于提案结果" in applier.inspect(persisted)[0].message
    with pytest.raises(models.RepairError):
        (await applier.apply(persisted))


@async_helpers.async_case
async def test_checkpoint_failure_does_not_write_source(tmp_path, monkeypatch):
    repair, state, applier = await repair_helpers.pending(tmp_path)
    monkeypatch.setattr(
        repair.store,
        "save",
        lambda value: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError):
        (await applier.apply(state))
    assert b"n = 1" in (tmp_path / "A.java").read_bytes()


@async_helpers.async_case
async def test_stale_run_and_simultaneous_apply_are_serialized(tmp_path):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    stale = repair.prepare(
        state, (repair_helpers.edit("A.java", ("n = 1", "n = 3")),), "older run"
    )

    async def apply_once():
        try:
            return (
                await patch_apply.PatchApplier(
                    tmp_path, store.RepairStore(tmp_path)
                ).apply(state)
            ).status
        except models.StateConflict:
            return "conflict"

    assert sorted(await asyncio.gather(apply_once(), apply_once())) == [
        "applied",
        "conflict",
    ]
    with pytest.raises(models.StateConflict):
        (await repair.commit(state, stale))


@async_helpers.async_case
async def test_windows_process_lock_excludes_another_process(tmp_path):
    repair = tasks.RepairTasks(tmp_path)
    code = """
import asyncio
import pathlib
import sys
import filelock
from autopatch_j.repair.tasks import RepairTasks
async def main():
    other = RepairTasks(pathlib.Path(sys.argv[1]))
    try:
        async with filelock.AsyncFileLock(other.store.lock_path, timeout=0, preserve_lock_file=True):
            print('unexpected acquisition')
    except filelock.Timeout:
        print('blocked')
asyncio.run(main())
"""
    async with repair.store.locked():
        child = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    assert child.stdout.strip() == "blocked"
    assert repair.store.lock_path == pathlib.Path(
        tmp_path / ".autopatch-j" / "repair.lock"
    )


@async_helpers.async_case
async def test_final_state_save_failure_reports_all_written_without_replay(
    tmp_path, monkeypatch
):
    repair, state, applier = await repair_helpers.pending(tmp_path)
    real_save = repair.store.save

    def fail_final(value):
        if value.status == "applied":
            raise OSError("final save unavailable")
        real_save(value)

    monkeypatch.setattr(repair.store, "save", fail_final)
    with pytest.raises(errors.OperationError, match="应用状态保存失败"):
        (await applier.apply(state))
    restored = tasks.RepairTasks(tmp_path).store.load()
    assert restored.status == "applying"
    assert restored.progress[0].status == "written"
    assert not restored.checks
    with pytest.raises(models.RepairError):
        (await applier.apply(restored))
    assert b"n = 2" in (tmp_path / "A.java").read_bytes()


@async_helpers.async_case
async def test_prepared_permission_mode_is_preserved(tmp_path):
    unused_repair, state, applier = await repair_helpers.pending(tmp_path)
    path = tmp_path / "A.java"
    original_mode = stat.S_IMODE(path.stat().st_mode)
    assert (await applier.apply(state)).status == "applied"
    assert stat.S_IMODE(path.stat().st_mode) == original_mode


@async_helpers.async_case
async def test_symlink_retargeting_cannot_escape_source_boundary(tmp_path):
    unused_repair, state, applier = await repair_helpers.pending(tmp_path)
    private = tmp_path / ".autopatch-j" / "private.java"
    private.write_text("class Private {}")
    path = tmp_path / "A.java"
    path.unlink()
    path.symlink_to(private)
    outcome = await applier.apply(state)
    assert outcome.status == "rejected"
    assert private.read_text() == "class Private {}"


@async_helpers.async_case
async def test_temporary_constraints_end_with_application(tmp_path):
    repair, state, applier = await repair_helpers.pending(tmp_path)
    state = await repair.commit(
        state, store.changed(state, constraints=("仅当前修复使用这个写法",))
    )
    assert (await applier.apply(state)).status == "applied"
    assert not repair.store.load().constraints
