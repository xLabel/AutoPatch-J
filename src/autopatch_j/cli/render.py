"""Rich 终端样式、状态提示及人工审核面板。"""

from __future__ import annotations

import re

from rich import box
from rich import console
from rich import panel
from rich import table as rich_table
from rich import text

from autopatch_j.repair import models as repair_models
from autopatch_j.repair import status as repair_status

SYSTEM_STYLE = "#4F8CFF"
DECISION_STYLE = "#EAB308"
SUCCESS_STYLE = "#22C55E"
ERROR_STYLE = "#EF4444"
MUTED_STYLE = "#94A3B8"
BODY_STYLE = "#E5E7EB"


class CliRenderer:
    """Rich 终端输出的统一封装。

    职责边界：
    1. 提供面板、步骤、工具状态、diff、补丁操作面板等高语义输出。
    2. 统一颜色和样式，避免业务层直接拼 Rich 细节。
    3. 不持有业务状态，也不决定何时进入某个工作流。
    """

    def __init__(self) -> None:
        self.console = console.Console()

    def print_repair(
        self,
        state: repair_models.RepairState,
        *,
        interrupted_files: tuple[repair_models.FileProgress, ...] = (),
        applied_status: repair_status.RepairStatus | None = None,
    ) -> None:
        """完整展示当前提案与范围申请，中断时展示实际 bytes 核查，不自动恢复。"""
        if state.goal:
            self.print_plain(f"修复目标：{state.goal}")
        if state.last_apply_error:
            self.print_error(state.last_apply_error)
        if state.constraints:
            self.print_plain("当前有效要求：" + "；".join(state.constraints))
        if state.requested_paths:
            self.print_plain(
                "待批准写范围：" + "、".join(state.requested_paths)
            )
            self.print_plain(
                "输入 allow 批准上述文件；读取或解释不会扩大写权限。"
            )
        if state.proposal is not None and state.status == "pending":
            self.print_plain(f"待审修复：{state.proposal.rationale}")
            for item in state.proposal.files:
                self.print_diff(item.diff, title=f"预览: {item.path}")
                self.print_plain(f"{item.syntax.status}: {item.syntax.message}")
            self.print_plain(
                "apply 应用完整提案；discard/abort 结束任务；自然语言可继续解释或修订。"
            )
        if state.status in {"applying", "interrupted"}:
            self.print_error(
                "任务写入未完成，已停止自动执行。请核查以下事实后再 abort/new；不会自动回滚或重放。"
            )
            for item in interrupted_files:
                self.print_plain(f"{item.path}: {item.status} — {item.message}")
        if state.status == "applied":
            self.print_plain("上一项完整提案已应用；以下为当时保存的验证结果。")
            if not state.checks:
                self.print_plain("验证结果尚未保存，不能据此判断问题已解决。")
            for check in state.checks:
                self.print_plain(
                    f"{check.kind}: {check.status} — {check.message}"
                )
            if applied_status is not None and any(
                item.status != "current"
                for item in applied_status.source_evidence
            ):
                self.print_error(applied_status.verification_notice)
        if state.assessment is not None:
            assessment = state.assessment
            self.print_plain(
                f"问题判断：{assessment.outcome} — {assessment.reason}"
            )

    def print_plain(self, message: str, end: str = "\n") -> None:
        """按文字显示内容，禁用 Rich 标记解释和高亮。"""
        self.console.print(
            message, end=end, highlight=False, markup=False, style=BODY_STYLE
        )

    def print_user_anchor(self, message: str) -> None:
        """显示用户问答标记。"""
        self.console.print(f"[{MUTED_STYLE}]你: {message}[/]")

    def print_assistant_anchor(self, label: str = "AutoPatch-J") -> None:
        """显示助手问答标记。"""
        self.console.print(f"[{BODY_STYLE}]{label}:[/]")

    def print_panel(
        self,
        content: console.RenderableType,
        title: str | None = None,
        style: str = SYSTEM_STYLE,
    ) -> None:
        """以统一边框显示 Rich 内容，不改变业务状态。"""
        self.console.print(
            panel.Panel(
                content, title=title, border_style=style, box=box.ROUNDED
            )
        )

    def print_table(self, table: rich_table.Table) -> None:
        """显示已构造的 Rich 表格。"""
        self.console.print(table)

    def print_heading(self, message: str) -> None:
        """显示统一样式的标题。"""
        self.console.print(f"[{BODY_STYLE}]{message}[/]")

    def print_blank(self) -> None:
        """补充一个展示空行。"""
        self.console.print()

    def print_step(self, message: str) -> None:
        """显示工作步骤提示，不表示步骤已经完成。"""
        self.console.print(f"> [{MUTED_STYLE}]{message}[/]")

    def print_tool_start(self, tool_name: str, caller: str) -> None:
        """显示指定调用方开始执行工具。"""
        caller_upper = caller.upper()
        style = MUTED_STYLE
        self.console.print(
            f"[{style}]正在执行工具[{caller_upper}]: {tool_name}...[/]"
        )

    def print_agent_text(self, message: str, end: str = "\n") -> None:
        """按文字展示答案或观察，保留调用方指定的行尾。"""
        self.console.print(
            message, end=end, highlight=False, markup=False, style=MUTED_STYLE
        )

    def print_reasoning_text(self, message: str, end: str = "") -> None:
        """按文字追加推理事件，不把 Rich 标记作为样式执行。"""
        self.console.print(
            message,
            end=end,
            highlight=False,
            markup=False,
            style=f"italic {MUTED_STYLE}",
        )

    def print_reasoning_status(self, step: int) -> None:
        """显示折叠推理提示；step 不作为模型完成证据。"""
        del step
        self.console.print(
            f"[italic {MUTED_STYLE}]思考中...[/]",
            end="",
            soft_wrap=True,
        )

    def finish_reasoning_status(self) -> None:
        """收束折叠推理提示所在行。"""
        self.console.print()

    def print_success(self, message: str) -> None:
        """显示调用方已确认的成功结果。"""
        self.console.print(f"[bold {SUCCESS_STYLE}]{message}[/]")

    def print_error(self, message: str) -> None:
        """按文字显示错误，避免错误正文中的 Rich 标记被解释。"""
        self.console.print(
            message,
            highlight=False,
            markup=False,
            style=f"bold {ERROR_STYLE}",
        )

    def print_diff(self, diff: str, title: str = "预览") -> None:
        """渲染带语法高亮的补丁差异"""
        if not diff.strip():
            return

        diff_text = text.Text()
        for line in diff.splitlines(keepends=True):
            if line.startswith("+++") or line.startswith("---"):
                diff_text.append(line, style="bold")
            elif line.startswith("+"):
                diff_text.append(line, style=SUCCESS_STYLE)
            elif line.startswith("-"):
                diff_text.append(line, style=ERROR_STYLE)
            elif line.startswith("@@"):

                match = re.match(
                    r"(@@\s+)(-[0-9,]+)(\s+)(\+[0-9,]+)(\s+@@.*)",
                    line,
                    re.DOTALL,
                )
                if match:
                    diff_text.append(match.group(1), style=SYSTEM_STYLE)
                    diff_text.append(match.group(2), style=ERROR_STYLE)
                    diff_text.append(match.group(3), style=SYSTEM_STYLE)
                    diff_text.append(match.group(4), style=SUCCESS_STYLE)
                    diff_text.append(match.group(5), style=SYSTEM_STYLE)
                else:
                    diff_text.append(line, style=SYSTEM_STYLE)
            else:
                diff_text.append(line)

        self.print_panel(diff_text, title=title, style=DECISION_STYLE)
