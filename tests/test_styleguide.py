"""CI enforcement of the STYLEGUIDE structure rules (part of the done-check)."""

import ast
import graphlib
from pathlib import Path

HARD_CAP = 300
ESCAPE_HATCH = "styleguide: file-length"
SRC = Path(__file__).parent.parent / "src"


def test_production_files_stay_under_the_hard_cap() -> None:
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        lines = path.read_text().splitlines()
        justified = any(ESCAPE_HATCH in line for line in lines[:5])
        if len(lines) > HARD_CAP and not justified:
            offenders.append(f"{path.relative_to(SRC.parent)}: {len(lines)} lines")
    assert not offenders, (
        "files over the 300-line cap without a justification comment:\n"
        + "\n".join(offenders)
    )


def _imports(path: Path) -> set[str]:
    """Top-level chief units a file imports at runtime (not under TYPE_CHECKING)."""
    found: set[str] = set()

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
                continue
            if isinstance(child, ast.ImportFrom) and child.module and not child.level:
                parts = child.module.split(".")
                if parts[0] == "chief":
                    found.update(parts[1:2] or [alias.name for alias in child.names])
            elif isinstance(child, ast.Import):
                found.update(
                    alias.name.split(".")[1]
                    for alias in child.names
                    if alias.name.startswith("chief.")
                )
            walk(child)

    walk(ast.parse(path.read_text()))
    return found


def test_packages_do_not_import_each_other_in_a_cycle() -> None:
    root = SRC / "chief"
    graph: dict[str, set[str]] = {}
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        unit = rel.parts[0] if len(rel.parts) > 1 else rel.stem
        graph.setdefault(unit, set()).update(_imports(path) - {unit})
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as exc:
        raise AssertionError(
            "import cycle between chief packages: " + " -> ".join(exc.args[1])
        ) from None
