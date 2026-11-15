"""按项目配置装配领域服务、Agent 和模型连接。"""

from collections.abc import Awaitable
from collections.abc import Callable
import pathlib

from autopatch_j import config
from autopatch_j import error_messages
from autopatch_j.agent import context as run_context
from autopatch_j.agent import conversations
from autopatch_j.agent import memory
from autopatch_j.agent import runner
from autopatch_j.app import session
from autopatch_j.llm import connection
from autopatch_j.llm import factory
from autopatch_j.repair import apply as patch_apply
from autopatch_j.repair import store
from autopatch_j.repair import tasks
from autopatch_j.scanners import catalog
from autopatch_j.scanners import evidence
from autopatch_j.source import index as symbol_index
from autopatch_j.source import reader as source_reader


async def build_project_session(
    repo_root: pathlib.Path,
    settings: config.AppConfig,
    model_factory: (
        Callable[[], Awaitable[connection.ModelConnection]] | None
    ) = None,
    *,
    scanners: catalog.ScannerCatalog | None = None,
) -> session.ProjectSession:
    """装配本地项目服务，失败时关闭本次取得的模型资源。

    Args:
        repo_root: 已确定的项目根目录，会在其中创建本地状态存储。
        settings: 本次启动显式读取的不可变配置。
        model_factory: 可注入不联网的模型工厂；返回资源的所有权移交给项目。
        scanners: 可选的实例级扫描器清单；缺省按 settings 创建。

    Returns:
        调用方负责关闭的项目运行时。模型配置无效时项目服务装配失败，CLI 可继续诊断。
    """
    # 装配失败后的清理边界，保留原始异常并附加任意次生关闭故障。
    # pylint: disable=broad-exception-caught
    model_connection = (
        await model_factory()
        if model_factory
        else await factory.build_model_connection(settings)
    )
    try:
        root = repo_root.resolve()
        scanners = scanners or catalog.ScannerCatalog.default(
            version=settings.semgrep_version, timeout=settings.scanner_timeout
        )
        scanner = scanners.get(catalog.DEFAULT_SCANNER_NAME)
        repair_store = store.RepairStore(root)
        repair = tasks.RepairTasks(root, repair_store)
        applier = patch_apply.PatchApplier(root, repair_store, scanner)
        scanner_evidence = evidence.ScanEvidenceService(
            root, scanner, ignored_dirs=settings.ignored_dirs
        )
        index = symbol_index.SymbolIndex(
            root, ignored_dirs=settings.ignored_dirs
        )
        reader = source_reader.SourceReader(root)
        notebook = memory.ProjectMemory(root)
        history = conversations.ProjectConversations(root)
        dependencies = run_context.AgentDependencies(
            root,
            repair,
            scanner_evidence,
            reader,
            index,
            ignored_dirs=settings.ignored_dirs,
        )
        agent = runner.AgentRunner(
            dependencies,
            model_connection,
            history,
            notebook,
            request_limit=settings.llm_request_limit,
        )
        return session.ProjectSession(
            repair,
            applier,
            scanner_evidence,
            index,
            reader,
            notebook,
            history,
            model_connection,
            agent,
            settings,
            scanners,
        )
    except BaseException as exc:
        try:
            await model_connection.aclose()
        except (
            Exception
        ) as close_error:  # pylint: disable=broad-exception-caught
            exc.add_note(
                error_messages.failed("项目服务关闭", str(close_error))
            )
        raise
