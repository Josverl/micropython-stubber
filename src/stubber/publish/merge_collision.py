"""
Merge two stubs for the same module that collide while a package is assembled.

The later (frozen) stub describes the actual source and stays the base. Declarations of the
earlier (merged) stub are only used where they add information:

- a signature that is strictly better typed, without dropping parameters
- a type annotation where the base has none
- declarations that are missing from the base
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Union

import libcst as cst
import libcst.matchers as m
from mpflash.logger import log

_VAGUE = {"Incomplete", "Any"}
_Statement = Union[cst.SimpleStatementLine, cst.BaseCompoundStatement]


def _is_typed(annotation: cst.Annotation | None) -> bool:
    if annotation is None:
        return False
    node = annotation.annotation
    return not (isinstance(node, cst.Name) and node.value in _VAGUE)


def _params(func: cst.FunctionDef) -> list[cst.Param]:
    p = func.params
    params = [*p.posonly_params, *p.params, *p.kwonly_params]
    return [x for x in params if x.name.value not in ("self", "cls")]


def _is_variadic_only(func: cst.FunctionDef) -> bool:
    """True for the `(*args, **kwargs)` signature of a firmware stub."""
    p = func.params
    return not _params(func) and (isinstance(p.star_arg, cst.Param) or p.star_kwarg is not None)


def _score(func: cst.FunctionDef) -> int:
    return sum(_is_typed(p.annotation) for p in _params(func))


def _better_params(new: cst.FunctionDef, old: cst.FunctionDef) -> bool:
    if _is_variadic_only(new):
        return False
    if _is_variadic_only(old):
        return bool(_params(new))
    for star in ("star_arg", "star_kwarg"):
        if isinstance(getattr(old.params, star), cst.Param) and not isinstance(getattr(new.params, star), cst.Param):
            return False
    return len(_params(new)) >= len(_params(old)) and _score(new) > _score(old)


def _name_of(statement: cst.CSTNode) -> str | None:
    if isinstance(statement, (cst.FunctionDef, cst.ClassDef)):
        return statement.name.value
    if isinstance(statement, cst.SimpleStatementLine):
        small = statement.body[0]
        if isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
            return small.target.value
        if isinstance(small, cst.Assign) and isinstance(small.targets[0].target, cst.Name):
            return small.targets[0].target.value
    return None


def _imported_names(statement: cst.CSTNode) -> set[str]:
    names: set[str] = set()
    if not isinstance(statement, cst.SimpleStatementLine):
        return names
    for small in statement.body:
        if isinstance(small, (cst.Import, cst.ImportFrom)) and not isinstance(small.names, cst.ImportStar):
            for alias in small.names:
                node = alias.asname.name if alias.asname else alias.name
                while isinstance(node, cst.Attribute):
                    node = node.value
                names.add(cst.ensure_type(node, cst.Name).value)
    return names


def _used_names(node: cst.CSTNode) -> set[str]:
    return {cst.ensure_type(n, cst.Name).value for n in m.findall(node, m.Name())}


def _by_name(body: Sequence[cst.CSTNode]) -> dict[str, list[cst.CSTNode]]:
    """Group declarations by name, so that overloads and properties stay together."""
    result: dict[str, list[cst.CSTNode]] = {}
    for statement in body:
        if name := _name_of(statement):
            result.setdefault(name, []).append(statement)
    return result


class _Merger:
    def __init__(self) -> None:
        self.used: set[str] = set()  # names referenced by code taken from the extra stub

    def function(self, base: cst.FunctionDef, extra: cst.FunctionDef) -> cst.FunctionDef:
        changes = {}
        if _better_params(extra, base):
            changes["params"] = extra.params
            self.used |= _used_names(extra.params)
        if _is_typed(extra.returns) and not _is_typed(base.returns) and not _is_variadic_only(extra):
            changes["returns"] = extra.returns
            self.used |= _used_names(extra.returns)  # type: ignore[arg-type]
        return base.with_changes(**changes)

    def group(self, base: list[cst.CSTNode], extra: list[cst.CSTNode]) -> list[cst.CSTNode]:
        """Merge the declarations that share one name."""
        first, other = base[0], extra[0]
        if len(base) == 1 and len(extra) == 1:
            if isinstance(first, cst.FunctionDef) and isinstance(other, cst.FunctionDef):
                return [self.function(first, other)]
            if isinstance(first, cst.ClassDef) and isinstance(other, cst.ClassDef):
                return [self.klass(first, other)]
            if isinstance(first, cst.SimpleStatementLine) and isinstance(other, cst.SimpleStatementLine):
                old, new = first.body[0], other.body[0]
                old_typed = isinstance(old, cst.AnnAssign) and _is_typed(old.annotation)
                if isinstance(new, cst.AnnAssign) and _is_typed(new.annotation) and not old_typed:
                    self.used |= _used_names(other)
                    return [other]
            return base
        # overloads: take the whole set when it is better typed than what the base has
        overloaded = len(extra) > 1 and all(isinstance(s, cst.FunctionDef) for s in [*base, *extra])
        if overloaded and max(map(_score, extra)) > max(map(_score, base)):  # type: ignore[arg-type]
            for statement in extra:
                self.used |= _used_names(statement)
            return extra
        return base

    def body(self, base: Sequence[cst.CSTNode], extra: Sequence[cst.CSTNode], *, has_bases: bool = False) -> list[cst.CSTNode]:
        base_groups = _by_name(base)
        extra_groups = _by_name(extra)
        imported = set().union(*map(_imported_names, base))

        result: list[cst.CSTNode] = []
        done: set[str] = set()
        for statement in base:
            name = _name_of(statement)
            if name is None or name not in extra_groups:
                result.append(statement)
            elif name not in done:
                done.add(name)
                result.extend(self.group(base_groups[name], extra_groups[name]))

        for name, group in extra_groups.items():
            if name in base_groups or name in imported:
                continue
            # an untyped method would hide the signature inherited from a base class
            if any(isinstance(s, cst.FunctionDef) and _is_variadic_only(s) and (has_bases or name == "__init__") for s in group):
                continue
            result.extend(group)
            for statement in group:
                self.used |= _used_names(statement)
        return result

    def klass(self, base: cst.ClassDef, extra: cst.ClassDef) -> cst.ClassDef:
        base_body = base.body.body
        if isinstance(base.body, cst.SimpleStatementSuite):
            base_body = [cst.SimpleStatementLine(body=base.body.body)]
        extra_body = extra.body.body
        if isinstance(extra.body, cst.SimpleStatementSuite):
            extra_body = [cst.SimpleStatementLine(body=extra.body.body)]
        merged = self.body(base_body, extra_body, has_bases=bool(base.bases))
        if len(merged) == len(base_body) and all(a is b for a, b in zip(merged, base_body)):
            return base
        block = base.body if isinstance(base.body, cst.IndentedBlock) else cst.IndentedBlock(body=[])
        return base.with_changes(body=block.with_changes(body=merged))


def _import_position(body: Sequence[cst.CSTNode]) -> int:
    """Index after the module docstring and any `__future__` imports."""
    position = 0
    for index, statement in enumerate(body):
        if m.matches(statement, m.SimpleStatementLine(body=[m.Expr(value=m.SimpleString() | m.ConcatenatedString())])) and index == 0:
            position = 1
        elif m.matches(statement, m.SimpleStatementLine(body=[m.ImportFrom(module=m.Name("__future__"))])):
            position = index + 1
    return position


def merge_sources(base_source: str, extra_source: str) -> str:
    """Return `base_source` enriched with the declarations of `extra_source`."""
    base = cst.parse_module(base_source)
    extra = cst.parse_module(extra_source)
    merger = _Merger()
    body = merger.body(base.body, extra.body)

    for statement in extra.body:
        if not isinstance(statement, cst.SimpleStatementLine):
            continue
        for small in statement.body:
            if isinstance(small, (cst.Import, cst.ImportFrom)) and not isinstance(small.names, cst.ImportStar):
                for alias in small.names:
                    if isinstance(alias.name, cst.Name) and alias.asname and alias.asname.name.value == alias.name.value:
                        merger.used.add(alias.asname.name.value)

    bound = set().union(*map(_imported_names, base.body), _by_name(body))
    imports: list[_Statement] = []
    for statement in extra.body:
        names = _imported_names(statement)
        if not names & (merger.used - bound):
            continue
        line = cst.ensure_type(statement, cst.SimpleStatementLine)
        small = line.body[0]
        aliases = [
            a.with_changes(comma=cst.MaybeSentinel.DEFAULT)
            for a in small.names  # type: ignore[union-attr]
            if _imported_names(cst.SimpleStatementLine(body=[small.with_changes(names=[a.with_changes(comma=cst.MaybeSentinel.DEFAULT)])]))
            & (merger.used - bound)
        ]
        imports.append(
            line.with_changes(
                body=[small.with_changes(names=aliases, lpar=None, rpar=None)]
                if isinstance(small, cst.ImportFrom)
                else [small.with_changes(names=aliases)]
            )
        )
        bound |= names & merger.used

    position = _import_position(body)
    body[position:position] = imports
    return base.with_changes(body=body).code


def merge_colliding_stub(target: Path, source: Path) -> bool:
    """
    Replace `target` with `source`, keeping the richer declarations already in `target`.

    Returns False, leaving `target` untouched, when either stub cannot be parsed.
    """
    try:
        merged = merge_sources(source.read_text(encoding="utf-8"), target.read_text(encoding="utf-8"))
    except cst.ParserSyntaxError as e:
        log.warning(f"Could not merge {source} into {target}: {e}")
        return False
    target.write_text(merged, encoding="utf-8")
    return True
