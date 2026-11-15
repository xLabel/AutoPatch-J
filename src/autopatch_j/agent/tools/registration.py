"""显式连接工具名称和实现，schema 及参数校验交给 SDK。"""

from pydantic_ai import tools
from pydantic_ai import toolsets

from autopatch_j.agent import context as run_context
from autopatch_j.agent.tools import names
from autopatch_j.agent.tools import repair
from autopatch_j.agent.tools import scanning
from autopatch_j.agent.tools import source


def build_toolset(
    context: run_context.AgentRunContext,
) -> toolsets.FunctionToolset[run_context.AgentRunContext]:
    """只注册本项目工具；Memory 能力负责自己的四个原生工具。"""
    source_tools = source.SourceTools(context)
    scanning_tools = scanning.ScanningTools(context)
    repair_tools = repair.RepairTools(context)
    return toolsets.FunctionToolset(
        [
            tools.Tool(
                source_tools.read_source_file,
                name=names.FunctionToolName.READ_SOURCE_FILE.value,
                sequential=True,
            ),
            tools.Tool(
                source_tools.read_source_block,
                name=names.FunctionToolName.READ_SOURCE_BLOCK.value,
                sequential=True,
            ),
            tools.Tool(
                source_tools.read_source_context,
                name=names.FunctionToolName.READ_SOURCE_CONTEXT.value,
                sequential=True,
            ),
            tools.Tool(
                source_tools.search_symbols,
                name=names.FunctionToolName.SEARCH_SYMBOLS.value,
                sequential=True,
            ),
            tools.Tool(
                source_tools.search_java_references,
                name=names.FunctionToolName.SEARCH_JAVA_REFERENCES.value,
                sequential=True,
            ),
            tools.Tool(
                scanning_tools.scan_java,
                name=names.FunctionToolName.SCAN_JAVA.value,
                sequential=True,
            ),
            tools.Tool(
                scanning_tools.get_scan_findings,
                name=names.FunctionToolName.GET_SCAN_FINDINGS.value,
                sequential=True,
            ),
            tools.Tool(
                scanning_tools.get_finding_detail,
                name=names.FunctionToolName.GET_FINDING_DETAIL.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.start_repair,
                name=names.FunctionToolName.START_REPAIR.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.request_write_scope,
                name=names.FunctionToolName.REQUEST_WRITE_SCOPE.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.update_task_requirements,
                name=names.FunctionToolName.UPDATE_TASK_REQUIREMENTS.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.get_proposal,
                name=names.FunctionToolName.GET_PROPOSAL.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.get_repair_status,
                name=names.FunctionToolName.GET_REPAIR_STATUS.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.assess_issue,
                name=names.FunctionToolName.ASSESS_ISSUE.value,
                sequential=True,
            ),
            tools.Tool(
                repair_tools.propose_patch,
                name=names.FunctionToolName.PROPOSE_PATCH.value,
                sequential=True,
            ),
        ]
    )
