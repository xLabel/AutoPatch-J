"""项目初始化、重置和新会话的跨服务协调。"""

import asyncio
import dataclasses
import sqlite3

from autopatch_j import error_messages
from autopatch_j import errors
from autopatch_j import lifecycle
from autopatch_j.app import session
from autopatch_j.repair import models
from autopatch_j.repair import store
from autopatch_j.scanners.semgrep import runtime as scanner_runtime


@dataclasses.dataclass(frozen=True, slots=True)
class InitializationResult:
    """扫描器与索引初始化的完成结果。"""

    scanner: scanner_runtime.RuntimeStatus
    index_stats: dict[str, int]


async def initialize_project(
    project: session.ProjectSession,
) -> InitializationResult:
    """当前 I/O 收尾后才传播取消，不启动依赖该步骤的后续工作。"""
    scanner = await lifecycle.finish_io(
        asyncio.to_thread(
            scanner_runtime.install_managed_semgrep_runtime,
            project.settings.semgrep_version,
            lock_timeout=project.settings.semgrep_install_lock_timeout,
        ),
        propagate_cancellation=True,
    )
    if scanner.status != "ready":
        raise errors.OperationError(
            error_messages.failed("扫描器初始化", scanner.message)
        ) from RuntimeError(scanner.message)
    stats = await lifecycle.finish_io(
        asyncio.to_thread(project.symbol_index.rebuild_index),
        propagate_cancellation=True,
    )
    return InitializationResult(scanner, stats)


async def reset_project(
    project: session.ProjectSession, expected: models.RepairState
) -> None:
    """同锁核对任务并清索引，不撤销已经写入的源码。

    Args:
        project: 当前项目服务及资源。
        expected: 用户作出决定时已展示的状态版本。

    Raises:
        models.StateConflict: 决定已经过期，任务与索引均不清理，资源保留。
        errors.OperationError: 任务已结束但索引清理失败，资源关闭，不回滚任务。
    """
    # 清理失败属于次生错误；任意清理异常都不能覆盖主业务异常。
    # pylint: disable=broad-exception-caught
    ended = False
    try:
        async with project.repair.store.locked() as current:
            store.require_current(current, expected)
            project.repair.store.save(
                models.RepairState(version=current.version + 1)
            )
            ended = True
            try:
                await lifecycle.finish_io(
                    asyncio.to_thread(project.symbol_index.clear)
                )
            except (OSError, ValueError, sqlite3.DatabaseError) as exc:
                raise errors.OperationError(
                    error_messages.incomplete_reset(str(exc))
                ) from exc
    except BaseException as exc:
        if ended:
            try:
                await project.aclose()
            except (
                Exception
            ) as close_error:  # pylint: disable=broad-exception-caught
                exc.add_note(
                    error_messages.failed("项目服务关闭", str(close_error))
                )
        raise
    else:
        await project.aclose()


async def new_conversation(
    project: session.ProjectSession, expected: models.RepairState
) -> str:
    """同锁结束已展示任务并切换会话，阻止旧运行晚到保存。"""
    async with project.repair.store.locked() as current:
        store.require_current(current, expected)
        project.repair.store.save(
            models.RepairState(version=current.version + 1)
        )
        try:
            return await project.conversations.new()
        except (OSError, sqlite3.DatabaseError, LookupError) as exc:
            raise errors.OperationError(
                error_messages.incomplete_new(str(exc))
            ) from exc
        except Exception as exc:
            exc.add_note(
                error_messages.incomplete_new(error_messages.INTERNAL_FAILURE)
            )
            raise
