"""可追溯的扫描证据；finding 句柄包含 scan 身份，避免活动扫描歧义。"""

from collections.abc import Collection
import hashlib
import pathlib
import re
from typing import Annotated
from typing import Self
import uuid

import pydantic

from autopatch_j import atomic_files
from autopatch_j import error_messages
from autopatch_j import errors
from autopatch_j.scanners import contracts
from autopatch_j.scanners import findings
from autopatch_j.scanners import models as scan_models
from autopatch_j.source import paths as repository_paths
from autopatch_j.source.java import paths as java_paths


class ScanInputError(ValueError):
    """扫描范围、句柄或源码版本可由调用者纠正。"""


class FindingEvidence(pydantic.BaseModel):
    """稳定扫描句柄、原始身份与完整源码指纹。"""

    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)
    handle: str
    identity: findings.FindingIdentity
    source_sha256: str


class ScanRecord(pydantic.BaseModel):
    """一次完整扫描结果及扫描前后保持一致的各文件指纹。"""

    model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

    id: Annotated[pydantic.StrictStr, pydantic.Field(pattern=r"^[0-9a-f]{32}$")]
    result: scan_models.ScanResult
    source_hashes: dict[
        pydantic.StrictStr,
        Annotated[
            pydantic.StrictStr, pydantic.Field(pattern=r"^[0-9a-f]{64}$")
        ],
    ]

    @pydantic.model_validator(mode="after")
    def validate_evidence(self) -> Self:
        """成功快照必须为每个 finding 保留源码指纹。"""
        if self.result.status != "ok" or any(
            item.path not in self.source_hashes for item in self.result.findings
        ):
            raise ValueError(error_messages.INVALID_SCAN_EVIDENCE)
        return self


class ScanEvidenceService:
    """完整扫描成功且源码未变才登记证据；不判断 finding 必须修改。"""

    def __init__(
        self,
        root: pathlib.Path,
        scanner: contracts.StaticScanner | None,
        *,
        ignored_dirs: Collection[str] = repository_paths.IGNORED_DIRS,
    ) -> None:
        self.root = root.resolve()
        self.scanner = scanner
        self.ignored_dirs = frozenset(ignored_dirs)
        self.directory = (
            repository_paths.get_project_state_dir(self.root) / "findings"
        )
        self.directory.mkdir(parents=True, exist_ok=True)

    def expand(self, paths: tuple[str, ...]) -> tuple[str, ...]:
        """展开显式扫描入口，过滤忽略目录并复核每个真实目标。"""
        return java_paths.expand(self.root, paths, self.ignored_dirs)

    def scan(self, paths: tuple[str, ...]) -> ScanRecord:
        """返回已登记的完整扫描证据，执行或证据失败时不生成快照。"""
        if self.scanner is None:
            raise errors.OperationError(error_messages.SCANNER_UNAVAILABLE)
        targets = self.expand(paths)
        if not targets:
            raise ScanInputError(error_messages.NO_JAVA_FILES)
        hashes = {
            path: hashlib.sha256(
                repository_paths.resolve_source_path(
                    self.root, path
                ).read_bytes()
            ).hexdigest()
            for path in targets
        }
        result = self.scanner.scan(self.root, list(targets))
        if result.status != "ok":
            raise errors.OperationError(
                error_messages.failed("扫描", result.message)
            ) from RuntimeError(result.message)
        if any(
            hashlib.sha256(
                repository_paths.resolve_source_path(
                    self.root, path
                ).read_bytes()
            ).hexdigest()
            != fingerprint
            for path, fingerprint in hashes.items()
        ):
            raise ScanInputError(error_messages.SCAN_SOURCE_CHANGED)
        if any(item.path not in hashes for item in result.findings):
            raise errors.OperationError(error_messages.INVALID_SCAN_EVIDENCE)
        record = ScanRecord(
            id=uuid.uuid4().hex, result=result, source_hashes=hashes
        )
        atomic_files.atomic_write(
            self.directory / f"{record.id}.json",
            record.model_dump_json(indent=2).encode("utf-8"),
            expected=None,
        )
        return record

    def finding(
        self, handle: str
    ) -> tuple[FindingEvidence, scan_models.Finding]:
        """返回句柄对应的原始绑定与候选，不回退到更新的扫描。"""
        match = re.fullmatch(r"([0-9a-f]{32}):F([1-9]\d*)", handle)
        if match is None:
            raise ScanInputError(error_messages.INVALID_FINDING_HANDLE)
        record = self.load(match[1])
        index = int(match[2]) - 1
        if index >= len(record.result.findings):
            raise ScanInputError(error_messages.missing_finding(handle))
        item = record.result.findings[index]
        target = FindingEvidence(
            handle=handle,
            identity=item.identity,
            source_sha256=record.source_hashes[item.path],
        )
        return target, item

    def load(self, scan_id: str) -> ScanRecord:
        """读取明确扫描身份，损坏证据继续报错而不转为空结果。"""
        if re.fullmatch(r"[0-9a-f]{32}", scan_id) is None:
            raise ScanInputError(error_messages.missing_scan(scan_id))
        try:
            record = ScanRecord.model_validate_json(
                (self.directory / f"{scan_id}.json").read_bytes()
            )
            if record.id != scan_id:
                raise ValueError("扫描记录身份与请求不一致。")
            return record
        except ValueError as exc:
            raise errors.OperationError(
                error_messages.corrupted_scan(scan_id)
            ) from exc
