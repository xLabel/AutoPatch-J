"""原生异步终端交互、当前操作取消及项目会话生命周期。"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
import pathlib
import signal
import types

import prompt_toolkit

from autopatch_j import config
from autopatch_j import error_messages
from autopatch_j import errors
from autopatch_j.app import bootstrap
from autopatch_j.app import lifecycle as project_lifecycle
from autopatch_j.app import session as project_session
from autopatch_j.cli import command_handlers
from autopatch_j.cli import command_router
from autopatch_j.cli import error_presenter
from autopatch_j.cli import input_controller
from autopatch_j.cli import input_router
from autopatch_j.cli import render
from autopatch_j.cli import welcome_presenter
from autopatch_j.llm import factory
from autopatch_j.repair import models as repair_models
from autopatch_j.repair import status as repair_status
from autopatch_j.scanners import catalog
from autopatch_j.source import paths as repository_paths
from autopatch_j.source import symbols


class AutoPatchCli:
    """AutoPatch-J 命令行应用入口。

    职责边界：
    1. 在同一事件循环中管理欢迎界面、退出信号和 prompt 会话。
    2. 接线应用运行时、命令及输入路由，确保退出收尾。
    3. 业务规则及跨服务维护由应用与领域组件负责。
    """

    def __init__(self, cwd: pathlib.Path, settings: config.AppConfig) -> None:
        """创建终端协作对象；项目服务在 start 中装配，不启动事件循环。"""
        startup_error: Exception | None = None
        try:
            self.cwd = cwd.resolve()
            self.repo_root: pathlib.Path | None = (
                repository_paths.discover_repo_root(self.cwd)
            )
        except OSError as exc:
            self.cwd = cwd
            self.repo_root = None
            startup_error = exc
        self.settings = settings
        self.scanners = catalog.ScannerCatalog.default(
            version=settings.semgrep_version, timeout=settings.scanner_timeout
        )
        self.renderer = render.CliRenderer()
        self.welcome_presenter = welcome_presenter.WelcomePresenter(
            self.renderer, debug_mode=settings.debug_mode
        )

        self.runtime: project_session.ProjectSession | None = None
        self.command_handlers = command_handlers.CommandHandlers(self)
        self.command_router = command_router.CommandRouter(
            self.command_handlers, self.renderer
        )
        self.input_router: input_router.UserInputRouter | None = None
        self.input_controller = input_controller.CliInputController(
            index_search=self._complete_paths,
            repo_root=self.repo_root,
            on_error=lambda operation, exc: self._render_runtime_error(
                exc, operation
            ),
        )
        self.prompt_session: prompt_toolkit.PromptSession[str] | None = None
        self.is_first_run: bool = False
        self._exit_finalized = False
        self._exit_code = 0
        self._started = False
        self._exit_requested = False
        self._operation_task: asyncio.Task[None] | None = None
        self.runtime_unavailable_reason = error_messages.RUNTIME_CLOSED
        self._startup_error = startup_error
        if startup_error is not None:
            self.runtime_unavailable_reason = error_messages.startup_failed(
                error_presenter.classify_reason(startup_error)
                or "无法访问项目目录"
            )

    async def start(self) -> None:
        """首次进入事件循环时装配项目；失败保留可用的终端命令。"""
        if self._started:
            return
        self._started = True
        if self.repo_root:
            index_db_path = self.repo_root / ".autopatch-j" / "index.db"
            try:
                self.is_first_run = not index_db_path.exists()
                await self.initialize_runtime(self.repo_root)
            # 启动项目服务失败不影响已经建立的终端壳。
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._startup_error = exc

    def _complete_paths(self, query: str) -> list[symbols.SymbolIndexEntry]:
        """补全可缺省；不适用的索引在欢迎页与状态页明确报告。"""
        if self.runtime is None:
            return []
        return self.runtime.symbol_index.search(
            query, kinds=["file", "dir"]
        ).entries

    def _handle_interrupt(
        self, signum: int, frame: types.FrameType | None
    ) -> None:
        """有异步操作时请求取消；空闲时用 KeyboardInterrupt 退出。"""
        del signum, frame
        if self._operation_task is not None:
            self._operation_task.cancel()
            return
        raise KeyboardInterrupt

    async def reset_project_state(
        self, expected: repair_models.RepairState
    ) -> None:
        """关闭当前运行时并清理工作台，保留会话、笔记和导出。"""
        if self.runtime is not None:
            try:
                await project_lifecycle.reset_project(self.runtime, expected)
            finally:
                if self.runtime.model_connection.closed:
                    self._detach_runtime()
        self._detach_runtime()
        self.is_first_run = True

    async def clear_runtime(self) -> None:
        """关闭并解除当前项目运行时，保留磁盘数据。"""
        try:
            if self.runtime is not None:
                await self.runtime.aclose()
        finally:
            self._detach_runtime()

    def _detach_runtime(self) -> None:
        self.runtime = None
        self.input_router = None
        self.command_handlers.displayed_state = None
        self.runtime_unavailable_reason = error_messages.RUNTIME_CLOSED

    async def _finalize_cli_exit(self, message: str | None = None) -> None:
        """仅执行一次退出收尾，关闭失败报告为次生错误。"""
        if self._exit_finalized:
            return
        self._exit_finalized = True
        runtime = self.runtime
        if runtime is not None:
            try:
                await runtime.aclose()
            # 退出边界保留主失败；收尾异常只显示，不阻止退出。
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._exit_code = 1
                error_presenter.print_error(
                    self.renderer,
                    error_messages.close_failed(
                        error_presenter.classify_reason(exc) or "程序内部错误",
                        exiting=True,
                    ),
                )
                for note in getattr(exc, "__notes__", ()):
                    error_presenter.print_error(self.renderer, note, plain=True)
        if message:
            self.renderer.print_plain(message)

    async def request_exit(self, message: str | None = None) -> None:
        """完成资源关闭和退出提示，再终止 CLI。"""
        self._exit_requested = True
        await self._finalize_cli_exit(message)

    async def run(self) -> int:
        """运行交互，用户取消正常退出；任何退出路径均关闭当前运行资源。"""
        previous_signal = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self._handle_interrupt)
        try:
            await self.start()
            code = await self._run_interaction()
        except asyncio.CancelledError, EOFError, KeyboardInterrupt:
            code = 0
        # 业务和辅助错误已在各操作边界隔离；此处仅处理终端自身无法维持。
        except Exception as exc:  # pylint: disable=broad-exception-caught
            error_presenter.print_error(
                self.renderer,
                error_messages.input_unavailable(
                    error_presenter.classify_reason(exc) or "程序内部错误"
                ),
            )
            code = 1
        finally:
            try:
                await self._finalize_cli_exit()
            finally:
                signal.signal(signal.SIGINT, previous_signal)
        return max(code, self._exit_code)

    async def _run_interaction(self) -> int:
        """逐条路由输入并展示当前审核项；普通命令错误报告后继续输入。"""
        if not self._ensure_prompt_session():
            await self._finalize_cli_exit()
            return 1

        if self._startup_error is not None:
            self._render_runtime_error(self._startup_error, "项目服务启动")
            self._startup_error = None
        try:
            self.welcome_presenter.render(
                self.repo_root, self.is_first_run, self.runtime
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self._render_runtime_error(exc, "界面内容显示")
        self._refresh_display()
        assert self.prompt_session is not None
        while True:
            displayed = self.command_handlers.displayed_state
            prompt_prefix = "autopatch-j"
            if displayed is not None:
                prompt_prefix = f"{displayed.status} autopatch-j"
            # 读取输入的故障与业务操作分开，终端真正不可用时交外层退出。
            try:
                user_input = (
                    await self.input_controller.read_input(
                        self.prompt_session,
                        prompt_toolkit.HTML(f"{prompt_prefix}> "),
                    )
                ).strip()
            except EOFError, KeyboardInterrupt:
                break
            for (
                history_operation,
                history_error,
            ) in self.input_controller.take_history_errors():
                self._render_runtime_error(history_error, history_operation)
            if not user_input:
                continue
            command = user_input.split(maxsplit=1)[0].lower()
            operation = "Agent" if not user_input.startswith("/") else command
            if command == "/memory":
                arguments = user_input.split()
                operation = {
                    "status": "笔记列表读取",
                    "list": "笔记列表读取",
                    "show": "笔记读取",
                    "forget": "笔记删除",
                    "clear": "笔记清空",
                    "export": "笔记导出",
                }.get(arguments[1] if len(arguments) > 1 else "", "笔记操作")
            try:
                if command in {
                    "apply",
                    "allow",
                    "discard",
                    "abort",
                    "/new",
                    "/reset",
                }:
                    if displayed is None:
                        if self._refresh_display():
                            error_presenter.print_error(
                                self.renderer, error_messages.REVIEW_REQUIRED
                            )
                        elif self.runtime is None:
                            error_presenter.print_error(
                                self.renderer, self.runtime_unavailable_reason
                            )
                        continue
                if user_input.startswith("/"):
                    await self._perform_operation(
                        self.command_router.handle_command(user_input)
                    )
                    if self._exit_requested:
                        break
                    if command in {"/init", "/status", "/new", "/reset"}:
                        self._refresh_display()
                    continue

                if self.input_router is None:
                    error_presenter.print_error(
                        self.renderer, self.runtime_unavailable_reason
                    )
                    continue
                if displayed is None:
                    if not self._refresh_display():
                        continue
                    displayed = self.command_handlers.displayed_state
                assert displayed is not None
                operation = {
                    "apply": "补丁应用",
                    "allow": "写入范围批准",
                    "discard": "提案丢弃",
                    "abort": "任务结束",
                }.get(command, "Agent")
                await self._perform_operation(
                    self.input_router.handle_input(user_input, displayed)
                )
                self._refresh_display()
            except asyncio.CancelledError:
                self.renderer.print_plain(
                    "操作已取消；已开始的存储已完成收尾。"
                )
                self._refresh_display()
            except repair_models.RepairError as exc:
                self._render_runtime_error(exc, operation)
                self._refresh_display()
            # 当前操作隔离边界；故障不能留下可供再次审核的旧画面。
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self.command_handlers.displayed_state = None
                self._render_runtime_error(exc, operation)
            finally:
                if (
                    self.runtime is not None
                    and self.runtime.model_connection.closed
                ):
                    self._detach_runtime()

        return 0

    async def _perform_operation(
        self, operation: Coroutine[None, None, None]
    ) -> None:
        """取消仅作用于当前操作，等待其存储和资源清理后再接收输入。"""
        self._operation_task = asyncio.create_task(operation)
        try:
            await self._operation_task
        finally:
            self._operation_task = None

    def _refresh_display(self) -> bool:
        """完整读取和展示成功后才发布人工操作的快照。"""
        self.command_handlers.displayed_state = None
        if self.runtime is None:
            return False
        operation = "任务状态读取"
        try:
            displayed = self.runtime.repair.store.load()
            operation = "提案预览"
            interrupted_files = (
                self.runtime.patch_applier.inspect(displayed)
                if displayed.status in {"applying", "interrupted"}
                else ()
            )
            applied_status = (
                repair_status.describe(
                    self.runtime.repair.root, displayed, displayed
                )
                if displayed.status == "applied"
                else None
            )
            self.renderer.print_repair(
                displayed,
                interrupted_files=interrupted_files,
                applied_status=applied_status,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self._render_runtime_error(exc, operation)
            return False
        self.command_handlers.displayed_state = displayed
        return True

    def _render_runtime_error(
        self, exc: Exception, operation: str = "操作"
    ) -> None:
        """以当前项目状态选择错误提示。"""
        error_presenter.present(
            self.renderer,
            exc,
            operation,
            debug_mode=self.settings.debug_mode,
            runtime_unavailable_reason=(
                self.runtime_unavailable_reason
                if self.runtime is None
                else None
            ),
        )

    def _ensure_prompt_session(self) -> bool:
        """创建输入会话；环境初始化失败返回 False 供外层退出。"""
        if self.prompt_session is not None:
            return True
        try:
            self.prompt_session = self.input_controller.create_prompt_session()
            return True
        # 交互环境初始化边界：任意后端错误都应报告并退出输入循环。
        except Exception as exc:  # pylint: disable=broad-exception-caught
            error_presenter.print_error(
                self.renderer,
                error_messages.input_unavailable(
                    error_presenter.classify_reason(exc) or "程序内部错误"
                ),
            )
            return False

    async def initialize_runtime(self, repo_root: pathlib.Path) -> None:
        """先关闭旧运行时，再为目标项目装配业务服务与路由。"""
        if self.runtime is not None:
            try:
                await self.runtime.aclose()
            finally:
                self._detach_runtime()
        try:
            self.runtime = await bootstrap.build_project_session(
                repo_root,
                self.settings,
                model_factory=lambda: factory.build_model_connection(
                    self.settings
                ),
                scanners=self.scanners,
            )
        except Exception as exc:
            reason = self.settings.llm_unavailable_reason()
            self.runtime_unavailable_reason = (
                error_messages.unavailable("Agent", reason)
                if reason
                else error_messages.startup_failed(
                    str(exc)
                    if isinstance(exc, errors.OperationError)
                    else error_presenter.classify_reason(exc) or "程序内部错误"
                )
            )
            raise
        self.runtime_unavailable_reason = ""
        self._exit_finalized = False
        self.input_controller.set_repo_root(repo_root)
        self.input_controller.resume_path_completion()
        self.input_router = input_router.UserInputRouter(
            self.runtime, self.renderer
        )


def main() -> int:
    """启动交互式 CLI，并返回进程退出码。"""
    cli = AutoPatchCli(pathlib.Path("."), config.AppConfig.from_env())
    return asyncio.run(cli.run())
