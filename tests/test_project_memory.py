"""项目笔记管理、隔离与存储故障传播。"""

import json
import sqlite3

from pydantic_ai_harness import memory as sdk_memory
import pytest

from autopatch_j import config as autopatch_j_config
from autopatch_j.agent import memory
from autopatch_j.app import bootstrap as project_bootstrap
from tests import async_helpers
from tests import sdk_fakes


@async_helpers.async_case
async def test_clear_failure_keeps_actual_partial_deletion(
    tmp_path, monkeypatch
):
    notebook = memory.ProjectMemory(tmp_path)
    delete = notebook.store.delete
    deleted = []

    async def fail_after_one(path, **kwargs):
        if deleted:
            raise sqlite3.OperationalError("storage locked")
        await delete(path, **kwargs)
        deleted.append(path)

    for name in ("MEMORY.md", "topic.md"):
        (
            await notebook.store.write(
                "project/main/" + name, name, expected_version=None
            )
        )
    monkeypatch.setattr(notebook.store, "delete", fail_after_one)
    with pytest.raises(sqlite3.OperationalError) as caught:
        (await notebook.clear())
    remaining = await notebook.paths()
    assert len(deleted) == 1 and len(remaining) == 1
    assert deleted[0].removeprefix("project/main/") not in remaining
    assert "已删除的笔记未恢复" in " ".join(caught.value.__notes__)


@async_helpers.async_case
async def test_export_failure_identifies_partial_file(tmp_path, monkeypatch):
    notebook = memory.ProjectMemory(tmp_path)

    def incomplete_dump(unused_content, output, **unused_options):
        output.write("{")
        raise OSError("disk full")

    monkeypatch.setattr(memory.json, "dump", incomplete_dump)
    with pytest.raises(OSError) as caught:
        (await notebook.export())
    exports = list(notebook.state_dir.glob("memory-export-*.json"))
    assert len(exports) == 1
    assert exports[0].read_text() == "{"
    assert "导出文件可能不完整" in " ".join(caught.value.__notes__)
    assert exports[0].name in " ".join(caught.value.__notes__)


@async_helpers.async_case
async def test_notebook_is_native_cas_storage_and_export_contains_only_notes(
    tmp_path,
):
    notebook = memory.ProjectMemory(tmp_path)

    (
        await notebook.store.write(
            memory.PREFIX + "decision.md",
            "用户确认的决定",
            expected_version=None,
        )
    )
    item = await notebook.show("decision.md")
    assert item is not None
    (
        await notebook.store.write(
            memory.PREFIX + "decision.md",
            "新决定",
            expected_version=item.version,
        )
    )
    with pytest.raises(sdk_memory.MemoryConflictError):
        (
            await notebook.store.write(
                memory.PREFIX + "decision.md",
                "过期覆盖",
                expected_version=item.version,
            )
        )
    export = await notebook.export()
    assert json.loads(export.read_text(encoding="utf-8")) == {
        "decision.md": "新决定"
    }
    (await notebook.forget("decision.md"))
    assert not await notebook.paths()
    with pytest.raises(ValueError, match="不能单独删除"):
        (await notebook.forget("MEMORY.md"))


@async_helpers.async_case
async def test_memory_injection_failure_cannot_reuse_old_snapshot(
    tmp_path, sdk_scenario, monkeypatch
):
    scenario = sdk_scenario([sdk_fakes.Reply(text="首轮回答")])
    runtime = await project_bootstrap.build_project_session(
        tmp_path, autopatch_j_config.AppConfig(), scenario.connection
    )
    try:
        (
            await runtime.memory.store.write(
                memory.PREFIX + "MEMORY.md",
                "OLD_MEMORY_SNAPSHOT",
                expected_version=None,
            )
        )
        (await runtime.agent.run("首轮读取记忆"))
        saved = await runtime.conversations.load()
        assert "OLD_MEMORY_SNAPSHOT" in json.dumps(scenario.requests[0])
        (await runtime.memory.clear())
        assert not await runtime.memory.paths()

        async def fail(*unused_args, **unused_kwargs):
            raise sqlite3.OperationalError("storage unavailable")

        monkeypatch.setattr(runtime.memory.store, "read", fail)
        with pytest.raises(
            sqlite3.OperationalError, match="storage unavailable"
        ):
            (await runtime.agent.run("不能依靠旧快照继续"))
        assert len(scenario.requests) == 1
        assert not await runtime.memory.paths()
        assert (await runtime.conversations.load()).messages == saved.messages
    finally:
        (await runtime.aclose())


@pytest.mark.parametrize(
    "error_type", [sqlite3.OperationalError, OSError, TypeError]
)
@async_helpers.async_case
async def test_memory_tool_faults_stop_without_followup(
    tmp_path, sdk_scenario, monkeypatch, error_type
):
    scenario = sdk_scenario(
        [
            sdk_fakes.Reply(
                tool="read_memory",
                arguments={"file": "topic.md"},
                finish="tool_calls",
            ),
            sdk_fakes.Reply(text="已说明存储故障"),
        ]
    )
    runtime = await project_bootstrap.build_project_session(
        tmp_path, autopatch_j_config.AppConfig(), scenario.connection
    )
    original_read = runtime.memory.store.read

    async def read(path, **kwargs):
        if path.endswith("topic.md"):
            raise error_type("injected failure")
        return await original_read(path, **kwargs)

    monkeypatch.setattr(runtime.memory.store, "read", read)
    try:
        with pytest.raises(error_type, match="injected failure"):
            (await runtime.agent.run("读取主题"))
        assert len(scenario.requests) == 1
        assert not (await runtime.conversations.load()).messages

    finally:
        (await runtime.aclose())


@async_helpers.async_case
async def test_notebook_is_project_local_and_clear_preserves_history_and_legacy(
    tmp_path, sdk_scenario
):
    state = tmp_path / ".autopatch-j"
    state.mkdir()
    legacy = state / "memory.db"
    legacy.write_bytes(b"untouched user data")
    projection = state / "memory_summary.md"
    projection.write_text("旧用户笔记", encoding="utf-8")
    runtime = await project_bootstrap.build_project_session(
        tmp_path,
        autopatch_j_config.AppConfig(),
        sdk_scenario([sdk_fakes.Reply(text="普通回答")]).connection,
    )
    try:
        (await runtime.agent.run("历史应保留"))
        (
            await runtime.memory.store.write(
                memory.PREFIX + "MEMORY.md",
                "只在本项目生效",
                expected_version=None,
            )
        )
        other = memory.ProjectMemory(tmp_path / "other-project")
        assert (await other.show()) is None
        (await runtime.memory.clear())
        assert (await runtime.memory.paths()) == []
        saved = await runtime.conversations.load()
        assert len(saved.messages) == 2
        assert legacy.read_bytes() == b"untouched user data"
        assert projection.read_text(encoding="utf-8") == "旧用户笔记"
    finally:
        (await runtime.aclose())
