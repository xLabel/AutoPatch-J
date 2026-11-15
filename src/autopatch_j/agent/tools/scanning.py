"""扫描与 finding 证据读取的工具适配。"""

import asyncio
import dataclasses
import hashlib
from typing import Literal

import pydantic_ai

from autopatch_j import lifecycle
from autopatch_j.agent import context as run_context
from autopatch_j.agent.tools import source
from autopatch_j.agent.tools import validation
from autopatch_j.scanners import evidence as scan_evidence
from autopatch_j.scanners import models as scan_models
from autopatch_j.source import paths as repository_paths


@dataclasses.dataclass(frozen=True, slots=True)
class FindingSummary:
    """分页候选定位，handle 包含扫描身份。"""

    handle: str
    path: str
    line: int
    rule: str
    message: str


@dataclasses.dataclass(frozen=True, slots=True)
class ScanObservation:
    """扫描完成或失败的明确结果，不把失败包装成零候选。"""

    status: Literal["ok"]
    message: str
    scan_id: str | None = None
    total: int = 0
    findings: tuple[FindingSummary, ...] = ()
    next_offset: int | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class FindingDetail:
    """原始扫描身份与当前源码证据；二者可能已不一致。"""

    target: scan_evidence.FindingEvidence
    finding: scan_models.Finding
    current_source: source.ReadEvidence
    evidence_current: bool


class ScanningTools:
    """适配本轮运行上下文中的领域能力。"""

    def __init__(self, context: run_context.AgentRunContext) -> None:
        self.context = context

    async def scan_java(self, paths: list[validation.Text]) -> ScanObservation:
        """扫描明确的 Java 文件或目录；失败不是零 finding，零 finding 也不能否定用户缺陷。

        Args:
            paths: 非空的仓库相对 Java 文件或目录列表，不带 @；用 . 指定项目根目录。
        """
        try:
            record = await lifecycle.finish_io(
                asyncio.to_thread(self.context.evidence.scan, tuple(paths)),
                propagate_cancellation=True,
            )
        except (
            scan_evidence.ScanInputError,
            repository_paths.UnsafeRepoPathError,
        ) as exc:
            raise pydantic_ai.ModelRetry(str(exc)) from exc
        self.context.notices.append(
            f"静态扫描完成：{len(record.result.findings)} 项候选；不证明代码没有缺陷。"
        )
        return self._scan_page(record, 0)

    @validation.correction
    def get_scan_findings(
        self, scan_id: validation.Text, offset: validation.Offset = 0
    ) -> ScanObservation:
        """按页读取已有扫描候选，不重新扫描。

        Args:
            scan_id: scan_java 返回的完整扫描 ID，32 位小写十六进制。
            offset: 从 0 开始的候选偏移，默认 0；续页使用返回的 next_offset，每页最多 20 项。
        """
        record = self.context.evidence.load(scan_id)
        return self._scan_page(record, offset)

    @validation.correction
    def get_finding_detail(
        self, finding_handle: validation.Text
    ) -> FindingDetail:
        """读取原始 finding 绑定及当前源码；源码已变时证据明确标为过期。

        Args:
            finding_handle: 扫描返回的完整 handle，格式为 <scan_id>:F<正整数>；不是规则 ID 或指纹。
        """
        target, finding = self.context.evidence.finding(finding_handle)
        path = repository_paths.resolve_source_path(
            self.context.repo_root, finding.path
        )
        current = (
            hashlib.sha256(path.read_bytes()).hexdigest()
            == target.source_sha256
        )
        return FindingDetail(
            target,
            finding,
            source.ReadEvidence(
                self.context.source_reader.read(
                    finding.path, finding.region.start_line, mode="block"
                ),
                self.context.source_reader.read_guidance(finding.path),
            ),
            current,
        )

    def _scan_page(
        self, record: scan_evidence.ScanRecord, offset: int
    ) -> ScanObservation:
        total = len(record.result.findings)
        entries = tuple(
            FindingSummary(
                f"{record.id}:F{index + 1}",
                item.path,
                item.region.start_line,
                item.check_id,
                item.message,
            )
            for index, item in enumerate(
                record.result.findings[offset : offset + 20], offset
            )
        )
        return ScanObservation(
            status="ok",
            message="扫描成功；finding 是候选，需结合源码判断。零 finding 不证明无缺陷。",
            scan_id=record.id,
            total=total,
            findings=entries,
            next_offset=offset + 20 if offset + 20 < total else None,
        )
