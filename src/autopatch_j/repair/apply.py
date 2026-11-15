"""人工批准后的补丁应用、进度记录和验证。"""

import asyncio
import pathlib

from autopatch_j import atomic_files
from autopatch_j import error_messages
from autopatch_j import errors
from autopatch_j import lifecycle
from autopatch_j.repair import edits
from autopatch_j.repair import models
from autopatch_j.repair import store
from autopatch_j.repair import verification
from autopatch_j.scanners import contracts
from autopatch_j.source import paths as repository_paths


class PatchApplier:
    """应用完整已审提案，记录实际写入，不管理模型候选。"""

    def __init__(
        self,
        root: pathlib.Path,
        repair_store: store.RepairStore,
        scanner: contracts.StaticScanner | None = None,
    ) -> None:
        self.root = root.resolve()
        self.store = repair_store
        self.scanner = scanner

    async def apply(self, expected: models.RepairState) -> models.ApplyResult:
        """预检及写入同锁完成，复扫不占业务锁；取消等待实际写入收尾。"""
        async with self.store.locked() as current:
            store.require_current(current, expected)
            written = await lifecycle.finish_io(
                asyncio.to_thread(self._write_proposal, current)
            )
        if isinstance(written, models.ApplyResult):
            return written
        current = written
        assert current.proposal is not None
        proposal = current.proposal
        try:
            checks = await lifecycle.finish_io(
                asyncio.to_thread(
                    verification.verify, self.root, proposal, self.scanner
                )
            )
        except (OSError, RuntimeError, ValueError) as exc:
            message = (
                str(exc)
                if isinstance(exc, errors.OperationError)
                else error_messages.failed("源码已应用，但复扫", "程序内部错误")
            )
            try:
                async with self.store.locked() as latest:
                    store.require_current(latest, current)
                    self.store.save(
                        store.changed(
                            current,
                            last_apply_error=message,
                            version=current.version + 1,
                        )
                    )
            except OSError, models.StateConflict, errors.OperationError:
                message += "\n" + error_messages.FAILURE_NOT_SAVED
            raise errors.OperationError(message) from exc
        try:
            async with self.store.locked() as latest:
                store.require_current(latest, current)
                self.store.save(
                    store.changed(
                        current, checks=checks, version=current.version + 1
                    )
                )
        except models.StateConflict as exc:
            raise models.StateConflict(
                error_messages.APPLIED_CHECKS_CONFLICT
            ) from exc
        except (OSError, errors.OperationError) as exc:
            raise errors.OperationError(
                error_messages.failed("源码已应用，但验证结果保存", str(exc))
            ) from exc
        return models.ApplyResult(
            status="applied",
            message="完整提案已应用。",
            progress=current.progress,
            checks=checks,
        )

    def _write_proposal(
        self, current: models.RepairState
    ) -> models.RepairState | models.ApplyResult:
        """调用方持锁；同步写入完整提案并保存真实进度。"""
        if current.status != "pending" or current.proposal is None:
            raise models.RepairError(
                error_messages.INTERRUPTED_APPLY
                if current.status in {"applying", "interrupted"}
                else error_messages.NO_PROPOSAL
            )
        proposal = current.proposal
        rejected = self._preflight_proposal(current, proposal)
        if rejected is not None:
            return rejected
        progress = tuple(
            models.FileProgress(path=item.path, status="not_written")
            for item in proposal.files
        )
        current = store.changed(
            current,
            version=current.version + 1,
            status="applying",
            progress=progress,
            last_apply_error=None,
        )
        self.store.save(current)  # 失败则不得写源码。
        current = self._write_files(current, proposal.files)
        current = store.changed(
            current,
            status="applied",
            version=current.version + 1,
            constraints=(),
            requested_paths=(),
        )
        try:
            self.store.save(current)
        except OSError as exc:
            raise errors.OperationError(
                error_messages.APPLIED_STATE_NOT_SAVED
                + "\n"
                + self._progress_message(current)
            ) from exc
        return current

    def _preflight_proposal(
        self, current: models.RepairState, proposal: models.Proposal
    ) -> models.ApplyResult | None:
        """完整预检；拒绝原因保存到当前任务，不写任何源码。"""
        try:
            for item in proposal.files:
                self._preflight(item)
            if proposal.target is not None:
                path = repository_paths.resolve_source_path(
                    self.root, proposal.target.identity.path
                )
                if (
                    edits.digest(path.read_bytes())
                    != proposal.target.source_sha256
                ):
                    raise models.RepairError("扫描目标已变化。")
        except (
            OSError,
            models.RepairError,
            atomic_files.ConcurrentWriteError,
            repository_paths.UnsafeRepoPathError,
        ) as exc:
            message = f"完整预检失败，未写任何文件：{exc}"
            rejected = store.changed(
                current,
                version=current.version + 1,
                last_apply_error=message,
            )
            try:
                self.store.save(rejected)
            except OSError as save_error:
                raise errors.OperationError(
                    message + f"；拒绝原因未保存：{save_error}"
                ) from exc
            if isinstance(exc, OSError):
                raise errors.OperationError(message) from exc
            return models.ApplyResult(
                status="rejected",
                message=message,
            )
        return None

    def _write_files(
        self,
        current: models.RepairState,
        prepared_files: tuple[models.PreparedFile, ...],
    ) -> models.RepairState:
        """持锁逐文件写入并保存进度，首次故障停止。"""
        for index, item in enumerate(prepared_files):
            write_started = False
            try:
                self._preflight(item)
                path = repository_paths.resolve_source_path(
                    self.root, item.path
                )
                write_started = True
                atomic_files.atomic_write(
                    path,
                    item.candidate,
                    expected=item.original,
                    mode=item.permission_mode,
                )
            except (
                OSError,
                models.RepairError,
                atomic_files.ConcurrentWriteError,
                repository_paths.UnsafeRepoPathError,
            ) as exc:
                if write_started:
                    progress = list(current.progress)
                    progress[index] = models.FileProgress(
                        path=item.path, status="uncertain"
                    )
                    current = store.changed(current, progress=tuple(progress))
                self._interrupted(
                    current,
                    error_messages.apply_interrupted(item.path, str(exc)),
                    exc,
                )
            updated_progress = list(current.progress)
            updated_progress[index] = models.FileProgress(
                path=item.path, status="written"
            )
            current = store.changed(current, progress=tuple(updated_progress))
            try:
                self.store.save(current)
            except OSError as exc:
                raise errors.OperationError(
                    error_messages.progress_not_saved(item.path)
                    + "\n"
                    + self._progress_message(current)
                ) from exc
        return current

    def inspect(
        self, state: models.RepairState
    ) -> tuple[models.FileProgress, ...]:
        """重启或中断后按落盘证据显示事实，不恢复执行，不把相等 bytes 当作执行证明。"""
        if state.proposal is None:
            return ()
        observations = []
        for item in state.proposal.files:
            raw = None
            try:
                path = repository_paths.resolve_source_path(
                    self.root, item.path
                )
                raw = path.read_bytes()
                if raw == item.candidate:
                    message = "当前 bytes 等于提案结果；需结合持久进度核查。"
                elif raw == item.original:
                    message = "当前 bytes 等于原始基线。"
                else:
                    message = "当前 bytes 既非基线也非结果，可能有外部修改。"
            except (
                OSError,
                models.RepairError,
                atomic_files.ConcurrentWriteError,
                repository_paths.UnsafeRepoPathError,
            ) as exc:
                raise errors.OperationError(
                    error_messages.source_unavailable(item.path, str(exc))
                    + "\n"
                    + self._progress_message(state)
                ) from exc
            recorded = next(
                (row for row in state.progress if row.path == item.path),
                models.FileProgress(path=item.path, status="uncertain"),
            )
            if recorded.status != "written" and raw != item.original:
                recorded = models.FileProgress(
                    path=item.path, status="uncertain"
                )
            observations.append(
                recorded.model_copy(update={"message": message})
            )
        return tuple(observations)

    def _preflight(self, item: models.PreparedFile) -> None:
        path = repository_paths.resolve_source_path(self.root, item.path)
        if (
            str(path) != item.resolved_path
            or path.read_bytes() != item.original
        ):
            raise models.RepairError(error_messages.preflight_failed(item.path))
        if (
            edits.digest(item.original) != item.original_sha256
            or edits.digest(item.candidate) != item.candidate_sha256
        ):
            raise models.RepairError(error_messages.proposal_invalid(item.path))

    def _interrupted(
        self, state: models.RepairState, message: str, cause: Exception
    ) -> None:
        interrupted = store.changed(
            state, status="interrupted", last_apply_error=message
        )
        try:
            self.store.save(interrupted)
        except OSError:
            message += "\n" + error_messages.FAILURE_NOT_SAVED
        raise errors.OperationError(
            message
            + "\n"
            + self._progress_message(state)
            + "\n"
            + error_messages.NOT_ROLLED_BACK
        ) from cause

    @staticmethod
    def _progress_message(state: models.RepairState) -> str:
        return error_messages.write_progress(
            [row.path for row in state.progress if row.status == "written"],
            [row.path for row in state.progress if row.status == "not_written"],
            [row.path for row in state.progress if row.status == "uncertain"],
        )
