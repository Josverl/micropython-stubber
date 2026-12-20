"""Select supported module globals and explicit public exports."""

from __future__ import annotations

from collections.abc import Sequence, Set

import libcst as cst

from ._common import StdlibTransformError, _assigned, _name, _replace, _unique

_EMPTY_NAMES: Set[str] = frozenset()


def collect_module_variables(source: str) -> set[str]:
    """Collect direct module assignment bindings, including destructuring.

    Conditional declarations and class/function locals are deliberately not
    flattened into the unconditional module interface. The caller combines
    docstub and firmware names to decide which typeshed globals to retain;
    collecting bindings does not depend on the spelling of their values.
    """
    return set().union(
        *(
            _assigned(small)
            for statement in cst.parse_module(source).body
            if isinstance(statement, cst.SimpleStatementLine)
            for small in statement.body
        )
    )


def prune_module_variables(source: str, keep: Set[str], *, preserve: Set[str] = _EMPTY_NAMES) -> str:
    """Remove unsupported direct globals without touching nested declarations.

    Keep private bindings and explicit type aliases/type-variable declarations:
    these are typing infrastructure, not runtime globals. Never mutate ``keep``.
    A shared assignment is retained if any of its bindings must survive.

    Only direct module statements are filtered. A declaration's complete CST
    node is removed, so multiline annotations cannot leave dangling fragments.
    Other small statements on the same semicolon-separated line are preserved.
    """
    module = cst.parse_module(source)
    body: list[cst.BaseStatement] = []
    for statement in module.body:
        if not isinstance(statement, cst.SimpleStatementLine):
            body.append(statement)
            continue
        retained: list[cst.BaseSmallStatement] = []
        for small in statement.body:
            names = _assigned(small)
            value = small.value if isinstance(small, (cst.Assign, cst.AnnAssign)) else None
            alias = isinstance(small, cst.AnnAssign) and _name(small.annotation.annotation) in {
                "TypeAlias",
                "typing.TypeAlias",
                "typing_extensions.TypeAlias",
            }
            support = isinstance(value, cst.Call) and (_name(value.func) or "").split(".")[-1] in {
                "TypeVar",
                "ParamSpec",
                "TypeVarTuple",
                "NewType",
            }
            if not names or alias or support or any(name.startswith("_") or name in keep or name in preserve for name in names):
                retained.append(small)
        if retained:
            body.append(statement.with_changes(body=retained))
    return module.with_changes(body=body).code


def set_module_all(source: str, exports: Sequence[str]) -> str:
    """Replace the module export list without modifying other or nested lists.

    Accept annotated and multiline assignments, but reject ambiguous or shared
    assignment targets. If absent, insert ``__all__`` after the module docstring
    and direct imports so those retain their special placement.
    """
    module = cst.parse_module(source)
    targets = [
        small
        for statement in module.body
        if isinstance(statement, cst.SimpleStatementLine)
        for small in statement.body
        if "__all__" in _assigned(small)
    ]
    value = cst.List([cst.Element(cst.SimpleString(repr(name))) for name in exports])
    if targets:
        target = _unique(targets, "module __all__ assignment")
        if isinstance(target, cst.Assign):
            if len(target.targets) != 1 or not isinstance(target.targets[0].target, cst.Name):
                raise StdlibTransformError("Module __all__ must have a single name target")
            return _replace(module, target, target.with_changes(value=value)).code
        if isinstance(target, cst.AnnAssign):
            return _replace(module, target, target.with_changes(value=value)).code
    index = 0
    for i, statement in enumerate(module.body):
        if isinstance(statement, cst.SimpleStatementLine) and all(
            isinstance(small, (cst.Import, cst.ImportFrom)) for small in statement.body
        ):
            index = i + 1
        elif i == 0 and isinstance(statement, cst.SimpleStatementLine) and isinstance(statement.body[0], cst.Expr):
            if isinstance(statement.body[0].value, cst.SimpleString):
                index = 1
    assignment = cst.SimpleStatementLine([cst.Assign([cst.AssignTarget(cst.Name("__all__"))], value)])
    return module.with_changes(body=[*module.body[:index], assignment, *module.body[index:]]).code
