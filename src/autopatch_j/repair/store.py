"""进程间互斥及修复状态的原子保存，不把损坏数据当作空任务。"""

from collections.abc import AsyncGenerator
import contextlib
import pathlib

import filelock
import pydantic

from autopatch_j import atomic_files
from autopatch_j import error_messages
from autopatch_j import errors
from autopatch_j.repair import models
from autopatch_j.source import paths as repository_paths


class RepairStore:
    """所有业务写操作共用同一个锁文件；锁文件从不随重置删除。"""

    def __init__(self, root: pathlib.Path) -> None:
        self.root = root.resolve()
        self.directory = repository_paths.get_project_state_dir(self.root)
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.resolve() != self.root / ".autopatch-j":
            raise models.RepairError(error_messages.STATE_REDIRECTED)
        self.path = self.directory / "repair.json"
        self.lock_path = self.directory / "repair.lock"

    @contextlib.asynccontextmanager
    async def locked(self) -> AsyncGenerator[models.RepairState]:
        """锁内重新读取当前状态；不跨模型调用或人工等待持锁。"""
        async with filelock.AsyncFileLock(
            self.lock_path, timeout=5, preserve_lock_file=True
        ):
            yield self.load()

    def load(self) -> models.RepairState:
        """仅文件不存在表示初始状态；损坏或旧 schema 明确拒绝。"""
        try:
            payload = self.path.read_bytes()
        except FileNotFoundError:
            return models.RepairState()
        try:
            return models.RepairState.model_validate_json(payload)
        except pydantic.ValidationError as exc:
            raise errors.OperationError(error_messages.STATE_CORRUPTED) from exc

    def save(self, state: models.RepairState) -> None:
        """由业务入口持锁调用；保存同一领域对象，不创建第二套快照。"""
        atomic_files.atomic_write(
            self.path,
            state.model_dump_json(indent=2).encode("utf-8"),
            expected=None,
        )


def changed(state: models.RepairState, **updates: object) -> models.RepairState:
    """合并后再次验证不变量，版本号只由业务提交入口推进。"""
    return models.RepairState.model_validate({**state.model_dump(), **updates})


def require_current(
    current: models.RepairState, expected: models.RepairState
) -> None:
    """核对锁内当前版本与调用者已查看的任务及提案，失配拒绝提交。"""
    if (current.version, current.task_id, current.issue_id, current.status) != (
        expected.version,
        expected.task_id,
        expected.issue_id,
        expected.status,
    ) or current.proposal != expected.proposal:
        raise models.StateConflict(error_messages.STATE_CONFLICT)
