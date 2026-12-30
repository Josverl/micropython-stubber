"""
Merge two stubs for the same module that collide while a package is assembled.

The later (frozen) stub describes the actual source and stays the base. Declarations of the
earlier (merged) stub are only used where they add information:

- type annotations without changing known parameter kinds, names, or defaults
- overloads that preserve the frozen call shapes and annotations
- typing bases when the frozen class does not declare a base or metaclass
- declarations that are missing from the base
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import TypeGuard, Union

import libcst as cst
import libcst.matchers as m
from libcst.helpers import get_full_name_for_node
from loguru import logger as log

from stubber.codemod.merge_docstub import is_mp_available_decorator

# Variadic signatures
#
# `(*args, **kwargs)` can mean two opposite things that look identical:
# - a placeholder: the signature is unknown, e.g. firmware introspection cannot report parameters.
# - a real API: it accepts anything, e.g. a frozen wrapper that forwards its arguments.
# Discarding a real API rejects valid calls; keeping a placeholder can hide a better signature.
# `@mp_available` marks a signature as intentional, which separates the two:
# - a frozen signature marked `@mp_available` is never treated as a placeholder.
# - a frozen variadic-only signature is only replaced by a signature marked `@mp_available`.
#   Without the marker the frozen call shape is kept, even if it may be a placeholder.
# - a new untyped variadic method is not added to a class with bases, and no such `__init__`
#   is added, because it would hide the inherited signature. Marked methods are added.
# - a new untyped module function is added: there is nothing to hide.

_VAGUE = {"Incomplete", "Any"}
_TYPING_MODULES = {"typing", "typing_extensions"}
_STRING_VALUE_FORMS = {"Literal", "Annotated"}
_Statement = Union[cst.SimpleStatementLine, cst.BaseCompoundStatement]
_Import = Union[cst.Import, cst.ImportFrom]


def _is_typed(annotation: cst.Annotation | None) -> TypeGuard[cst.Annotation]:
    """Check for an annotation other than a bare `Any` or `Incomplete` placeholder."""
    if annotation is None:
        return False
    node = annotation.annotation
    return not (isinstance(node, cst.Name) and node.value in _VAGUE)


def _params(func: cst.FunctionDef) -> list[cst.Param]:
    """Return fixed parameters, excluding conventional receiver names."""
    p = func.params
    params = [*p.posonly_params, *p.params, *p.kwonly_params]
    return [x for x in params if x.name.value not in ("self", "cls")]


def _is_variadic_only(func: cst.FunctionDef) -> bool:
    """Check whether a signature has variadics but no fixed parameters beyond the receiver."""
    p = func.params
    return not _params(func) and (isinstance(p.star_arg, cst.Param) or p.star_kwarg is not None)


def _variadics(params: cst.Parameters) -> tuple[cst.Param | None, cst.Param | None]:
    """Return the `*args` and `**kwargs` parameters, ignoring a bare `*` separator."""
    return (params.star_arg if isinstance(params.star_arg, cst.Param) else None, params.star_kwarg)


def _is_intentional(func: cst.FunctionDef) -> bool:
    """Check whether the signature is explicitly declared with `@mp_available`."""
    return any(is_mp_available_decorator(d) for d in func.decorators)


def _is_placeholder(func: cst.FunctionDef) -> bool:
    """Check for a variadic-only signature without concrete variadic annotations or `@mp_available`."""
    return _is_variadic_only(func) and not _is_intentional(func) and not any(p and _is_typed(p.annotation) for p in _variadics(func.params))


def _enrich_param(base: cst.Param, extra: cst.Param | None, references: _UsedNames) -> cst.Param:
    """Fill a missing or placeholder annotation and record the names it uses."""
    if extra is not None and _is_typed(extra.annotation) and not _is_typed(base.annotation):
        extra.annotation.visit(references)
        return base.with_changes(annotation=extra.annotation)
    return base


def _enrich_params(base: cst.Parameters, extra: cst.Parameters, references: _UsedNames) -> cst.Parameters:
    """Add annotations without changing the frozen parameter list.

    Match fixed parameters by name first. For equally long positional lists,
    use the slot as a fallback if either side is positional-only and the extra
    name does not identify another frozen parameter. Match variadics by kind.
    """
    old_pos = [*base.posonly_params, *base.params]
    new_pos = [*extra.posonly_params, *extra.params]
    old_names = {p.name.value for p in [*old_pos, *base.kwonly_params]}
    new_by_name = {p.name.value: p for p in [*new_pos, *extra.kwonly_params]}
    positional = []
    for i, param in enumerate(old_pos):
        other = new_by_name.get(param.name.value)
        if (
            other is None
            and len(old_pos) == len(new_pos)
            and i < max(len(base.posonly_params), len(extra.posonly_params))
            and new_pos[i].name.value not in old_names
        ):
            other = new_pos[i]
        positional.append(_enrich_param(param, other, references))

    star, kwstar = _variadics(base)
    extra_star, extra_kwstar = _variadics(extra)
    posonly_count = len(base.posonly_params)
    return base.with_changes(
        posonly_params=positional[:posonly_count],
        params=positional[posonly_count:],
        kwonly_params=[_enrich_param(p, new_by_name.get(p.name.value), references) for p in base.kwonly_params],
        star_arg=_enrich_param(star, extra_star, references) if star is not None else base.star_arg,
        star_kwarg=_enrich_param(kwstar, extra_kwstar, references) if kwstar is not None else None,
    )


def _score(func: cst.FunctionDef) -> int:
    """Rank a signature by its number of concretely typed fixed parameters."""
    return sum(_is_typed(p.annotation) for p in _params(func))


def _keeps_annotation(old: cst.Annotation | None, new: cst.Annotation | None) -> bool:
    """Require the same annotation expression if the frozen annotation is concrete."""
    return not _is_typed(old) or (new is not None and old.annotation.deep_equals(new.annotation))


def _keeps_params(old: Sequence[cst.Param], new: Sequence[cst.Param], *, keyword: bool) -> bool:
    """Check that one parameter group retains its arity, types, and existing defaults.

    Names must also match when the parameters can be passed by keyword.
    """
    return len(old) == len(new) and all(
        (not keyword or before.name.value == after.name.value)
        and _keeps_annotation(before.annotation, after.annotation)
        and (before.default is None or (after.default is not None and before.default.deep_equals(after.default)))
        for before, after in zip(old, new)
    )


def _is_overload(decorator: cst.Decorator) -> bool:
    """Recognize bare and standard module-qualified `overload` decorators."""
    return get_full_name_for_node(decorator.decorator) in {"overload", "typing.overload", "typing_extensions.overload"}


def _keeps_signature(old: cst.FunctionDef, new: cst.FunctionDef) -> bool:
    """Check whether one overload can cover the whole frozen declaration.

    Compare parameter groups, variadics, return annotations, async status, and
    decorators rather than inferring type compatibility. The `overload` and
    `mp_available` markers are ignored. An intentional overload may replace the
    parameters of a placeholder.
    """
    decorators = [d.decorator for d in old.decorators if not (_is_overload(d) or is_mp_available_decorator(d))]
    new_decorators = [d.decorator for d in new.decorators if not (_is_overload(d) or is_mp_available_decorator(d))]
    return (
        (old.asynchronous is None) == (new.asynchronous is None)
        and len(decorators) == len(new_decorators)
        and all(a.deep_equals(b) for a, b in zip(decorators, new_decorators))
        and ((_is_placeholder(old) and _is_intentional(new)) or _keeps_parameters(old.params, new.params))
        and _keeps_annotation(old.returns, new.returns)
    )


def _keeps_parameters(before: cst.Parameters, after: cst.Parameters) -> bool:
    """Check that every frozen parameter group and variadic is preserved."""
    return (
        _keeps_params(before.posonly_params, after.posonly_params, keyword=False)
        and _keeps_params(before.params, after.params, keyword=True)
        and _keeps_params(before.kwonly_params, after.kwonly_params, keyword=True)
        and all(
            (a is None and b is None) or (a is not None and b is not None and _keeps_annotation(a.annotation, b.annotation))
            for a, b in zip(_variadics(before), _variadics(after))
        )
    )


def _name_of(statement: _Statement) -> str | None:
    """Get the declaration name for a class, function, or simple assignment."""
    if isinstance(statement, (cst.FunctionDef, cst.ClassDef)):
        return statement.name.value
    if isinstance(statement, cst.SimpleStatementLine):
        small = statement.body[0]
        if isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
            return small.target.value
        if isinstance(small, cst.Assign) and isinstance(small.targets[0].target, cst.Name):
            return small.targets[0].target.value
    return None


def _suite_body(suite: cst.BaseSuite) -> Sequence[_Statement]:
    """Expose inline and indented suites through the same statement-list interface."""
    if isinstance(suite, cst.SimpleStatementSuite):
        return [cst.SimpleStatementLine(body=suite.body)]
    body = cst.ensure_type(suite, cst.IndentedBlock).body
    return [s for s in body if isinstance(s, (cst.SimpleStatementLine, cst.BaseCompoundStatement))]


def _imports(statements: Sequence[_Statement]) -> Iterator[_Import]:
    """Yield imports in the current scope, including all branches of `if` guards."""
    for statement in statements:
        if isinstance(statement, cst.SimpleStatementLine):
            for small in statement.body:
                if isinstance(small, (cst.Import, cst.ImportFrom)):
                    yield small
        elif isinstance(statement, cst.If):
            yield from _imports(_suite_body(statement.body))
            if isinstance(statement.orelse, cst.If):
                yield from _imports([statement.orelse])
            elif statement.orelse is not None:
                yield from _imports(_suite_body(statement.orelse.body))


def _import_binding(alias: cst.ImportAlias) -> str:
    """Return the local name an import binds, using the root of an unaliased dotted import."""
    if alias.asname is not None:
        return cst.ensure_type(alias.asname.name, cst.Name).value
    return alias.evaluated_name.split(".", 1)[0]


def _imported_names(statements: Sequence[_Statement]) -> set[str]:
    """Collect explicit import bindings without expanding wildcard imports."""
    return {_import_binding(alias) for node in _imports(statements) if not isinstance(node.names, cst.ImportStar) for alias in node.names}


def _annotation_forms(body: Sequence[_Statement]) -> dict[str, str]:
    """Map bare and imported spellings of `Literal` and `Annotated` to their canonical names."""
    forms = {name: name for name in _STRING_VALUE_FORMS}
    for node in _imports(body):
        if isinstance(node, cst.Import):
            for alias in node.names:
                if alias.evaluated_name in _TYPING_MODULES:
                    forms.update({f"{_import_binding(alias)}.{name}": name for name in _STRING_VALUE_FORMS})
        elif (
            not node.relative
            and node.module is not None
            and get_full_name_for_node(node.module) in _TYPING_MODULES
            and not isinstance(node.names, cst.ImportStar)
        ):
            for alias in node.names:
                if alias.evaluated_name in _STRING_VALUE_FORMS:
                    forms[_import_binding(alias)] = alias.evaluated_name
    return forms


class _UsedNames(cst.CSTVisitor):
    """Collect names from copied CST fragments for import selection.

    Parse quoted types in annotations without treating literal values or
    annotation metadata as forward references.
    """

    def __init__(self, forms: dict[str, str]) -> None:
        """Initialize the collector with the source module's annotation spellings."""
        self.names: set[str] = set()
        self.forms = forms
        self.in_annotation = False

    def visit_Name(self, node: cst.Name) -> None:
        """Record a name encountered in the copied fragment."""
        self.names.add(node.value)

    def visit_Attribute(self, node: cst.Attribute) -> bool:
        """Visit the attribute's base, since the member name is not a local binding."""
        node.value.visit(self)
        return False

    def visit_Annotation(self, node: cst.Annotation) -> bool:
        """Enable forward-reference parsing while visiting the annotation expression."""
        self.in_annotation = True
        node.annotation.visit(self)
        self.in_annotation = False
        return False

    def visit_Subscript(self, node: cst.Subscript) -> bool:
        """Treat `Literal` arguments and all but the first `Annotated` argument as values."""
        name = get_full_name_for_node(node.value)
        if not self.in_annotation or name is None or name not in self.forms:
            return True
        node.value.visit(self)
        for i, element in enumerate(node.slice):
            self.in_annotation = self.forms[name] == "Annotated" and i == 0
            element.visit(self)
        self.in_annotation = True
        return False

    def visit_SimpleString(self, node: cst.SimpleString) -> bool:
        """Inspect a single string for forward references in a type position."""
        return self._visit_string(node)

    def visit_ConcatenatedString(self, node: cst.ConcatenatedString) -> bool:
        """Inspect adjacent strings as one expression rather than separate types."""
        return self._visit_string(node)

    def _visit_string(self, node: cst.SimpleString | cst.ConcatenatedString) -> bool:
        """Parse a quoted type expression and collect its names without visiting the raw string."""
        if self.in_annotation and isinstance(value := node.evaluated_value, str):
            try:
                cst.parse_expression(value).visit(self)
            except cst.ParserSyntaxError as e:
                log.warning(f"Could not read forward annotation {value!r}: {e}")
        return False


def _by_name(body: Sequence[_Statement]) -> dict[str, list[_Statement]]:
    """Group declarations by name, so that overloads and properties stay together."""
    result: dict[str, list[_Statement]] = {}
    for statement in body:
        if name := _name_of(statement):
            result.setdefault(name, []).append(statement)
    return result


class _Merger:
    """Enrich frozen declarations and track the names referenced by the added typing."""

    def __init__(self, extra: Sequence[_Statement]) -> None:
        """Set up name collection using the extra stub's import aliases."""
        self.references = _UsedNames(_annotation_forms(extra))

    def function(self, base: cst.FunctionDef, extra: cst.FunctionDef) -> cst.FunctionDef:
        """Fill missing signature types without replacing the frozen stub body.

        Filling missing annotations does not require `@mp_available` on the
        reference signature and normally preserves the frozen call shape.
        An untyped variadic-only signature (such as `*args, **kwargs`) may be a
        placeholder or a real forwarding API. Replace its parameter list only
        if the frozen signature is unmarked and the extra signature explicitly
        opts in with `@mp_available`.
        """
        if _is_placeholder(base) and _is_intentional(extra):
            params = extra.params
            params.visit(self.references)
        else:
            params = _enrich_params(base.params, extra.params, self.references)
        returns = base.returns
        if _is_typed(extra.returns) and not _is_typed(returns) and not _is_placeholder(extra):
            returns = extra.returns
            returns.visit(self.references)
        if params.deep_equals(base.params) and returns is base.returns:
            return base
        return base.with_changes(params=params, returns=returns)

    def group(self, base: list[_Statement], extra: list[_Statement]) -> list[_Statement]:
        """Merge declarations that share one name.

        Replace a function group with richer overloads only if each frozen
        declaration and each replacement have a compatible counterpart.
        """
        first, other = base[0], extra[0]
        if len(base) == 1 and len(extra) == 1:
            if isinstance(first, cst.FunctionDef) and isinstance(other, cst.FunctionDef):
                return [self.function(first, other)]
            if isinstance(first, cst.ClassDef) and isinstance(other, cst.ClassDef):
                return [self.klass(first, other)]
            if isinstance(first, cst.SimpleStatementLine) and isinstance(other, cst.SimpleStatementLine):
                old, new = first.body[0], other.body[0]
                old_typed = isinstance(old, cst.AnnAssign) and _is_typed(old.annotation)
                if (
                    isinstance(new, cst.AnnAssign)
                    and _is_typed(new.annotation)
                    and not old_typed
                    and (isinstance(old, cst.AnnAssign) or (isinstance(old, cst.Assign) and len(old.targets) == 1))
                ):
                    value = old.value if old.value is not None else new.value
                    new.annotation.visit(self.references)
                    if value is new.value and value is not None:
                        value.visit(self.references)
                    return [first.with_changes(body=[new.with_changes(value=value), *first.body[1:]])]
            return base
        before = [s for s in base if isinstance(s, cst.FunctionDef)]
        after = [s for s in extra if isinstance(s, cst.FunctionDef) and any(_is_overload(d) for d in s.decorators)]
        if (
            len(before) == len(base)
            and len(after) == len(extra) > 1
            and max(map(_score, after)) > max(map(_score, before))
            and all(any(_keeps_signature(old, new) for new in after) for old in before)
            and all(any(_keeps_signature(old, new) for old in before) for new in after)
        ):
            for statement in after:
                statement.visit(self.references)
            return extra
        return base

    def body(self, base: Sequence[_Statement], extra: Sequence[_Statement], *, has_bases: bool = False) -> list[_Statement]:
        """Merge matching declarations, then append missing ones.

        Respect existing import bindings and skip placeholder methods that would
        hide inherited signatures or stand in for a constructor.
        """
        base_groups = _by_name(base)
        extra_groups = _by_name(extra)
        imported = _imported_names(base)

        result: list[_Statement] = []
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
            if any(isinstance(s, cst.FunctionDef) and _is_placeholder(s) and (has_bases or name == "__init__") for s in group):
                continue
            result.extend(group)
            for statement in group:
                statement.visit(self.references)
        return result

    def klass(self, base: cst.ClassDef, extra: cst.ClassDef) -> cst.ClassDef:
        """Merge class members and add typing bases only if no base or metaclass is declared."""
        bases = base.bases
        if not bases and not base.keywords:
            bases = extra.bases
            for arg in bases:
                arg.visit(self.references)
        base_body = _suite_body(base.body)
        merged = self.body(base_body, _suite_body(extra.body), has_bases=bool(bases))
        if len(merged) == len(base_body) and all(a is b for a, b in zip(merged, base_body)):
            return base if bases is base.bases else base.with_changes(bases=bases)
        block = base.body if isinstance(base.body, cst.IndentedBlock) else cst.IndentedBlock(body=[])
        return base.with_changes(bases=bases, body=block.with_changes(body=merged))


def _import_position(body: Sequence[cst.CSTNode]) -> int:
    """Index after the module docstring and any `__future__` imports."""
    position = 0
    for index, statement in enumerate(body):
        if m.matches(statement, m.SimpleStatementLine(body=[m.Expr(value=m.SimpleString() | m.ConcatenatedString())])) and index == 0:
            position = 1
        elif m.matches(statement, m.SimpleStatementLine(body=[m.ImportFrom(module=m.Name("__future__"))])):
            position = index + 1
    return position


def _select_suite(suite: cst.BaseSuite, needed: set[str]) -> cst.BaseSuite | None:
    """Filter a guarded suite to needed imports, returning `None` if none remain."""
    body = _select_imports(_suite_body(suite), needed)
    if not body:
        return None
    if isinstance(suite, cst.SimpleStatementSuite):
        return suite.with_changes(body=cst.ensure_type(body[0], cst.SimpleStatementLine).body)
    return cst.ensure_type(suite, cst.IndentedBlock).with_changes(body=body)


def _select_if(node: cst.If, needed: set[str]) -> cst.If | None:
    """Keep needed imports under their original guards, including `elif` and `else` branches."""
    body = _select_suite(node.body, needed)
    alternative = node.orelse
    if isinstance(alternative, cst.If):
        alternative = _select_if(alternative, needed)
    elif alternative is not None:
        other_body = _select_suite(alternative.body, needed)
        alternative = alternative.with_changes(body=other_body) if other_body is not None else None
    if body is None and alternative is None:
        return None
    # Keep the original condition even when only the else branch imports a needed name.
    return node.with_changes(body=body or cst.IndentedBlock(body=[cst.SimpleStatementLine(body=[cst.Pass()])]), orelse=alternative)


def _select_imports(statements: Sequence[_Statement], needed: set[str]) -> list[_Statement]:
    """Copy only needed import bindings, preserving `if` guards and skipping wildcard and future imports."""
    selected: list[_Statement] = []
    for statement in statements:
        if isinstance(statement, cst.If):
            if guard := _select_if(statement, needed):
                selected.append(guard)
        elif isinstance(statement, cst.SimpleStatementLine):
            imports: list[_Import] = []
            for small in statement.body:
                if not isinstance(small, (cst.Import, cst.ImportFrom)) or isinstance(small.names, cst.ImportStar):
                    continue
                if isinstance(small, cst.ImportFrom) and isinstance(small.module, cst.Name) and small.module.value == "__future__":
                    continue
                aliases = [a for a in small.names if _import_binding(a) in needed]
                if len(aliases) == len(small.names):
                    imports.append(small)
                elif aliases:
                    aliases = [a.with_changes(comma=cst.MaybeSentinel.DEFAULT) for a in aliases]
                    if isinstance(small, cst.ImportFrom):
                        imports.append(small.with_changes(names=aliases, lpar=None, rpar=None))
                    else:
                        imports.append(small.with_changes(names=aliases))
            if imports:
                selected.append(statement.with_changes(body=imports))
    return selected


def merge_sources(base_source: str, extra_source: str) -> str:
    """Enrich the frozen stub with declarations from the extra stub.

    Carry over explicit re-exports and imports needed by copied declarations or
    by conditions that guard those imports.
    """
    base = cst.parse_module(base_source)
    extra = cst.parse_module(extra_source)
    merger = _Merger(extra.body)
    body = merger.body(base.body, extra.body)

    for node in _imports(extra.body):
        if not isinstance(node.names, cst.ImportStar):
            for alias in node.names:
                if alias.evaluated_alias == alias.evaluated_name:
                    merger.references.names.add(alias.evaluated_name)

    bound = _imported_names(base.body) | _by_name(body).keys()
    while True:
        used = merger.references.names.copy()
        imports = _select_imports(extra.body, used - bound)
        for statement in imports:
            for guard in m.findall(statement, m.If()):
                cst.ensure_type(guard, cst.If).test.visit(merger.references)
        if merger.references.names == used:
            break

    position = next((i + 1 for i in range(len(body) - 1, -1, -1) if any(_imports([body[i]]))), _import_position(body))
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
