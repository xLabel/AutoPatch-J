"""修复任务、写范围、问题判断及完整提案的状态转换。"""

import pathlib
import uuid

from autopatch_j import error_messages
from autopatch_j.repair import edits as patch_edits
from autopatch_j.repair import models
from autopatch_j.repair import store
from autopatch_j.scanners import evidence as scan_evidence
from autopatch_j.source import paths as repository_paths


class RepairTasks:
    """模型运行只准备候选状态；人工动作和最终提交在锁内核对原版本。"""

    def __init__(
        self, root: pathlib.Path, repair_store: store.RepairStore | None = None
    ) -> None:
        self.root = root.resolve()
        self.store = (
            repair_store
            if repair_store is not None
            else store.RepairStore(self.root)
        )

    def normalize_paths(self, paths: tuple[str, ...]) -> tuple[str, ...]:
        """写权限绑定确切的真实文件，不因目录、别名或 @ 引用自动扩大。"""
        result = []
        for name in paths:
            path = repository_paths.resolve_source_path(self.root, name)
            if not path.is_file():
                raise models.RepairError(
                    error_messages.scope_file_required(name)
                )
            relative = path.relative_to(self.root).as_posix()
            if relative in result:
                raise models.RepairError(error_messages.duplicate_file(name))
            result.append(relative)
        return tuple(result)

    def start(
        self, state: models.RepairState, goal: str, paths: tuple[str, ...]
    ) -> models.RepairState:
        """准备新任务及待用户确认的写范围，不应用源码修改。"""
        if state.status not in {"idle", "applied", "assessed"}:
            raise models.RepairError(error_messages.TASK_ACTIVE)
        if not goal.strip():
            raise models.RepairError(
                error_messages.empty_requirement("修复目标")
            )
        return models.RepairState(
            version=state.version,
            task_id=uuid.uuid4().hex,
            issue_id=uuid.uuid4().hex,
            goal=goal.strip(),
            requested_paths=self.normalize_paths(paths),
            status="investigating",
        )

    def request_scope(
        self, state: models.RepairState, paths: tuple[str, ...]
    ) -> models.RepairState:
        """返回追加写权限申请的候选状态，已有授权不变。"""
        if state.status not in {"investigating", "pending"}:
            raise models.RepairError(error_messages.TASK_NOT_EDITABLE)
        if not paths:
            raise models.RepairError(error_messages.EMPTY_SCOPE)
        normalized = self.normalize_paths(paths)
        additions = tuple(
            path for path in normalized if path not in state.write_paths
        )
        requested = tuple(dict.fromkeys((*state.requested_paths, *additions)))
        if requested == state.requested_paths:
            return state
        return store.changed(state, requested_paths=requested)

    async def approve_scope(
        self, expected: models.RepairState
    ) -> models.RepairState:
        """仅人工入口批准已展示的确切范围；不修改已有提案。"""
        async with self.store.locked() as current:
            store.require_current(current, expected)
            if not current.requested_paths or current.status not in {
                "investigating",
                "pending",
            }:
                raise models.RepairError(error_messages.NO_SCOPE)
            updated = store.changed(
                current,
                version=current.version + 1,
                write_paths=tuple(
                    dict.fromkeys(
                        (*current.write_paths, *current.requested_paths)
                    )
                ),
                requested_paths=(),
            )
            self.store.save(updated)
            return updated

    def prepare(
        self,
        state: models.RepairState,
        edits: tuple[models.FileEdit, ...],
        rationale: str,
        target: scan_evidence.FindingEvidence | None = None,
    ) -> models.RepairState:
        """完整准备后一次替换提案，任何失败均保留原候选和原待审提案。"""
        if state.status not in {"investigating", "pending"}:
            raise models.RepairError(error_messages.TASK_NOT_EDITABLE)
        if not edits or not rationale.strip():
            raise models.RepairError(error_messages.INCOMPLETE_PROPOSAL)
        paths = self.normalize_paths(tuple(item.path for item in edits))
        unauthorized = [path for path in paths if path not in state.write_paths]
        if unauthorized:
            raise models.RepairError(
                error_messages.unauthorized_file("、".join(unauthorized))
            )
        if state.proposal is not None and state.proposal.target != target:
            raise models.RepairError(error_messages.TARGET_CHANGED)
        prepared = tuple(
            patch_edits.prepare_file(self.root, edit) for edit in edits
        )
        if target is not None:
            path = repository_paths.resolve_source_path(
                self.root, target.identity.path
            )
            if patch_edits.digest(path.read_bytes()) != target.source_sha256:
                raise models.RepairError(error_messages.STALE_SCAN)
        proposal = models.Proposal(
            id=uuid.uuid4().hex,
            task_id=state.task_id or "",
            issue_id=state.issue_id or "",
            rationale=rationale,
            files=prepared,
            target=target,
        )
        return store.changed(
            state,
            proposal=proposal,
            status="pending",
            progress=(),
            checks=(),
            assessment=None,
            last_apply_error=None,
        )

    def assess(
        self, state: models.RepairState, assessment: models.Assessment
    ) -> models.RepairState:
        """返回带明确问题结论的状态；只有不修改结论结束该问题。"""
        if (
            state.status != "investigating"
            or state.issue_id != assessment.issue_id
        ):
            raise models.RepairError(error_messages.INVALID_ASSESSMENT)
        return store.changed(
            state,
            assessment=assessment,
            status=(
                "assessed"
                if assessment.outcome == "no_change"
                else "investigating"
            ),
            constraints=(
                () if assessment.outcome == "no_change" else state.constraints
            ),
            requested_paths=(
                ()
                if assessment.outcome == "no_change"
                else state.requested_paths
            ),
        )

    async def commit(
        self, expected: models.RepairState, candidate: models.RepairState
    ) -> models.RepairState:
        """模型完成或受限结束后提交，拒绝落后运行覆盖并发人工操作。"""
        async with self.store.locked() as current:
            store.require_current(current, expected)
            return self.save_candidate(current, candidate)

    def save_candidate(
        self, current: models.RepairState, candidate: models.RepairState
    ) -> models.RepairState:
        """仅供已持业务锁并核对版本的提交阶段调用。"""
        updated = store.changed(candidate, version=current.version + 1)
        self.store.save(updated)
        return updated

    async def discard(self, expected: models.RepairState) -> None:
        """仅丢弃仍待审的提案；中断写入必须由用户明确结束任务。"""
        async with self.store.locked() as current:
            store.require_current(current, expected)
            if current.status != "pending":
                raise models.RepairError(
                    error_messages.INTERRUPTED_DISCARD
                    if current.status in {"applying", "interrupted"}
                    else error_messages.NO_REVIEW_PROPOSAL
                )
            self.store.save(models.RepairState(version=current.version + 1))

    async def end(self, expected: models.RepairState) -> None:
        """显式结束任务；不回滚或删除已经写入的源码。"""
        async with self.store.locked() as current:
            store.require_current(current, expected)
            self.store.save(models.RepairState(version=current.version + 1))

    def update_task_requirements(
        self,
        state: models.RepairState,
        additions: tuple[str, ...],
        removals: tuple[str, ...],
        user_text: str,
    ) -> models.RepairState:
        """原子修订当前有效要求；新增摘自用户原文，撤回不得伪造已有项。"""
        if state.status not in {"investigating", "pending"}:
            raise models.RepairError(error_messages.NO_ACTIVE_TASK)
        added = tuple(dict.fromkeys(item.strip() for item in additions))
        removed = frozenset(item.strip() for item in removals)
        if "" in added or "" in removed:
            raise models.RepairError(
                error_messages.empty_requirement("任务要求")
            )
        unquoted = tuple(item for item in added if item not in user_text)
        if unquoted:
            raise models.RepairError(
                error_messages.unquoted_requirement("、".join(unquoted))
            )
        if removed.difference(state.constraints):
            raise models.RepairError(error_messages.UNKNOWN_REQUIREMENT)
        if removed.intersection(added):
            raise models.RepairError(error_messages.OVERLAPPING_REQUIREMENTS)
        requirements = tuple(
            dict.fromkeys(
                (
                    *[
                        item
                        for item in state.constraints
                        if item not in removed
                    ],
                    *added,
                )
            )
        )
        if requirements == state.constraints:
            return state
        return store.changed(state, constraints=requirements)
