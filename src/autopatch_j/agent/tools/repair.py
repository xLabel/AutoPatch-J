"""修复任务和提案的工具适配，不应用源码。"""

import dataclasses
from typing import Literal

from autopatch_j import error_messages
from autopatch_j.agent import context as run_context
from autopatch_j.agent.tools import validation
from autopatch_j.repair import models
from autopatch_j.repair import status


@dataclasses.dataclass(frozen=True, slots=True)
class ProposalUpdateResult:
    """本次提案准备的真实结果；旧版本身份仅供工具反馈，不另行持久化。"""

    operation: Literal["created", "revised"]
    task_id: str
    issue_id: str
    previous_proposal_id: str | None
    proposal_id: str
    message: str


class RepairTools:
    """适配本轮运行上下文中的领域能力。"""

    def __init__(self, context: run_context.AgentRunContext) -> None:
        self.context = context

    @validation.correction
    def start_repair(
        self, goal: validation.Text, write_paths: list[validation.Text]
    ) -> str:
        """仅用户要求修复时开始一项任务并请求写范围，等待用户 allow 后才能提案。

        Args:
            goal: 当前用户的具体修复目标，不能替换另一项待审任务。
            write_paths: 需要修改的确切已有文件，仓库相对路径，不带 @；空列表只建立调查任务，读取权限独立。
        """
        self.context.draft_state = self.context.repair.start(
            self.context.draft_state, goal, tuple(write_paths)
        )
        return "任务已准备，写范围尚未授权；请维护本轮用户要求，展示范围并等待用户输入 allow。"

    @validation.correction
    def request_write_scope(self, paths: list[validation.Text]) -> str:
        """请求增加确切写文件；必须等用户 allow，不能把 @ 阅读理解成授权。

        Args:
            paths: 非空的已有文件列表，使用仓库相对路径，不带 @；不接受目录。
        """
        self.context.draft_state = self.context.repair.request_scope(
            self.context.draft_state, tuple(paths)
        )
        pending = self.context.draft_state.requested_paths
        if not pending:
            return "这些文件已由用户批准，无需再次 allow。请继续用 propose_patch 准备当前目标的完整提案。"
        return "以下新增文件仍待用户 allow：" + "、".join(pending)

    @validation.correction
    def update_task_requirements(
        self, additions: list[validation.Text], removals: list[validation.Text]
    ) -> str:
        """在已有任务中登记用户修复条件及保留行为，后续按新增或撤回更新。

        任务由程序建立时同样登记首次修复条件；规范和笔记作为依据，不在此重复登记。
        仅解释提案或要求本轮不改变任务时，不调用本工具，不将回答方式写入修复要求。

        Args:
            additions: 从绑定 user_request 逐字复制的连续片段，不能改写；没有新增时传空列表。
            removals: 用户明确撤回或替换的完整旧要求，须在当前有效列表中。
        """
        self.context.draft_state = self.context.repair.update_task_requirements(
            self.context.draft_state,
            tuple(additions),
            tuple(removals),
            self.context.user_request,
        )
        return "当前有效要求：" + "；".join(
            self.context.draft_state.constraints or ("无",)
        )

    async def get_repair_status(self) -> status.RepairStatus:
        """读取当前运行的执行事实、待提交标识及证据新鲜度；不复扫或写入。"""
        return await self.context.repair_status()

    def get_proposal(self) -> str:
        """读取当前完整提案与校验结果，不修订提案；bytes 不注入提示词。"""
        proposal = self.context.draft_state.proposal
        if proposal is None:
            return "当前没有补丁提案。"
        return (
            f"task_id: {proposal.task_id}\n"
            f"issue_id: {proposal.issue_id}\n"
            f"proposal_id: {proposal.id}\n\n"
            + proposal.rationale
            + "\n\n"
            + "\n".join(
                item.diff + "\n" + item.syntax.message
                for item in proposal.files
            )
        )

    @validation.correction
    def propose_patch(
        self,
        edits: list[models.FileEdit],
        rationale: validation.Text,
        finding_handle: validation.Text | None = None,
    ) -> ProposalUpdateResult:
        """新建或修订当前问题的完整提案；替换按文件内顺序匹配，不写源码。

        同一任务和问题可以有多个候选版本，每次成功修订都生成新的 proposal_id。
        本轮有用户明确的修复条件时先登记有效要求；已登记且未变化时不重复。

        Args:
            edits: 当前问题的全部文件修改，每个文件只能出现一次；
                path 为已有文件的仓库相对路径，不带 @，replacements 按数组顺序匹配。
            rationale: 缺陷依据、完整修复理由和未验证事项；辅助文件属于同一项修复。
            finding_handle: 扫描返回的完整 <scan_id>:F<正整数> 句柄；
                扫描候选的首稿必须传入，写在 rationale 中不会绑定，也无法目标复扫；
                默认 null，仅非扫描发现可省略，修订继承已有绑定。

        Returns:
            新建或修订操作、任务与问题身份、前后候选 ID 及暂存说明。
        """
        current = self.context.draft_state
        target = (
            self.context.evidence.finding(finding_handle)[0]
            if finding_handle
            else current.proposal.target if current.proposal else None
        )
        updated = self.context.repair.prepare(
            current, tuple(edits), rationale, target
        )
        proposal = updated.proposal
        assert proposal is not None
        self.context.draft_state = updated
        return ProposalUpdateResult(
            operation="revised" if current.proposal is not None else "created",
            task_id=proposal.task_id,
            issue_id=proposal.issue_id,
            previous_proposal_id=(
                current.proposal.id if current.proposal is not None else None
            ),
            proposal_id=proposal.id,
            message="完整提案已暂存，待本轮提交后由人工预览和 apply；未修改源码。",
        )

    @validation.correction
    def assess_issue(
        self,
        outcome: Literal[
            "no_change", "insufficient_evidence", "execution_failure"
        ],
        reason: validation.Text,
        finding_handle: validation.Text | None = None,
    ) -> str:
        """明确登记不修改、证据不足或执行失败；不能以无补丁推导失败。

        Args:
            outcome: no_change 表示无需修改，insufficient_evidence 表示证据或要求未明确，
                execution_failure 表示主动登记的执行失败结论。
            reason: 非空的具体依据或失败原因；真实运行故障由程序停止本轮。
            finding_handle: 扫描返回的完整 <scan_id>:F<正整数> 句柄；默认 null，非扫描发现可省略。
        """
        if finding_handle:
            self.context.evidence.finding(finding_handle)
        current = self.context.draft_state
        if not reason.strip():
            raise models.RepairError(error_messages.EMPTY_ASSESSMENT)
        assessment = models.Assessment(
            issue_id=current.issue_id or "",
            outcome=outcome,
            reason=reason,
            finding_handle=finding_handle,
        )
        self.context.draft_state = self.context.repair.assess(
            current, assessment
        )
        return f"已暂存明确结论：{outcome}；不代表整个仓库没有问题。"
