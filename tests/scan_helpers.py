"""扫描证据固定样例与修复任务准备。"""

from typing import Literal

from autopatch_j.repair import apply as patch_apply
from autopatch_j.repair import tasks
from autopatch_j.scanners import models as scan_models
from autopatch_j.source import locations


def scanner_result(
    findings=(), status: Literal["ok", "error", "skipped"] = "ok"
):
    return scan_models.ScanResult(
        "semgrep",
        ["A.java"],
        ["A.java"],
        status,
        "scan evidence",
        list(findings),
    )


def warning(source, text="value.get()", check_id="optional-check"):
    start = source.index(text)
    prefix = source[:start]
    line = prefix.count("\n") + 1
    column = len(prefix.rsplit("\n", 1)[-1]) + 1
    region = locations.SourceRegion(
        line,
        column,
        line,
        column + len(text),
        len(prefix.encode()),
        len((prefix + text).encode()),
    )
    return scan_models.Finding(
        "apj-v1:" + "a" * 64 + ":1",
        check_id,
        "A.java",
        region,
        "WARNING",
        "candidate",
        snippet=text,
    )


async def prepared_task(root, scanner, source):
    (root / "A.java").write_text(source, encoding="utf-8")
    repair = tasks.RepairTasks(root)
    initial = repair.store.load()
    current = await repair.commit(
        initial, (repair.start(initial, "修复 Optional 缺陷", ("A.java",)))
    )
    return (
        repair,
        (await repair.approve_scope(current)),
        patch_apply.PatchApplier(root, repair.store, scanner),
    )
