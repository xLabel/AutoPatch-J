"""统一项目 Agent，SDK 拥有模型循环、工具纠错、流处理和上下文摘要。"""

import asyncio
import dataclasses

import pydantic_ai
from pydantic_ai import exceptions
from pydantic_ai import messages
from pydantic_ai import usage
from pydantic_ai_harness import compaction
from pydantic_ai_harness import detect_loops
from pydantic_ai_harness import memory as sdk_memory
from pydantic_ai_harness.step_persistence import (
    conversations as sdk_conversations,
)

from autopatch_j import error_messages
from autopatch_j.agent import callbacks
from autopatch_j.agent import capabilities
from autopatch_j.agent import context as run_context
from autopatch_j.agent import conversations
from autopatch_j.agent import instructions
from autopatch_j.agent import memory
from autopatch_j.agent import result
from autopatch_j.agent.tools import registration as sdk
from autopatch_j.llm import connection
from autopatch_j.llm import policy
from autopatch_j.repair import models
from autopatch_j.repair import store


@dataclasses.dataclass(frozen=True)
class _ExecutedRun:
    """正常或触限的原生消息，待业务版本核对后才可持久化。"""

    outcome: result.AgentRunResult
    history: list[messages.ModelMessage]


class AgentRunner:
    """一次运行准备业务候选，正常或受限结束后才通过业务入口提交。"""

    def __init__(
        self,
        dependencies: run_context.AgentDependencies,
        model_connection: connection.ModelConnection,
        conversation_store: conversations.ProjectConversations,
        memory_store: memory.ProjectMemory,
        *,
        request_limit: int | None,
    ) -> None:
        self.dependencies = dependencies
        self.model_connection = model_connection
        self.conversations = conversation_store
        self.memory = memory_store
        self.request_limit = request_limit

    @property
    def model_label(self) -> str:
        """当前有效配置的模型名。"""
        return self.model_connection.profile.model

    async def run(
        self,
        user_request: str,
        *,
        output: callbacks.AgentCallbacks | None = None,
    ) -> result.AgentRunResult:
        """提交前取消保留原提案；最终存储收尾后返回实际结果。"""
        if self.model_connection.closed:
            raise RuntimeError("模型连接已关闭。")
        services = self.dependencies
        current = run_context.AgentRunContext(
            services.repo_root,
            services.repair,
            services.evidence,
            services.source_reader,
            services.symbol_index,
            models.RepairState(),
            user_request,
            ignored_dirs=services.ignored_dirs,
        )
        output_callbacks = output or callbacks.AgentCallbacks()
        try:
            outcome = await self._run(current, output_callbacks)
        except asyncio.CancelledError:
            outcome = result.AgentRunResult(
                "用户已取消，本轮未提交暂存提案，原任务和提案保留。",
                result.RunStatus.CANCELLED,
            )
        for notice in current.notices:
            if output_callbacks.on_observation:
                output_callbacks.on_observation(notice, notice)
        return outcome

    async def _run(
        self,
        current: run_context.AgentRunContext,
        output: callbacks.AgentCallbacks,
    ) -> result.AgentRunResult:
        """短存储操作共享业务锁，模型运行和取证留在锁外。"""
        async with current.repair.store.locked() as initial:
            current.draft_state = initial
            current.baseline_state = initial
            saved = await self.conversations.load()
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        executed = await self._execute(current, output, saved)
        committed = False
        history_saved = False
        try:
            async with current.repair.store.locked() as latest:
                store.require_current(latest, initial)
                if current.draft_state != initial:
                    current.repair.save_candidate(latest, current.draft_state)
                    committed = True
                await self._save_history(saved, executed)
                history_saved = True
        except asyncio.CancelledError:
            if not history_saved:
                raise
            # filelock 等待释放完成后才传播取消；已保存的结果不能误报为未提交。
        except Exception as exc:
            exc.add_note(executed.outcome.final_answer)
            exc.add_note(error_messages.history_not_saved(committed=committed))
            raise
        if executed.outcome.status is result.RunStatus.LIMITED:
            return dataclasses.replace(
                executed.outcome,
                final_answer=executed.outcome.final_answer
                + "会话进展已保存，可输入继续。源码仍须人工 apply。",
            )
        return executed.outcome

    async def _save_history(
        self,
        saved: sdk_conversations.SavedConversation,
        executed: _ExecutedRun,
    ) -> None:
        """在业务锁内保存原生历史；失败交上层报告实际提交事实。"""
        summary = dataclasses.replace(
            saved.summary,
            outcome=(
                "completed"
                if executed.outcome.status is result.RunStatus.COMPLETED
                else "ready"
            ),
        )
        try:
            await self.conversations.save(summary, executed.history)
        except sdk_conversations.ConversationConflict as exc:
            raise models.StateConflict(
                error_messages.CONVERSATION_CONFLICT
            ) from exc
        except Exception as exc:
            exc.add_note(error_messages.answer_not_saved("存储操作未完成"))
            raise

    def _build_agent(
        self,
        current: run_context.AgentRunContext,
        output: callbacks.AgentCallbacks,
    ) -> pydantic_ai.Agent[run_context.AgentRunContext, str]:
        """为本轮绑定原生摘要、Memory、工具和结束保护。"""
        profile = self.model_connection.profile
        settings = policy.request_settings(profile)
        summary = compaction.SummarizingCompaction[run_context.AgentRunContext](
            max_tokens=int(profile.input_capacity * 0.85),
            model_settings=settings,
            summarization_capabilities=[policy.FinishGuard()],
            tool_return_max_chars=None,
        )
        notebook = sdk_memory.Memory[run_context.AgentRunContext](
            self.memory.store,
            namespace="project",
            agent_name="main",
            guidance=instructions.MEMORY_GUIDANCE,
            injection_errors="raise",
        )
        guides = current.source_reader.read_guidance()
        project_guidance = "\n\n".join(
            (
                f"## 项目规范来源 {guide.path}（范围 {guide.start_line}-"
                f"{guide.end_line}，截断={guide.truncated}）\n{guide.code}"
            )
            for guide in guides
        )

        native: pydantic_ai.Agent[run_context.AgentRunContext, str] = (
            pydantic_ai.Agent(
                self.model_connection.model,
                instructions=instructions.SYSTEM + "\n" + project_guidance,
                deps_type=run_context.AgentRunContext,
                toolsets=[sdk.build_toolset(current)],
                capabilities=[
                    capabilities.AgentRunPolicy(output),
                    summary,
                    notebook,
                    detect_loops.DetectLoops(),
                    policy.FinishGuard(),
                ],
                model_settings=settings,
            )
        )
        return native

    async def _execute(
        self,
        current: run_context.AgentRunContext,
        output: callbacks.AgentCallbacks,
        saved: sdk_conversations.SavedConversation,
    ) -> _ExecutedRun:
        """执行一次原生运行，返回候选与消息；业务和会话由外层依次提交。"""
        native = self._build_agent(current, output)
        history = saved.messages
        # 运行协程内捕获原生消息，供最终版本核对后提交。
        with pydantic_ai.capture_run_messages() as captured:
            try:
                completed = await native.run(
                    compaction.pin(current.user_request).content,
                    deps=current,
                    message_history=history,
                    conversation_id=saved.summary.id,
                    usage_limits=usage.UsageLimits(
                        request_limit=self.request_limit
                    ),
                    event_stream_handler=output.handle_stream_events,
                )
                outcome = result.AgentRunResult(completed.output)
            except (
                exceptions.UsageLimitExceeded,
                detect_loops.LoopDetectedError,
            ):
                outcome = result.AgentRunResult(
                    "本轮请求额度或循环保护已触发，任务未完整完成。",
                    result.RunStatus.LIMITED,
                )
        return _ExecutedRun(
            outcome,
            _unpin_history(captured),
        )


def _unpin_history(
    history: list[messages.ModelMessage],
) -> list[messages.ModelMessage]:
    """仅当前请求受 pin 保护；旧用户轮次仍可在将来压缩。"""
    unpinned_history = []
    for message in history:
        if isinstance(message, messages.ModelRequest):
            parts = []
            for part in message.parts:
                if compaction.is_pinned(part):
                    assert isinstance(
                        part, messages.UserPromptPart
                    ) and not isinstance(part.content, str)
                    part = dataclasses.replace(
                        part,
                        content=[
                            (
                                dataclasses.replace(item, metadata=None)
                                if isinstance(item, messages.TextContent)
                                else item
                            )
                            for item in part.content
                        ],
                    )
                parts.append(part)
            message = dataclasses.replace(message, parts=parts)
        unpinned_history.append(message)
    return unpinned_history
