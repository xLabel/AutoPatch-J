"""模型可见的 function tool 名称，独立于 Python 方法命名。"""

import enum


class FunctionToolName(enum.StrEnum):
    """本项目实现的 function tool 公开名称。"""

    START_REPAIR = "start_repair"
    REQUEST_WRITE_SCOPE = "request_write_scope"
    UPDATE_TASK_REQUIREMENTS = "update_task_requirements"
    SCAN_JAVA = "scan_java"
    GET_SCAN_FINDINGS = "get_scan_findings"
    GET_FINDING_DETAIL = "get_finding_detail"
    READ_SOURCE_FILE = "read_source_file"
    READ_SOURCE_BLOCK = "read_source_block"
    READ_SOURCE_CONTEXT = "read_source_context"
    SEARCH_SYMBOLS = "search_symbols"
    SEARCH_JAVA_REFERENCES = "search_java_references"
    GET_PROPOSAL = "get_proposal"
    GET_REPAIR_STATUS = "get_repair_status"
    ASSESS_ISSUE = "assess_issue"
    PROPOSE_PATCH = "propose_patch"
