"""原生异步终端取消、后台写入收尾和共享连接关闭。"""

# 验证真实 SDK 工作线程及 CLI 信号入口，故障注入需要访问这些边界。
# pylint: disable=protected-access

import asyncio
import io
import threading
from unittest import mock

from prompt_toolkit import input as prompt_input
from prompt_toolkit import output as prompt_output
from prompt_toolkit.application import current
from rich import console

from autopatch_j import atomic_files
from autopatch_j import config
from autopatch_j.cli import terminal
from autopatch_j.llm import factory
from autopatch_j.scanners.semgrep import runtime as scanner_runtime
from tests import async_helpers
from tests import repair_helpers


@async_helpers.async_case
async def test_native_prompt_cancels_model_then_accepts_help_and_closes_once(
    tmp_path, sdk_scenario, monkeypatch
):
    entered = asyncio.Event()
    cleaned = asyncio.Event()
    scenario = sdk_scenario([])

    async def respond():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    scenario.before_response = respond
    monkeypatch.setattr(
        factory, "build_model_connection", lambda _: scenario.connection()
    )
    cli = terminal.AutoPatchCli(tmp_path, config.AppConfig())
    await cli.start()
    project = cli.runtime
    assert project is not None and project.model_connection.client is not None
    client = project.model_connection.client
    close = mock.AsyncMock(wraps=client.close)
    monkeypatch.setattr(client, "close", close)
    output = io.StringIO()
    cli.renderer.console = console.Console(file=output, width=100)
    with prompt_input.create_pipe_input() as pipe:
        with current.create_app_session(
            input=pipe, output=prompt_output.DummyOutput()
        ):
            cli.prompt_session = cli.input_controller.create_prompt_session()
            run = asyncio.create_task(cli.run())
            try:
                pipe.send_text("调查当前代码\r")
                await asyncio.wait_for(entered.wait(), 3)
                cli._handle_interrupt(
                    0, None
                )  # pylint: disable=protected-access
                await asyncio.wait_for(cleaned.wait(), 2)
                pipe.send_text("/help\r/quit\r")
                assert await asyncio.wait_for(run, 5) == 0
            finally:
                if not run.done():
                    run.cancel()
                await asyncio.gather(run, return_exceptions=True)
    assert "命令帮助" in output.getvalue()
    assert not (await project.conversations.load()).messages
    assert project.model_connection.closed
    await cli.clear_runtime()
    close.assert_awaited_once()


@async_helpers.async_case
async def test_cancel_initialization_settles_worker_before_next_input(
    tmp_path, sdk_scenario, monkeypatch
):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def install(*unused_args, **unused_kwargs):
        entered.set()
        assert release.wait(5)
        finished.set()
        return scanner_runtime.RuntimeStatus("ready", "1.160.0", "1.160.0")

    monkeypatch.setattr(
        scanner_runtime, "install_managed_semgrep_runtime", install
    )
    monkeypatch.setattr(
        factory,
        "build_model_connection",
        lambda _: sdk_scenario([]).connection(),
    )
    cli = terminal.AutoPatchCli(tmp_path, config.AppConfig())
    await cli.start()
    cli.renderer = mock.MagicMock()
    cli.welcome_presenter = mock.MagicMock()
    commands = iter(["/init", "/help", "/quit"])
    observed = []

    async def prompt(*unused_args, **unused_kwargs):
        command = next(commands)
        if command == "/help":
            observed.append(finished.is_set())
            assert cli.runtime is not None
            observed.append(not cli.runtime.symbol_index.db_path.exists())
        return command

    cli.prompt_session = mock.MagicMock()
    cli.prompt_session.prompt_async = mock.AsyncMock(side_effect=prompt)
    run = asyncio.create_task(cli.run())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        cli._handle_interrupt(0, None)  # pylint: disable=protected-access
        await asyncio.sleep(0.1)
        assert not run.done() and not observed
        release.set()
        assert await asyncio.wait_for(run, 5) == 0
        assert observed == [True, True]
    finally:
        release.set()
        await asyncio.gather(run, return_exceptions=True)
        await cli.clear_runtime()


@async_helpers.async_case
async def test_cancel_apply_waits_for_actual_write_and_returns_applied_facts(
    tmp_path, monkeypatch
):
    repair, pending, applier = await repair_helpers.pending(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    original_write = atomic_files.atomic_write

    def write(path, content, **options):
        if path.name == "A.java":
            entered.set()
            assert release.wait(5)
        return original_write(path, content, **options)

    monkeypatch.setattr(atomic_files, "atomic_write", write)
    run = asyncio.create_task(applier.apply(pending))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        run.cancel()
        await asyncio.sleep(0.1)
        assert not run.done()
        assert b"n = 1" in (tmp_path / "A.java").read_bytes()
        release.set()
        outcome = await asyncio.wait_for(run, 5)
        assert outcome.status == "applied"
        assert repair.store.load().status == "applied"
        assert b"n = 2" in (tmp_path / "A.java").read_bytes()
    finally:
        release.set()
        await asyncio.gather(run, return_exceptions=True)
