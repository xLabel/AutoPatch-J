"""任务边界、完整提案及源码准备校验。"""

import pytest

from autopatch_j import errors
from autopatch_j.repair import edits as patch_edits
from autopatch_j.repair import models
from autopatch_j.repair import tasks
from autopatch_j.scanners import evidence as scan_evidence
from autopatch_j.scanners import findings as finding
from autopatch_j.source import locations
from autopatch_j.source.java import ast as java_ast
from tests import async_helpers
from tests import repair_helpers


@async_helpers.async_case
async def test_ordered_replacements_prepare_full_candidate_without_writing(
    tmp_path,
):
    source = "class A { int n = 1; }"
    (tmp_path / "A.java").write_text(source, encoding="utf-8")
    repair, state, unused_applier = await repair_helpers.task(tmp_path)
    prepared = repair.prepare(
        state,
        (
            repair_helpers.edit(
                "A.java",
                ("int n = 1;", "int count = 1;"),
                ("count = 1", "count = 2"),
            ),
        ),
        "rename and fix",
    )
    assert prepared.proposal is not None
    assert prepared.proposal.files[0].candidate == b"class A { int count = 2; }"
    assert (tmp_path / "A.java").read_text() == source
    assert repair.store.load() == state
    assert prepared.proposal.files[0].syntax.status == "passed"


@pytest.mark.parametrize(
    "replacements",
    [
        (("absent", "new"),),
        (("n", "x"),),
        (("n = 1", "n = 1"),),
        (("n = 1", "n = 2"), ("missing", "new")),
    ],
)
@async_helpers.async_case
async def test_failed_revision_keeps_original_proposal(tmp_path, replacements):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    with pytest.raises(models.RepairError):
        repair.prepare(
            state, (repair_helpers.edit("A.java", *replacements),), "错误修订"
        )
    assert repair.store.load() == state
    assert (tmp_path / "A.java").read_bytes() == b"class A { int n = 1; }"


@async_helpers.async_case
async def test_same_file_new_goal_cannot_replace_pending_task(tmp_path):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    with pytest.raises(models.RepairError):
        (repair.start(state, "另一问题", ("A.java",)))
    (await repair.end(state))
    cleared = repair.store.load()
    new_task = repair.start(cleared, "另一问题", ("A.java",))
    assert new_task.task_id != state.task_id
    assert not new_task.write_paths
    with pytest.raises(models.StateConflict):
        (await repair.commit(state, state))


def test_invalid_state_is_not_silently_empty(tmp_path):
    repair = tasks.RepairTasks(tmp_path)
    repair.store.path.write_text('{"broken": true}')
    with pytest.raises(errors.OperationError, match="状态损坏"):
        repair.store.load()


@async_helpers.async_case
async def test_unsafe_paths_duplicates_and_write_scope(tmp_path):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    (tmp_path / "B.java").write_text("class B {}")
    for edits in [
        (repair_helpers.edit("../escape.java", ("a", "b")),),
        (repair_helpers.edit(".autopatch-j/repair.json", ("a", "b")),),
        (
            repair_helpers.edit("A.java", ("1", "2")),
            repair_helpers.edit("./A.java", ("1", "3")),
        ),
        (repair_helpers.edit("B.java", ("class B", "class C")),),
    ]:
        with pytest.raises(ValueError):
            repair.prepare(state, edits, "bad")


@async_helpers.async_case
async def test_known_invalid_java_is_rejected(tmp_path):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    with pytest.raises(models.RepairError, match="语法"):
        repair.prepare(
            state,
            (repair_helpers.edit("A.java", ("int n = 1;", "int = ;")),),
            "invalid",
        )
    assert repair.store.load() == state


@async_helpers.async_case
async def test_mixed_newlines_and_no_final_newline_diff(tmp_path):
    original = b"// line one\r\n// line two\nclass A { int n = 1; }"
    path = tmp_path / "A.java"
    path.write_bytes(original)
    repair, state, applier = await repair_helpers.task(tmp_path)
    state = await repair.commit(
        state,
        repair.prepare(
            state, (repair_helpers.edit("A.java", ("n = 1", "n = 2")),), "fix"
        ),
    )
    assert state.proposal is not None
    assert "\\ No newline at end of file" in state.proposal.files[0].diff
    assert "\n+class A" in state.proposal.files[0].diff
    assert (await applier.apply(state)).status == "applied"
    assert path.read_bytes() == original.replace(b"n = 1", b"n = 2")


@async_helpers.async_case
async def test_unsafe_text_and_unencodable_revision_keep_source(tmp_path):
    path = tmp_path / "A.java"
    path.write_bytes("// 中文\nclass A { int n = 1; }".encode("gbk"))
    repair, state, unused_applier = await repair_helpers.task(tmp_path)
    with pytest.raises(models.RepairError, match="无法表示替换内容"):
        repair.prepare(
            state,
            (repair_helpers.edit("A.java", ("n = 1", "n = 1; // 😀")),),
            "bad encoding",
        )
    path.write_bytes(b"\x00binary")
    with pytest.raises(models.RepairError, match="文本"):
        repair.prepare(
            state,
            (repair_helpers.edit("A.java", ("binary", "text")),),
            "binary",
        )
    assert path.read_bytes() == b"\x00binary"


@async_helpers.async_case
async def test_parser_failure_cannot_create_an_applicable_proposal(
    tmp_path, monkeypatch
):
    (tmp_path / "A.java").write_text("class A { int n = 1; }")
    repair, state, unused_applier = await repair_helpers.task(tmp_path)

    def failed(*unused_args):
        raise RuntimeError("parser failure")

    monkeypatch.setattr(java_ast.tree_sitter, "Parser", failed)
    with pytest.raises(errors.OperationError, match="parser failure"):
        repair.prepare(
            state, (repair_helpers.edit("A.java", ("n = 1", "n = 2")),), "fix"
        )
    assert tasks.RepairTasks(tmp_path).store.load() == state
    assert state.proposal is None
    assert b"n = 1" in (tmp_path / "A.java").read_bytes()


@async_helpers.async_case
async def test_pending_revision_cannot_switch_target_binding(tmp_path):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    target = scan_evidence.FindingEvidence(
        handle="a" * 32 + ":F1",
        identity=finding.FindingIdentity(
            "apj-v1:" + "a" * 64 + ":1",
            "rule",
            "A.java",
            locations.SourceRegion(1, 1, 1, 6, 0, 5),
        ),
        source_sha256=patch_edits.digest((tmp_path / "A.java").read_bytes()),
    )
    with pytest.raises(models.RepairError, match="不能更换当前问题"):
        repair.prepare(
            state,
            (repair_helpers.edit("A.java", ("n = 1", "n = 2")),),
            "switch issue",
            target,
        )


@async_helpers.async_case
async def test_overlapping_matches_are_not_treated_as_unique(tmp_path):
    (tmp_path / "notes.txt").write_text("aaaa")
    repair, state, unused_applier = await repair_helpers.task(
        tmp_path, ("notes.txt",)
    )
    with pytest.raises(models.RepairError, match="至少 2"):
        repair.prepare(
            state,
            (repair_helpers.edit("notes.txt", ("aaa", "b")),),
            "ambiguous",
        )
    assert (tmp_path / "notes.txt").read_text() == "aaaa"


@async_helpers.async_case
async def test_scope_request_does_not_reopen_existing_authorization(tmp_path):
    repair, state, unused_applier = await repair_helpers.pending(tmp_path)
    with pytest.raises(models.RepairError, match="至少一个"):
        repair.request_scope(state, ())
    assert repair.request_scope(state, ("A.java",)) == state
    (tmp_path / "B.java").write_text("class B {}")
    expanded = repair.request_scope(state, ("A.java", "B.java"))
    assert expanded.write_paths == ("A.java",)
    assert expanded.requested_paths == ("B.java",)
    assert repair.request_scope(expanded, ("A.java",)) == expanded
