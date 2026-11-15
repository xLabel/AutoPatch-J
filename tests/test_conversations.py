"""原生会话持久化、重启、并发与取消的项目契约。"""

import json

from pydantic_ai import messages
from pydantic_ai_harness.step_persistence import (
    conversations as sdk_conversations,
)
import pytest

from autopatch_j import config
from autopatch_j.agent import conversations
from autopatch_j.agent import memory
from autopatch_j.agent import result
from autopatch_j.app import bootstrap as project_bootstrap
from autopatch_j.app import lifecycle as project_lifecycle
from autopatch_j.repair import models
from tests import async_helpers
from tests import sdk_fakes


@async_helpers.async_case
async def test_ordinary_history_restores_after_restart_and_new_keeps_notebook(
    tmp_path, sdk_scenario
):
    first = await project_bootstrap.build_project_session(
        tmp_path,
        config.AppConfig(),
        sdk_scenario([sdk_fakes.Reply(text="第一轮回答")]).connection,
    )
    try:
        (await first.agent.run("第一轮问题"))
        (
            await first.memory.store.write(
                memory.PREFIX + "MEMORY.md",
                "只接受人工审核",
                expected_version=None,
            )
        )
        old = (await first.conversations.load()).summary.id
    finally:
        (await first.aclose())
    scenario = sdk_scenario([sdk_fakes.Reply(text="第二轮回答")])
    second = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    try:
        (await second.agent.run("第二轮问题"))
        wire = json.dumps(scenario.requests[0], ensure_ascii=False)
        assert "第一轮问题" in wire and "第一轮回答" in wire
        assert "只接受人工审核" in wire
        assert (await second.conversations.new()) != old
        assert not (await second.conversations.load()).messages
        note = await second.memory.show()
        assert note is not None
        assert note.content == "只接受人工审核"
    finally:
        (await second.aclose())


@async_helpers.async_case
async def test_answer_survives_conversation_cas_conflict(
    tmp_path, sdk_scenario
):
    scenario = sdk_scenario([sdk_fakes.Reply(text="已生成回答")])
    runtime = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    other = conversations.ProjectConversations(tmp_path)
    try:
        (await runtime.conversations.load())
        competing = await other.load()

        async def competing_save():
            await other.save(
                competing.summary,
                [
                    messages.ModelRequest(
                        parts=[messages.UserPromptPart("另一进程")]
                    )
                ],
            )

        # 原模型请求等待期间，由另一存储实例抢先提交。
        scenario.before_response = competing_save
        with pytest.raises(models.StateConflict) as caught:
            (await runtime.agent.run("生成"))
        assert "已生成回答" in caught.value.__notes__
        saved = await other.load()
        assert (
            "另一进程"
            in messages.ModelMessagesTypeAdapter.dump_json(
                saved.messages
            ).decode()
        )
    finally:
        (await runtime.aclose())


@pytest.mark.parametrize("limit", [1, 3, None])
@async_helpers.async_case
async def test_native_limit_preserves_evidence_and_restart_continues(
    tmp_path, sdk_scenario, limit
):
    for index in range(5):
        (tmp_path / f"A{index}.java").write_text(
            f'class A{index} {{ String value = "EVIDENCE_{index}"; }}'
        )
    scenario = sdk_scenario(
        [
            *[
                sdk_fakes.Reply(
                    tool="read_source_file",
                    arguments={"path": f"A{i}.java"},
                    finish="tool_calls",
                )
                for i in range(5)
            ],
            sdk_fakes.Reply(text="读取完成"),
        ]
    )
    project = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(llm_request_limit=limit), scenario.connection
    )
    try:
        # 先初始化复用的 Runner，捕获不能依赖同步调用方的 ContextVar。
        (await project.conversations.load())
        response = await project.agent.run("调查这些 Java 文件，不修改源码")
        saved = await project.conversations.load()
        assert saved.messages
        assert (
            "EVIDENCE_0"
            in messages.ModelMessagesTypeAdapter.dump_json(
                saved.messages
            ).decode()
        )
        if limit is None:
            assert response.status is result.RunStatus.COMPLETED
            assert len(scenario.requests) == 6
        else:
            assert response.status is result.RunStatus.LIMITED
            assert len(scenario.requests) == limit
            assert "已保存" in response.final_answer
            assert saved.summary.outcome == "ready"
    finally:
        (await project.aclose())
    if limit is not None:
        resumed = sdk_scenario([sdk_fakes.Reply(text="继续调查")])
        restarted = await project_bootstrap.build_project_session(
            tmp_path,
            config.AppConfig(llm_request_limit=limit),
            resumed.connection,
        )
        try:
            assert (
                await restarted.agent.run("继续")
            ).status is result.RunStatus.COMPLETED
            assert len(resumed.requests) == 1
            assert "EVIDENCE_0" in json.dumps(
                resumed.requests[0], ensure_ascii=False
            )
        finally:
            (await restarted.aclose())
    assert "EVIDENCE_0" in (tmp_path / "A0.java").read_text()


@async_helpers.async_case
async def test_withdrawn_requirement_is_not_reinjected_after_restart(
    tmp_path, sdk_scenario
):
    scenario = sdk_scenario(
        [
            sdk_fakes.Reply(
                tool="update_task_requirements",
                finish="tool_calls",
                arguments={"additions": ["保留日志格式"], "removals": []},
            ),
            sdk_fakes.Reply(text="已记录"),
            sdk_fakes.Reply(
                tool="update_task_requirements",
                finish="tool_calls",
                arguments={
                    "additions": ["日志改为 JSON"],
                    "removals": ["保留日志格式"],
                },
            ),
            sdk_fakes.Reply(text="已修订"),
        ]
    )
    project = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    try:
        initial = project.repair.store.load()
        (
            await project.repair.commit(
                initial, (project.repair.start(initial, "修复日志", ()))
            )
        )
        assert (
            await project.agent.run("保留日志格式")
        ).status is result.RunStatus.COMPLETED
        assert (
            await project.agent.run("撤回上一条，日志改为 JSON")
        ).status is result.RunStatus.COMPLETED
        assert project.repair.store.load().constraints == ("日志改为 JSON",)
    finally:
        (await project.aclose())
    resumed = sdk_scenario([sdk_fakes.Reply(text="继续")])
    restarted = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(), resumed.connection
    )
    try:
        (await restarted.agent.run("继续"))
        binding_text = next(
            item["content"].split(
                "当前用户与业务绑定（不代表源码已应用）：", 1
            )[1]
            for item in resumed.requests[0]["messages"]
            if item["role"] == "system"
            and "temporary_requirements" in item["content"]
        )
        assert json.loads(binding_text)["temporary_requirements"] == [
            "日志改为 JSON"
        ]
        names = {
            item["function"]["name"] for item in resumed.requests[0]["tools"]
        }
        assert (
            "update_task_requirements" in names
            and "record_constraint" not in names
        )
    finally:
        (await restarted.aclose())


@async_helpers.async_case
async def test_limited_save_failure_reports_lost_history(
    tmp_path, sdk_scenario, monkeypatch
):
    (tmp_path / "A.java").write_text("class A {}")
    scenario = sdk_scenario(
        [
            sdk_fakes.Reply(
                tool="read_source_file",
                arguments={"path": "A.java"},
                finish="tool_calls",
            )
        ]
    )
    project = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(llm_request_limit=1), scenario.connection
    )

    async def fail_save(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(project.conversations, "save", fail_save)
    try:
        with pytest.raises(OSError, match="disk full") as caught:
            (await project.agent.run("调查 A.java"))
        assert any("会话未确认保存" in note for note in caught.value.__notes__)
        assert not (await project.conversations.load()).messages
    finally:
        (await project.aclose())


@async_helpers.async_case
async def test_existing_runtime_follows_new_session_without_resurrecting_old(
    tmp_path, sdk_scenario
):
    scenario = sdk_scenario(
        [sdk_fakes.Reply(text="旧回答"), sdk_fakes.Reply(text="新回答")]
    )
    first = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(), scenario.connection
    )
    other = await project_bootstrap.build_project_session(
        tmp_path, config.AppConfig(), sdk_scenario([]).connection
    )
    try:
        (await first.agent.run("OLD_SESSION_ONLY"))
        old = await first.conversations.load()
        new_id = await project_lifecycle.new_conversation(
            other, other.repair.store.load()
        )
        assert (
            await first.agent.run("新问题")
        ).status is result.RunStatus.COMPLETED
        assert "OLD_SESSION_ONLY" not in json.dumps(scenario.requests[-1])
        active = await first.conversations.load()
        assert active.summary.id == new_id
        archived = await first.conversations.store.get(
            conversation_id=old.summary.id
        )
        assert archived.summary.archived_at is not None
        with pytest.raises(sdk_conversations.ConversationConflict):
            (await first.conversations.save(old.summary, old.messages))
    finally:
        (await first.aclose())
        (await other.aclose())
