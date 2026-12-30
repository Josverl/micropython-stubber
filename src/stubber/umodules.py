"""Generate MicroPython u-module alias stubs."""

from __future__ import annotations

import ast
from pathlib import Path

from loguru import logger as log

from stubber.utils.config import CONFIG


def _public_name(name: str) -> bool:
    return not name.startswith("_")


def _assigned_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _assigned_names(target.value)
    if isinstance(target, (ast.List, ast.Tuple)):
        return [name for item in target.elts for name in _assigned_names(item)]
    return []


def _static_all(statements: list[ast.stmt]) -> list[str] | None:
    for statement in statements:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if not any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
            continue
        value = statement.value
        if not isinstance(value, (ast.List, ast.Tuple)):
            return None
        names = [item.value for item in value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)]
        return names if len(names) == len(value.elts) else None
    return None


def _declared_names(statements: list[ast.stmt]) -> list[str]:
    names: list[str] = []
    for statement in statements:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(statement.name)
        elif isinstance(statement, ast.Assign):
            for target in statement.targets:
                names.extend(_assigned_names(target))
        elif isinstance(statement, ast.AnnAssign):
            names.extend(_assigned_names(statement.target))
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            for alias in statement.names:
                if alias.name != "*" and alias.asname == alias.name:
                    names.append(alias.name)
        elif isinstance(statement, ast.If):
            names.extend(_declared_names(statement.body))
            names.extend(_declared_names(statement.orelse))
        elif isinstance(statement, ast.Try):
            names.extend(_declared_names(statement.body))
            names.extend(_declared_names(statement.orelse))
            names.extend(_declared_names(statement.finalbody))
            for handler in statement.handlers:
                names.extend(_declared_names(handler.body))
        elif isinstance(statement, ast.Match):
            for case in statement.cases:
                names.extend(_declared_names(case.body))
    return names


def public_stub_names(stub_path: Path) -> list[str]:
    """Return the public names exported by a stub module."""
    module = ast.parse(stub_path.read_text(encoding="utf-8"), filename=str(stub_path))
    names = _static_all(module.body)
    if names is None:
        names = [name for name in _declared_names(module.body) if _public_name(name)]
    return list(dict.fromkeys(names))


def _canonical_stub(module_name: str, folders: tuple[Path, ...]) -> Path | None:
    for folder in folders:
        for candidate in (folder / f"{module_name}.pyi", folder / module_name / "__init__.pyi"):
            if candidate.is_file():
                return candidate
    return None


def write_umodule_stub(target_folder: Path, module_name: str, *, source_folder: Path | None = None) -> Path:
    """Re-export the canonical stub from the target, source, or shared stdlib, in that order."""
    target = target_folder / f"u{module_name}.pyi"
    reference = module_name
    folders = (target_folder,) if source_folder is None else (target_folder, source_folder)
    canonical = _canonical_stub(module_name, folders)
    if canonical is None:
        stdlib = CONFIG.publish_path / "micropython-stdlib-stubs" / "stdlib"
        canonical = _canonical_stub(module_name, (stdlib,))
        if canonical is not None:
            reference = f"the stdlib module {module_name}"

    lines = [f"# This umodule is a MicroPython reference to {reference}"]
    if canonical is None:
        log.warning(f"Canonical stub for {module_name} not found in {target_folder}; using a wildcard alias")
        lines.append(f"from {module_name} import *")
    else:
        tree = ast.parse(canonical.read_text(encoding="utf-8"), filename=str(canonical))
        if _static_all(tree.body) is None and any(
            isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names) for node in ast.walk(tree)
        ):
            # Names pulled in through wildcard imports cannot be enumerated statically.
            lines.append(f"from {module_name} import *")
        lines.extend(f"from {module_name} import {name} as {name}" for name in public_stub_names(canonical))
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target
