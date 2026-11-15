"""源码读取、符号定位和 Java 引用查询的工具适配。"""

import dataclasses
from typing import Literal

from autopatch_j.agent import context as run_context
from autopatch_j.agent.tools import validation
from autopatch_j.source import reader as source_reader
from autopatch_j.source import symbols
from autopatch_j.source.java import references as java_references


@dataclasses.dataclass(frozen=True, slots=True)
class ReadEvidence:
    """源码读取结果与适用规范分别标识。"""

    source: source_reader.SourceRead
    guidelines: list[source_reader.SourceRead]


class SourceTools:
    """适配本轮运行上下文中的领域能力。"""

    def __init__(self, context: run_context.AgentRunContext) -> None:
        self.context = context

    @validation.correction
    def read_source_context(
        self, path: validation.Text, line: validation.Line = 1
    ) -> ReadEvidence:
        """读取目标行前 20 后 80 行及适用 AGENTS；不扩大写权限。

        Args:
            path: 已有文件的仓库相对路径，不带 @；可读取 Java 及规范等文本文件。
            line: 从 1 开始的目标行号，默认 1；续读时根据实际返回范围选取下一目标行。
        """
        return self._read_evidence(path, max(1, line - 20), line + 80)

    @validation.correction
    def read_source_block(
        self, path: validation.Text, line: validation.Line
    ) -> ReadEvidence:
        """读取所在 Java 方法、构造器或类型；返回原生识别范围及源码语法诊断。

        Args:
            path: 已有 Java 文件的仓库相对路径，不带 @；无需 Java 编译通过。
            line: 从 1 开始的目标行号，用于定位包含该行的语法块。
        """
        return self._read_evidence(path, line, mode="block")

    @validation.correction
    def read_source_file(self, path: validation.Text) -> ReadEvidence:
        """读取文件，截断时按返回行号继续 read_source_context；规范按引用渐进阅读。

        guidelines 为空表示本次未发现适用 AGENTS，不需要猜测其路径再次读取。

        Args:
            path: 已有文本文件的仓库相对路径，不带 @；最多 300 行或 30000 字符，单个物理行完整保留。
        """
        return self._read_evidence(path, mode="file")

    def _read_evidence(
        self,
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
        *,
        mode: Literal["lines", "block", "file"] = "lines",
    ) -> ReadEvidence:
        """仅将请求目标缺失作为可纠正输入，适用规范的读取故障继续传播。"""
        try:
            source = self.context.source_reader.read(
                path, start_line, end_line, mode=mode
            )
        except FileNotFoundError as exc:
            raise source_reader.SourceReadError(
                f"请求的文件不存在：{path}。请核对仓库相对路径后继续。"
            ) from exc
        return ReadEvidence(
            source, self.context.source_reader.read_guidance(path)
        )

    @validation.correction
    def search_symbols(
        self,
        query: validation.Text,
        offset: validation.Offset = 0,
        kinds: list[validation.Text] | None = None,
    ) -> symbols.SymbolSearchResult:
        """每页最多 20 个名称定位；按 next_offset 续读，旧索引不证明当前引用。

        Args:
            query: 名称的字面子串，忽略大小写；空字符串匹配所有名称，不支持通配或正则。
            offset: 从 0 开始的结果偏移，默认 0；续页使用返回的 next_offset。
            kinds: 默认 null 查询所有种类；[] 不匹配任何项。
                已知种类为 file、dir、class、interface、enum、record、
                annotation、constructor、method。
        """
        return self.context.symbol_index.search(query, offset, kinds)

    @validation.correction
    def search_java_references(
        self,
        name: validation.Text,
        paths: list[validation.Text],
        offset: validation.Offset = 0,
    ) -> java_references.ReferenceSearchResult:
        """按方法名查调用及方法引用，按类型名查构造器及显式继承/实现，区分大小写。

        静态调用也传方法名；类型名不匹配所有类型出现位置，不能用类名代替静态方法名。

        按 next_offset 续读，核对 complete/warnings/excerpt_truncated，
        再读取当前源码确认接收者和调用约定；结果不是已解析调用图。

        Args:
            name: 区分大小写的简单名称，不传限定名、括号、通配或正则；Disk 查询 new Disk() 和 Disk::new。
            paths: 非空的仓库相对 Java 文件或目录列表，不带 @；用 . 指定项目根目录。
            offset: 从 0 开始的结果偏移，默认 0；续页使用返回的 next_offset。
        """
        return java_references.search(
            self.context.repo_root,
            name,
            tuple(paths),
            offset,
            ignored_dirs=self.context.ignored_dirs,
        )
