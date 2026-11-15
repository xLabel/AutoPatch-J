"""验证领域依赖方向和模块循环，不冻结内部文件数量。"""

import ast
import pathlib

SOURCE_ROOT = pathlib.Path(__file__).parents[1] / "src" / "autopatch_j"


def _modules():
    modules = {}
    for path in SOURCE_ROOT.rglob("*.py"):
        parts = path.relative_to(SOURCE_ROOT.parent).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        modules[name] = ast.parse(path.read_text(encoding="utf-8"))
    return modules


def _dependencies(modules):
    edges = {name: set() for name in modules}
    for name, tree in modules.items():
        for node in ast.walk(tree):
            candidates = []
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    full = f"{node.module}.{alias.name}"
                    candidates.append(full if full in modules else node.module)
            edges[name].update(
                target for target in candidates if target in modules
            )
    return edges


def test_domain_imports_follow_responsibility_boundaries():
    modules = _modules()
    # 领域服务可相互使用已明确归属的事实，不能依赖上层装配或模型运行。
    forbidden = {
        "source": {
            "app",
            "cli",
            "agent",
            "repair",
            "scanners",
            "llm",
            "config",
        },
        "scanners": {"app", "cli", "agent", "repair", "llm", "config"},
        "repair": {"app", "cli", "agent", "llm", "config"},
        "agent": {"app", "cli", "config"},
        "llm": {"app", "cli", "agent", "repair", "scanners", "source"},
        "app": {"cli"},
    }
    for name, tree in modules.items():
        layer = name.split(".")[1] if "." in name else ""
        for node in ast.walk(tree):
            imports = []
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports = [node.module]
                if node.module == "autopatch_j":
                    imports = [f"autopatch_j.{a.name}" for a in node.names]
            if isinstance(node, ast.ImportFrom):
                assert node.level == 0, (name, ast.unparse(node))
            for imported in imports:
                if imported.startswith("autopatch_j."):
                    target = imported.split(".")[1]
                    assert target not in forbidden.get(layer, set()), (
                        name,
                        imported,
                    )
                if layer in {"source", "scanners", "repair"}:
                    assert not imported.startswith(
                        (
                            "pydantic_ai",
                            "autopatch_j.core",
                            "autopatch_j.application",
                        )
                    ), (name, imported)


def test_production_module_graph_has_no_cycles():
    edges = _dependencies(_modules())
    done = set()

    def visit(name, path):
        assert name not in path, " -> ".join((*path, name))
        if name in done:
            return
        for target in edges[name]:
            visit(target, (*path, name))
        done.add(name)

    for module in edges:
        visit(module, ())


def test_retired_modules_and_sync_bridges_are_absent():
    assert not any(
        (SOURCE_ROOT / name).exists()
        for name in (
            "core",
            "application",
            "tools",
            "llm/runtime.py",
            "cli/app.py",
        )
    )
    for name, tree in _modules().items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                assert ast.unparse(node.func) != "asyncio.Runner", name
                if ast.unparse(node.func) == "asyncio.run":
                    assert name == "autopatch_j.cli.terminal"
