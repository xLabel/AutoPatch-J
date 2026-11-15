"""有序编辑后的目标足迹、辅助文件和真实扫描证据边界。"""

import asyncio
from unittest import mock

import pytest

from autopatch_j import errors
from autopatch_j.repair import models
from autopatch_j.repair import tasks
from autopatch_j.scanners import evidence
from tests import async_helpers
from tests import scan_helpers


@pytest.mark.parametrize(
    "remaining,expected", [(True, "failed"), (False, "passed")]
)
@async_helpers.async_case
async def test_mapped_target_ignores_findings_outside_its_footprint(
    tmp_path, remaining, expected
):
    source = (
        "class A {\n  int padding;\n"
        "  Object f(java.util.Optional<Object> value) {\n"
        "    return value.get(); }\n}\n"
    )
    original = scan_helpers.warning(source)
    scanner = mock.MagicMock()
    scanner.scan.return_value = scan_helpers.scanner_result([original])
    repair, state, applier = await scan_helpers.prepared_task(
        tmp_path, scanner, source
    )
    record = evidence.ScanEvidenceService(tmp_path, scanner).scan(("A.java",))
    target, _ = evidence.ScanEvidenceService(tmp_path, scanner).finding(
        f"{record.id}:F1"
    )
    replacement = "value.orElseThrow()"
    changes = models.FileEdit(
        path="A.java",
        replacements=(
            models.Replacement(
                old_text="  int padding;",
                new_text="  int padding;\n  int extra;",
            ),
            models.Replacement(old_text="value.get()", new_text=replacement),
        ),
    )
    state = await repair.commit(
        state, repair.prepare(state, (changes,), "完善缺省行为", target)
    )
    updated = source.replace(
        "  int padding;", "  int padding;\n  int extra;"
    ).replace("value.get()", replacement)
    shifted = scan_helpers.warning(updated, replacement)
    unrelated = scan_helpers.warning(updated, "int padding;")
    scanner.scan.return_value = scan_helpers.scanner_result(
        [shifted, unrelated] if remaining else [unrelated]
    )
    result = await applier.apply(state)
    assert result.status == "applied"
    assert result.checks[-1].status == expected
    assert result.checks[0].status == "unverified"
    assert (tmp_path / "A.java").read_text() == updated
    assert repair.store.load().status == "applied"


@async_helpers.async_case
async def test_helper_file_fix_does_not_have_to_overlap_finding(tmp_path):
    source = "class A { Object value; }"
    scanner = mock.MagicMock()
    scanner.scan.return_value = scan_helpers.scanner_result(
        [scan_helpers.warning(source, "Object value;")]
    )
    repair, state, applier = await scan_helpers.prepared_task(
        tmp_path, scanner, source
    )
    (tmp_path / "Helper.java").write_text("class Helper { int n = 1; }")
    state = await repair.commit(
        state, repair.request_scope(state, ("Helper.java",))
    )
    state = await repair.approve_scope(state)
    evidence_store = evidence.ScanEvidenceService(tmp_path, scanner)
    record = evidence_store.scan(("A.java",))
    target, _ = evidence_store.finding(f"{record.id}:F1")
    state = await repair.commit(
        state,
        repair.prepare(
            state,
            (
                models.FileEdit(
                    path="Helper.java",
                    replacements=(
                        models.Replacement(old_text="n = 1", new_text="n = 2"),
                    ),
                ),
            ),
            "修复产生错误值的辅助方法",
            target,
        ),
    )
    scanner.scan.return_value = scan_helpers.scanner_result([])
    assert (await applier.apply(state)).checks[-1].status == "passed"


@pytest.mark.parametrize("failure", ["error", "exception"])
@async_helpers.async_case
async def test_scan_failure_after_write_never_reverses_applied_fact(
    tmp_path, failure
):
    source = "class A { int n = 1; }"
    scanner = mock.MagicMock()
    scanner.scan.return_value = scan_helpers.scanner_result(
        [scan_helpers.warning(source, "n = 1")]
    )
    repair, state, applier = await scan_helpers.prepared_task(
        tmp_path, scanner, source
    )
    evidence_store = evidence.ScanEvidenceService(tmp_path, scanner)
    record = evidence_store.scan(("A.java",))
    target, _ = evidence_store.finding(f"{record.id}:F1")
    state = await repair.commit(
        state,
        repair.prepare(
            state,
            (
                models.FileEdit(
                    path="A.java",
                    replacements=(
                        models.Replacement(old_text="n = 1", new_text="n = 2"),
                    ),
                ),
            ),
            "fix",
            target,
        ),
    )
    if failure == "exception":
        scanner.scan.side_effect = OSError("scanner missing")
    else:
        scanner.scan.return_value = scan_helpers.scanner_result([], "error")
    with pytest.raises(errors.OperationError, match="源码已应用"):
        (await applier.apply(state))
    assert not repair.store.load().checks
    assert "复扫失败" in (repair.store.load().last_apply_error or "")
    assert repair.store.load().status == "applied"
    assert b"n = 2" in (tmp_path / "A.java").read_bytes()


@async_helpers.async_case
async def test_scan_identity_survives_new_scan_and_rejects_stale_source(
    tmp_path,
):
    source = "class A { int n = 1; }"
    scanner = mock.MagicMock()
    scanner.scan.return_value = scan_helpers.scanner_result(
        [scan_helpers.warning(source, "n = 1")]
    )
    repair, state, unused_applier = await scan_helpers.prepared_task(
        tmp_path, scanner, source
    )
    evidence_store = evidence.ScanEvidenceService(tmp_path, scanner)
    first = evidence_store.scan(("A.java",))
    scanner.scan.return_value = scan_helpers.scanner_result([])
    second = evidence_store.scan(("A.java",))
    assert first.id != second.id
    target, item = evidence_store.finding(f"{first.id}:F1")
    assert item.identity == target.identity
    assert evidence_store.load(second.id).result.findings == []
    (tmp_path / "A.java").write_text("class A { int n = 3; }")
    with pytest.raises(models.RepairError, match="证据.*变化"):
        repair.prepare(
            state,
            (
                models.FileEdit(
                    path="A.java",
                    replacements=(
                        models.Replacement(old_text="n = 3", new_text="n = 2"),
                    ),
                ),
            ),
            "fix",
            target,
        )


def test_scan_failures_and_midscan_changes_do_not_register_artifacts(tmp_path):
    path = tmp_path / "A.java"
    path.write_text("class A {}")
    scanner = mock.MagicMock()
    scanner.scan.return_value = scan_helpers.scanner_result([], "error")
    evidence_store = evidence.ScanEvidenceService(tmp_path, scanner)
    with pytest.raises(errors.OperationError, match="扫描失败"):
        evidence_store.scan(("A.java",))
    assert not list(evidence_store.directory.iterdir())

    def race(*unused_args):
        path.write_text("class Changed {}")
        return scan_helpers.scanner_result([])

    scanner.scan.side_effect = race
    with pytest.raises(evidence.ScanInputError, match="扫描期间"):
        evidence_store.scan(("A.java",))
    assert not list(evidence_store.directory.iterdir())


@async_helpers.async_case
async def test_false_positive_is_explicit_no_change_and_not_execution_failure(
    tmp_path,
):
    source = "class A { java.util.Random random = new java.util.Random(42); }"
    repair, state, unused_applier = await scan_helpers.prepared_task(
        tmp_path, None, source
    )
    assert state.issue_id is not None
    assessment = models.Assessment(
        issue_id=state.issue_id,
        outcome="no_change",
        reason="模拟用途要求可复现随机序列，非安全敏感用途。",
    )
    state = await repair.commit(state, repair.assess(state, assessment))
    assert state.status == "assessed"
    assert state.proposal is None
    assert state.assessment is not None
    assert state.assessment.outcome == "no_change"
    assert (tmp_path / "A.java").read_text() == source


@async_helpers.async_case
async def test_rescan_cannot_overwrite_a_newer_task(tmp_path):
    source = "class A { int n = 1; }"
    scanner = mock.MagicMock()
    scanner.scan.return_value = scan_helpers.scanner_result(
        [scan_helpers.warning(source, "n = 1")]
    )
    repair, state, applier = await scan_helpers.prepared_task(
        tmp_path, scanner, source
    )
    evidence_store = evidence.ScanEvidenceService(tmp_path, scanner)
    record = evidence_store.scan(("A.java",))
    target, _ = evidence_store.finding(f"{record.id}:F1")
    change = models.FileEdit(
        path="A.java",
        replacements=(models.Replacement(old_text="n = 1", new_text="n = 2"),),
    )
    state = await repair.commit(
        state, repair.prepare(state, (change,), "fix", target)
    )

    loop = asyncio.get_running_loop()

    def next_task(*unused_args):
        async def change_task():
            other = tasks.RepairTasks(tmp_path)
            applied = other.store.load()
            await other.commit(
                applied, other.start(applied, "另一个问题", ("A.java",))
            )

        asyncio.run_coroutine_threadsafe(change_task(), loop).result(timeout=5)
        return scan_helpers.scanner_result([])

    scanner.scan.side_effect = next_task
    with pytest.raises(models.StateConflict) as caught:
        (await applier.apply(state))
    assert "验证结果未写入当前任务" in str(caught.value)
    assert "源码已应用" in str(caught.value)
    assert repair.store.load().goal == "另一个问题"
    assert repair.store.load().proposal is None
