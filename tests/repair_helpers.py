"""修复测试的任务准备和编辑输入，不替代业务判断。"""

from autopatch_j.repair import apply as patch_apply
from autopatch_j.repair import models
from autopatch_j.repair import tasks


def edit(path, *replacements):
    return models.FileEdit(
        path=path,
        replacements=tuple(
            models.Replacement(old_text=old, new_text=new)
            for old, new in replacements
        ),
    )


async def task(root, paths=("A.java",)):
    repair = tasks.RepairTasks(root)
    initial = repair.store.load()
    started = await repair.commit(
        initial, (repair.start(initial, "修复值", paths))
    )
    return (
        repair,
        (await repair.approve_scope(started)),
        patch_apply.PatchApplier(root, repair.store),
    )


async def pending(root, edits=None):
    (root / "A.java").write_text("class A { int n = 1; }", encoding="utf-8")
    repair, state, applier = await task(root)
    prepared = repair.prepare(
        state, edits or (edit("A.java", ("n = 1", "n = 2")),), "修复数值"
    )
    return repair, (await repair.commit(state, prepared)), applier
