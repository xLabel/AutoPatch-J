"""一次 SDK 运行的业务依赖与暂存状态，不拥有另一套会话或 Memory。"""

import dataclasses
import pathlib

from autopatch_j.repair import models
from autopatch_j.repair import status
from autopatch_j.repair import store
from autopatch_j.repair import tasks
from autopatch_j.scanners import evidence
from autopatch_j.source import index as symbol_index
from autopatch_j.source import paths as repository_paths
from autopatch_j.source import reader as source_reader


@dataclasses.dataclass(frozen=True, slots=True)
class AgentDependencies:
    """项目会话共享的服务，不保存任何一轮的暂存提案。"""

    repo_root: pathlib.Path
    repair: tasks.RepairTasks
    evidence: evidence.ScanEvidenceService
    source_reader: source_reader.SourceReader
    symbol_index: symbol_index.SymbolIndex
    ignored_dirs: frozenset[str] = repository_paths.IGNORED_DIRS


@dataclasses.dataclass
class AgentRunContext:
    """一次 SDK 运行的暂存业务状态，成功提交前不改变持久提案。"""

    repo_root: pathlib.Path
    repair: tasks.RepairTasks
    evidence: evidence.ScanEvidenceService
    source_reader: source_reader.SourceReader
    symbol_index: symbol_index.SymbolIndex
    draft_state: models.RepairState
    user_request: str
    notices: list[str] = dataclasses.field(default_factory=list)
    baseline_state: models.RepairState | None = None
    ignored_dirs: frozenset[str] = repository_paths.IGNORED_DIRS

    async def require_current(self) -> models.RepairState:
        """只核对基线，不把另一运行的持久状态换入工作副本。"""
        if self.baseline_state is None:
            raise RuntimeError("Agent 运行尚未取得持久业务基线。")
        async with self.repair.store.locked() as latest:
            store.require_current(latest, self.baseline_state)
        return self.baseline_state

    async def repair_status(self) -> status.RepairStatus:
        """模型指令与只读工具共用相同事实及新鲜度语义。"""
        baseline = await self.require_current()
        return status.describe(self.repo_root, self.draft_state, baseline)
