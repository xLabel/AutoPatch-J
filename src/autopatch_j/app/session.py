"""项目服务引用及模型连接的唯一所有权。"""

import dataclasses

from autopatch_j import config
from autopatch_j.agent import conversations
from autopatch_j.agent import memory
from autopatch_j.agent import runner
from autopatch_j.llm import connection
from autopatch_j.repair import apply as patch_apply
from autopatch_j.repair import tasks
from autopatch_j.scanners import catalog
from autopatch_j.scanners import evidence
from autopatch_j.source import index as symbol_index
from autopatch_j.source import reader as source_reader


@dataclasses.dataclass(slots=True)
class ProjectSession:
    """当前项目服务及模型资源；调用方负责 aclose，关闭不删除持久数据。"""

    repair: tasks.RepairTasks
    patch_applier: patch_apply.PatchApplier
    evidence: evidence.ScanEvidenceService
    symbol_index: symbol_index.SymbolIndex
    source_reader: source_reader.SourceReader
    memory: memory.ProjectMemory
    conversations: conversations.ProjectConversations
    model_connection: connection.ModelConnection
    agent: runner.AgentRunner
    settings: config.AppConfig
    scanners: catalog.ScannerCatalog

    async def aclose(self) -> None:
        """关闭唯一模型运行资源，重复调用由其生命周期入口保证无副作用。"""
        await self.model_connection.aclose()
