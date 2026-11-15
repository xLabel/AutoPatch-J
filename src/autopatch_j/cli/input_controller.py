"""prompt-toolkit 输入会话、按键绑定及补全接受策略。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
import inspect
import pathlib
import re
from typing import Callable
from typing import override

import prompt_toolkit
from prompt_toolkit import application as prompt_application
from prompt_toolkit import buffer as prompt_buffer
from prompt_toolkit import completion as prompt_completion
from prompt_toolkit import history as prompt_toolkit_history
from prompt_toolkit import key_binding
from prompt_toolkit import styles
from prompt_toolkit.application import current
from prompt_toolkit.key_binding import key_processor

from autopatch_j import error_messages
from autopatch_j.cli import completer
from autopatch_j.source import symbols


class _CliHistory(prompt_toolkit_history.FileHistory):
    """历史文件故障仅停止对应历史操作，不进入原生异常弹屏。"""

    def __init__(
        self,
        path: pathlib.Path,
        on_error: Callable[[str, Exception], Awaitable[None]],
    ) -> None:
        super().__init__(str(path))
        self.path = path
        self.on_error = on_error
        self.read_failed = False
        self.write_failed = False
        self.pending_errors: list[tuple[str, Exception]] = []

    def _check_directory(self) -> None:
        if self.path.parent.is_symlink():
            raise ValueError(error_messages.STATE_REDIRECTED)

    @override
    async def load(self) -> AsyncGenerator[str]:
        if self.read_failed:
            return
        try:
            self._check_directory()
            try:
                self.path.stat()
            except FileNotFoundError:
                pass
            async for entry in super().load():
                yield entry
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.read_failed = True
            await self.on_error("输入历史读取", exc)

    @override
    def append_string(self, string: str) -> None:
        if self.write_failed:
            return
        try:
            self._check_directory()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.store_string(string)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.write_failed = True
            # accept_handler 已接受输入；由主循环在执行业务前报告。
            self.pending_errors.append(("输入历史保存", exc))
        else:
            self._loaded_strings.insert(0, string)


class CliInputController:
    """CLI 输入层适配器，负责 prompt_toolkit 会话、历史记录和补全交互。"""

    def __init__(
        self,
        index_search: Callable[[str], list[symbols.SymbolIndexEntry]],
        repo_root: pathlib.Path | None,
        on_error: (
            Callable[[str, Exception], Awaitable[None] | None] | None
        ) = None,
    ) -> None:
        self._index_search = index_search
        self._repo_root = repo_root
        self._on_error = on_error
        self._completer = completer.AutoPatchCompleter(
            index_search, self._report_input_error
        )
        self._history: _CliHistory | None = None
        self._active_input_application: object | None = None
        self._bound_buffer: prompt_buffer.Buffer | None = None

    async def _report_input_error(self, operation: str, exc: Exception) -> None:
        """安全展示后台错误；基本输出失败时终止当前输入应用。"""
        # 错误展示自身失败时，必须结束输入应用并交外层收尾。
        # pylint: disable=broad-exception-caught
        if self._on_error is None:
            raise exc
        try:
            async with prompt_application.in_terminal():
                outcome = self._on_error(operation, exc)
                if inspect.isawaitable(outcome):
                    await outcome
        except (
            Exception
        ) as output_error:  # pylint: disable=broad-exception-caught
            application = current.get_app_or_none()
            if application is None or application.is_done:
                raise
            application.exit(exception=output_error)

    def prepare_prompt(
        self, unused_buffer: prompt_buffer.Buffer | None = None
    ) -> None:
        """接管原生输入应用的未处理后台错误，避免默认堆栈和回车弹屏。"""
        application = current.get_app_or_none()
        if (
            application is None
            or not application.is_running
            or application is self._active_input_application
        ):
            return
        self._active_input_application = application
        loop = asyncio.get_running_loop()
        reported = False

        def report(
            unused_loop: asyncio.AbstractEventLoop, context: dict[str, object]
        ) -> None:
            nonlocal reported
            error = context.get("exception")
            if isinstance(error, BaseException) and not isinstance(
                error, Exception
            ):
                if not application.is_done:
                    application.exit(exception=error)
                return
            if reported:
                return
            reported = True
            if not isinstance(error, Exception):
                error = RuntimeError(error_messages.INTERNAL_FAILURE)
            if application.is_done:
                loop.create_task(
                    self._report_input_error("输入辅助功能", error)
                )
            else:
                application.create_background_task(
                    self._report_input_error("输入辅助功能", error)
                )

        loop.set_exception_handler(report)

    async def read_input(
        self,
        session: prompt_toolkit.PromptSession[str],
        message: prompt_toolkit.HTML,
    ) -> str:
        """异步读取一条输入，临时接管本次 prompt 的后台异常。"""
        buffer = session.default_buffer
        if (
            isinstance(buffer, prompt_buffer.Buffer)
            and buffer is not self._bound_buffer
        ):
            buffer.on_text_changed += self.prepare_prompt
            self._bound_buffer = buffer
        self._active_input_application = None
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        try:
            return await session.prompt_async(
                message, pre_run=self.prepare_prompt
            )
        finally:
            loop.set_exception_handler(previous_handler)

    def resume_path_completion(self) -> None:
        self._completer.path_completion_failed = False

    def take_history_errors(self) -> list[tuple[str, Exception]]:
        if self._history is None:
            return []
        errors = self._history.pending_errors[:]
        self._history.pending_errors.clear()
        return errors

    def set_repo_root(self, repo_root: pathlib.Path | None) -> None:
        """更新下次创建输入会话时使用的项目历史目录。"""
        self._repo_root = repo_root

    def create_prompt_session(self) -> prompt_toolkit.PromptSession[str]:
        """创建带项目历史和补全按键的会话；环境不可用时由调用方处理异常。"""
        key_bindings = key_binding.KeyBindings()

        @key_bindings.add("enter")
        def _(event: key_processor.KeyPressEvent) -> None:
            buffer = event.app.current_buffer
            if buffer.complete_state:
                changed = self.accept_completion(buffer)
                if changed:
                    return
            buffer.validate_and_handle()

        @key_bindings.add("tab")
        def _(event: key_processor.KeyPressEvent) -> None:
            buffer = event.app.current_buffer
            self.accept_completion(buffer)

        custom_style = styles.Style.from_dict(
            {
                "completion-menu.completion": "bg:#333333 #ffffff",
                "completion-menu.completion.current": "bg:#007acc #ffffff bold",
                "completion-menu.meta.completion": "bg:#222222 #888888",
                "completion-menu.meta.completion.current": "bg:#007acc #ffffff",
            }
        )

        history = None
        if self._repo_root:
            path = self._repo_root / ".autopatch-j" / "history.txt"
            if self._on_error is not None:
                self._history = _CliHistory(path, self._report_input_error)
                history = self._history
            else:
                history = prompt_toolkit_history.FileHistory(str(path))

        session = prompt_toolkit.PromptSession(
            completer=self._completer,
            key_bindings=key_bindings,
            style=custom_style,
            complete_while_typing=True,
            history=history,
        )

        def auto_select_first(buffer: prompt_buffer.Buffer) -> None:
            self.select_first_completion(buffer)

        session.default_buffer.on_completions_changed += auto_select_first
        return session

    def pick_active_completion(
        self, buffer: prompt_buffer.Buffer
    ) -> prompt_completion.Completion | None:
        """返回当前选中候选，尚未选择时返回首项，没有候选则为 None。"""
        state = getattr(buffer, "complete_state", None)
        if not state:
            return None
        completions = getattr(state, "completions", None) or []
        index = getattr(state, "complete_index", None)
        if isinstance(index, int) and 0 <= index < len(completions):
            return completions[index]
        return completions[0] if completions else None

    def accept_completion(self, buffer: prompt_buffer.Buffer) -> bool:
        """应用候选并按 @路径语义补空格，返回输入或游标是否改变。"""
        append_space = self.should_append_space_after_completion(buffer)
        completion = self.pick_active_completion(buffer)
        if completion is None:
            buffer.start_completion(select_first=False)
            append_space = self.should_append_space_after_completion(buffer)
            completion = self.pick_active_completion(buffer)
        if completion is None:
            return False

        before_text = getattr(buffer, "text", None)
        before_cursor = getattr(buffer.document, "cursor_position", None)
        buffer.apply_completion(completion)
        changed = (
            getattr(buffer, "text", None) != before_text
            or getattr(buffer.document, "cursor_position", None)
            != before_cursor
        )
        current_char = getattr(buffer.document, "current_char", "")
        if append_space and (
            current_char is None or not str(current_char).isspace()
        ):
            buffer.insert_text(" ")
            changed = True
        return changed

    def select_first_completion(self, buffer: prompt_buffer.Buffer) -> bool:
        """在尚未选中候选时选择第一项并刷新界面。"""
        state = getattr(buffer, "complete_state", None)
        if not state:
            return False
        completions = getattr(state, "completions", None) or []
        index = getattr(state, "complete_index", None)
        if not completions or (
            isinstance(index, int) and 0 <= index < len(completions)
        ):
            return False
        state.go_to_index(0)
        current.get_app().invalidate()
        return True

    def should_append_space_after_completion(
        self, buffer: prompt_buffer.Buffer
    ) -> bool:
        """补全前输入是否为 @路径，用于判断接受候选后是否补空格。"""
        state = getattr(buffer, "complete_state", None)
        if not state:
            return False
        original_document = getattr(state, "original_document", None)
        if not original_document:
            return False
        return bool(
            re.search(r"(^|\s)@[^\s@]*$", original_document.text_before_cursor)
        )
