"""同一事件循环中的互斥、取消及最终存储边界。"""

# 验证真实 SDK 工作线程及 CLI 信号入口，故障注入需要访问这些边界。
# pylint: disable=protected-access

import asyncio
import threading
from unittest import mock

import filelock
from pydantic_ai import messages
import pytest

from autopatch_j import config
from autopatch_j.agent import result
from autopatch_j.app import bootstrap
from autopatch_j.app import lifecycle as project_lifecycle
from autopatch_j.repair import store
from tests import async_helpers
from tests import sdk_fakes


@pytest.mark.parametrize("same_instance", [True, False])
@async_helpers.async_case
async def test_lock_wait_is_exclusive_nonblocking_and_cancellable(
    tmp_path, same_instance
):
    owner = store.RepairStore(tmp_path)
    contender = owner if same_instance else store.RepairStore(tmp_path)
    attempted = asyncio.Event()
    entered = []

    async def acquire():
        attempted.set()
        async with contender.locked():
            entered.append(True)

    async with owner.locked():
        waiter = asyncio.create_task(acquire())
        await asyncio.wait_for(attempted.wait(), 1)
        # 定时器能返回，证明获取文件锁没有阻塞事件循环。
        await asyncio.wait_for(asyncio.sleep(0.1), 1)
        assert not waiter.done() and not entered
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    await asyncio.wait_for(acquire(), 1)
    assert entered == [True]


@pytest.mark.parametrize("during_load", [True, False])
@async_helpers.async_case
async def test_cancel_settles_real_sqlite_work_before_unlock(
    tmp_path, sdk_scenario, monkeypatch, during_load
):
    entered = threading.Event()
    release = threading.Event()
    scenario = sdk_scenario([sdk_fakes.Reply(text="完整回答")])
    project = await bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    # 阻塞 SDK 的真实工作线程；只替换公开 async save 无法验证晚到写入。
    native_save = (
        project.conversations.store._save
    )  # pylint: disable=protected-access

    def delayed_save(expected, summary, payload, text):
        if (summary.message_count == 0) == during_load:
            entered.set()
            assert release.wait(5)
        return native_save(expected, summary, payload, text)

    monkeypatch.setattr(project.conversations.store, "_save", delayed_save)
    run = asyncio.create_task(project.agent.run("只读调查"))
    other = store.RepairStore(tmp_path)
    acquired = asyncio.Event()

    async def compete():
        async with other.locked():
            acquired.set()

    competitor = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        run.cancel()
        competitor = asyncio.create_task(compete())
        await asyncio.sleep(0.1)
        assert not run.done() and not acquired.is_set()
        release.set()
        outcome = await asyncio.wait_for(run, 5)
        await asyncio.wait_for(competitor, 2)
        saved = await project.conversations.load()
        if during_load:
            assert outcome.status is result.RunStatus.CANCELLED
            assert not scenario.requests and not saved.messages
        else:
            assert outcome.status is result.RunStatus.COMPLETED
            assert saved.summary.outcome == "completed"
            assert any(
                isinstance(part, messages.TextPart)
                and part.content == "完整回答"
                for message in saved.messages
                for part in message.parts
            )
        await project_lifecycle.new_conversation(
            project, project.repair.store.load()
        )
        assert not (await project.conversations.load()).messages
    finally:
        release.set()
        await asyncio.gather(run, return_exceptions=True)
        if competitor is not None:
            await asyncio.gather(competitor, return_exceptions=True)
        await project.aclose()


@async_helpers.async_case
async def test_cancel_waiting_for_final_lock_saves_nothing(
    tmp_path, sdk_scenario
):
    scenario = sdk_scenario([sdk_fakes.Reply(text="待提交的回答")])
    project = await bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    other = store.RepairStore(tmp_path)
    transaction = other.locked()
    model_returned = asyncio.Event()

    async def hold_final_lock():
        await transaction.__aenter__()
        model_returned.set()

    scenario.before_response = hold_final_lock
    run = asyncio.create_task(project.agent.run("只读调查"))
    try:
        await asyncio.wait_for(model_returned.wait(), 2)
        await asyncio.sleep(0.1)
        assert not run.done()
        run.cancel()
        outcome = await asyncio.wait_for(run, 2)
        assert outcome.status is result.RunStatus.CANCELLED
    finally:
        await transaction.__aexit__(None, None, None)
        await asyncio.gather(run, return_exceptions=True)
        await project.aclose()
    assert not project.repair.store.path.exists()
    assert not (await project.conversations.load()).messages


@async_helpers.async_case
async def test_history_failure_keeps_already_committed_candidate(
    tmp_path, sdk_scenario, monkeypatch
):
    scenario = sdk_scenario(
        [
            sdk_fakes.Reply(
                tool="start_repair",
                arguments={"goal": "核实默认值", "write_paths": []},
                finish="tool_calls",
            ),
            sdk_fakes.Reply(text="已建立调查任务"),
        ]
    )
    project = await bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    monkeypatch.setattr(
        project.conversations,
        "save",
        mock.AsyncMock(side_effect=OSError("history unavailable")),
    )
    try:
        with pytest.raises(OSError, match="history unavailable") as caught:
            await project.agent.run("核实默认值")
        state = project.repair.store.load()
        assert state.status == "investigating" and state.goal == "核实默认值"
        assert not (await project.conversations.load()).messages
        assert "已建立调查任务" in " ".join(caught.value.__notes__)
    finally:
        await project.aclose()


@pytest.mark.parametrize("limited", [False, True])
@async_helpers.async_case
async def test_cancel_final_unlock_preserves_saved_outcome(
    tmp_path, sdk_scenario, monkeypatch, limited
):
    scenario = sdk_scenario(
        [
            sdk_fakes.Reply(
                tool="start_repair",
                arguments={"goal": "核实默认值", "write_paths": []},
                finish="tool_calls",
            ),
            sdk_fakes.Reply(text="已建立调查任务"),
        ]
    )
    project = await bootstrap.build_project_session(
        tmp_path,
        config.AppConfig(llm_request_limit=1 if limited else 50),
        scenario.connection,
    )
    history_saved = threading.Event()
    unlocking = threading.Event()
    release = threading.Event()
    native_save = project.conversations.save
    native_release = filelock.AsyncFileLock._release

    async def save(summary, history):
        await native_save(summary, history)
        history_saved.set()

    def delayed_release(lock):
        if history_saved.is_set() and not unlocking.is_set():
            unlocking.set()
            assert release.wait(5)
        native_release(lock)

    monkeypatch.setattr(project.conversations, "save", save)
    monkeypatch.setattr(filelock.AsyncFileLock, "_release", delayed_release)
    run = asyncio.create_task(project.agent.run("核实默认值"))
    try:
        assert await asyncio.to_thread(unlocking.wait, 5)
        committed = project.repair.store.load()
        saved = await project.conversations.load()
        assert committed.goal == "核实默认值"
        assert committed.status == "investigating" and committed.version == 1
        assert saved.messages
        assert saved.summary.outcome == ("ready" if limited else "completed")
        run.cancel()
        await asyncio.sleep(0)
        run.cancel()
        await asyncio.sleep(0)
        assert not run.done()
        release.set()
        outcome = await asyncio.wait_for(run, 5)
        assert outcome.status is (
            result.RunStatus.LIMITED if limited else result.RunStatus.COMPLETED
        )
        assert "未提交" not in outcome.final_answer
        assert (
            "会话进展已保存" in outcome.final_answer
            if limited
            else outcome.final_answer == "已建立调查任务"
        )
        assert project.repair.store.load() == committed
        assert (await project.conversations.load()).messages == saved.messages
        # 收尾返回时已释放实际文件锁，下一条人工操作可以继续。
        async with project.repair.store.locked() as current:
            assert current == committed
    finally:
        release.set()
        await asyncio.gather(run, return_exceptions=True)
        await project.aclose()


@pytest.mark.parametrize("operation", ["write_memory", "delete_memory"])
@async_helpers.async_case
async def test_cancel_memory_mutation_waits_for_native_worker(
    tmp_path, sdk_scenario, monkeypatch, operation
):
    arguments: dict[str, object] = {"file": "topic.md"}
    if operation == "write_memory":
        arguments["content"] = "保留已确认的项目约定\n"
    scenario = sdk_scenario(
        [
            sdk_fakes.Reply(
                tool=operation, arguments=arguments, finish="tool_calls"
            )
        ]
    )
    project = await bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    if operation == "delete_memory":
        await project.memory.store.write(
            "project/main/topic.md", "待删除", expected_version=None
        )
    method = "_write" if operation == "write_memory" else "_delete"
    native = getattr(project.memory.store, method)
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        value = native(*args, **kwargs)
        finished.set()
        return value

    monkeypatch.setattr(project.memory.store, method, delayed)
    run = asyncio.create_task(project.agent.run("更新这项长期项目约定"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        run.cancel()
        await asyncio.sleep(0.1)
        assert not run.done() and not finished.is_set()
        release.set()
        outcome = await asyncio.wait_for(run, 5)
        assert outcome.status is result.RunStatus.CANCELLED
        assert finished.is_set()
        note = await project.memory.show("topic.md")
        if operation == "write_memory":
            assert note is not None and note.content == arguments["content"]
        else:
            assert note is None
        assert len(scenario.requests) == 1
        assert not (await project.conversations.load()).messages
    finally:
        release.set()
        await asyncio.gather(run, return_exceptions=True)
        await project.aclose()
