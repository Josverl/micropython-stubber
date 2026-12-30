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
#
# Annotations guessed from defaults
#
# Frozen stubs of unannotated sources get annotations guessed from the default value, such as
# `timing: int = 1` or `pin: Incomplete | None = None`. These are not part of the source contract,
# so a union that still accepts the guessed type, such as `int | tuple[int, int]`, replaces them.

_VAGUE = {"Incomplete", "Any"}
_TYPING_MODULES = {"typing", "typing_extensions"}
_STRING_VALUE_FORMS = {"Literal", "Annotated"}
_TYPE_ALIAS_NAMES = {"TypeAlias"}
_Statement = Union[cst.SimpleStatementLine, cst.BaseCompoundStatement]
_Import = Union[cst.Import, cst.ImportFrom]
_Guard = tuple[tuple[str, bool], ...]
_Declarations = dict[str, list[tuple[list[_Statement], _Guard]]]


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


def _union_members(node: cst.BaseExpression) -> set[str]:
    """Return the source code of each member of a `|`, `Union` or `Optional` annotation."""
    if isinstance(node, cst.BinaryOperation) and isinstance(node.operator, cst.BitOr):
        return _union_members(node.left) | _union_members(node.right)
    if isinstance(node, cst.Subscript):
        name = (get_full_name_for_node(node.value) or "").rsplit(".", 1)[-1]
        if name in {"Union", "Optional"}:
            members = {"None"} if name == "Optional" else set()
            for element in node.slice:
                if isinstance(element.slice, cst.Index):
                    members |= _union_members(element.slice.value)
            return members
    return {cst.Module([]).code_for_node(node)}


def _default_type(default: cst.BaseExpression) -> str | None:
    """Name the type that stubgen guesses for a parameter with this default value."""
    if isinstance(default, cst.UnaryOperation) and isinstance(default.operator, cst.Minus):
        default = default.expression
    if isinstance(default, cst.Integer):
        return "int"
    if isinstance(default, cst.Float):
        return "float"
    if isinstance(default, cst.SimpleString):
        return "bytes" if "b" in default.prefix.lower() else "str"
    if isinstance(default, cst.Name):
        return {"True": "bool", "False": "bool", "None": "None"}.get(default.value)
    return None


def _widens_guess(base: cst.Param, extra: cst.Annotation) -> bool:
    """Check whether `extra` is a union that widens an annotation guessed from the default."""
    if base.annotation is None or base.default is None:
        return False
    guess = _default_type(base.default)
    old = _union_members(base.annotation.annotation)
    new = _union_members(extra.annotation)
    return guess in old and old - _VAGUE == {guess} and guess in new and len(new) > 1 and old != new


def _enrich_param(base: cst.Param, extra: cst.Param | None, references: _UsedNames) -> cst.Param:
    """Fill a missing, placeholder or guessed annotation and record the names it uses."""
    if (
        extra is not None
        and _is_typed(extra.annotation)
        and (not _is_typed(base.annotation) or _widens_guess(base, extra.annotation))
        and not references.has_conflict(extra.annotation)
    ):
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
        if isinstance(small, cst.TypeAlias):
            return cst.ensure_type(small.name, cst.Name).value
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


def _import_identity(node: _Import, alias: cst.ImportAlias) -> tuple[str, ...]:
    """Identify the imported object independently of its local binding name."""
    if isinstance(node, cst.Import):
        return ("import", alias.evaluated_name)
    return (
        "from",
        "." * len(node.relative),
        (get_full_name_for_node(node.module) or "") if node.module is not None else "",
        alias.evaluated_name,
    )


def _guarded_import_aliases(statements: Sequence[_Statement], guard: _Guard = ()) -> Iterator[tuple[_Import, cst.ImportAlias, _Guard]]:
    """Yield imported aliases with their conditions, including `else` branches."""
    for statement in statements:
        if isinstance(statement, cst.SimpleStatementLine):
            for node in statement.body:
                if isinstance(node, (cst.Import, cst.ImportFrom)) and not isinstance(node.names, cst.ImportStar):
                    for alias in node.names:
                        yield node, alias, guard
        elif isinstance(statement, cst.If):
            condition = cst.Module([]).code_for_node(statement.test)
            yield from _guarded_import_aliases(_suite_body(statement.body), (*guard, (condition, True)))
            if isinstance(statement.orelse, cst.If):
                yield from _guarded_import_aliases([statement.orelse], (*guard, (condition, False)))
            elif statement.orelse is not None:
                yield from _guarded_import_aliases(_suite_body(statement.orelse.body), (*guard, (condition, False)))


def _guarded_imports(statements: Sequence[_Statement], guard: _Guard = ()) -> Iterator[tuple[str, tuple[str, ...], _Guard]]:
    """Yield imports with their binding identity and the conditions that guard them."""
    for node, alias, path in _guarded_import_aliases(statements, guard):
        yield _import_binding(alias), _import_identity(node, alias), path


def _guards_overlap(left: _Guard, right: _Guard) -> bool:
    """Check whether two guarded imports can be active at the same time."""
    left_conditions = dict(left)
    return all(left_conditions.get(condition, value) == value for condition, value in right)


def _guard_covers(existing: _Guard, candidate: _Guard) -> bool:
    """Check whether an existing import is present wherever a candidate import is."""
    candidate_conditions = dict(candidate)
    return all(candidate_conditions.get(condition) == value for condition, value in existing)


def _binding_conflicts(base: Sequence[_Statement], extra: Sequence[_Statement]) -> set[str]:
    """Find import bindings that would resolve to different objects in the merged stub."""
    old: dict[str, list[tuple[tuple[str, ...], _Guard]]] = {}
    new: dict[str, list[tuple[tuple[str, ...], _Guard]]] = {}
    for binding, identity, guard in _guarded_imports(base):
        old.setdefault(binding, []).append((identity, guard))
    for binding, identity, guard in _guarded_imports(extra):
        new.setdefault(binding, []).append((identity, guard))
    conflicts = {
        binding
        for binding in old.keys() & new.keys()
        if any(
            old_identity != new_identity and _guards_overlap(old_guard, new_guard)
            for old_identity, old_guard in old[binding]
            for new_identity, new_guard in new[binding]
        )
    }
    for imports, body in ((new, base), (old, extra)):
        conflicts.update(
            name
            for name, _, declaration_guard in _declaration_groups(body)
            if any(_guards_overlap(import_guard, declaration_guard) for _, import_guard in imports.get(name, ()))
        )
    return conflicts


def _upgrade_import(
    node: _Import,
    guard: _Guard,
    exports: Sequence[tuple[tuple[str, ...], str, cst.AsName, _Guard]],
) -> _Import:
    if isinstance(node.names, cst.ImportStar):
        return node
    aliases = []
    for alias in node.names:
        binding = _import_binding(alias)
        asname = next(
            (
                export_asname
                for identity, export_binding, export_asname, export_guard in exports
                if alias.asname is None
                and identity == _import_identity(node, alias)
                and export_binding == binding
                and _guard_covers(export_guard, guard)
            ),
            None,
        )
        aliases.append(alias.with_changes(asname=asname) if asname is not None else alias)
    return node.with_changes(names=aliases)


def _upgrade_suite(
    suite: cst.BaseSuite,
    guard: _Guard,
    exports: Sequence[tuple[tuple[str, ...], str, cst.AsName, _Guard]],
) -> cst.BaseSuite:
    if isinstance(suite, cst.SimpleStatementSuite):
        body = [_upgrade_small_statement(small, guard, exports) for small in suite.body]
        return suite.with_changes(body=body)
    block = cst.ensure_type(suite, cst.IndentedBlock)
    return block.with_changes(body=[_upgrade_statement(statement, guard, exports) for statement in block.body])


def _upgrade_small_statement(
    statement: cst.BaseSmallStatement,
    guard: _Guard,
    exports: Sequence[tuple[tuple[str, ...], str, cst.AsName, _Guard]],
) -> cst.BaseSmallStatement:
    if isinstance(statement, (cst.Import, cst.ImportFrom)):
        return _upgrade_import(statement, guard, exports)
    return statement


def _upgrade_statement(
    statement: cst.BaseStatement,
    guard: _Guard,
    exports: Sequence[tuple[tuple[str, ...], str, cst.AsName, _Guard]],
) -> cst.BaseStatement:
    if isinstance(statement, cst.SimpleStatementLine):
        return statement.with_changes(body=[_upgrade_small_statement(small, guard, exports) for small in statement.body])
    if isinstance(statement, cst.If):
        condition = cst.Module([]).code_for_node(statement.test)
        body = _upgrade_suite(statement.body, (*guard, (condition, True)), exports)
        alternative = statement.orelse
        if isinstance(alternative, cst.If):
            alternative = cst.ensure_type(_upgrade_statement(alternative, (*guard, (condition, False)), exports), cst.If)
        elif alternative is not None:
            alternative = alternative.with_changes(body=_upgrade_suite(alternative.body, (*guard, (condition, False)), exports))
        return statement.with_changes(body=body, orelse=alternative)
    return statement


def _upgrade_reexports(base: cst.Module, extra: cst.Module) -> cst.Module:
    exports = [
        (_import_identity(node, alias), _import_binding(alias), alias.asname, guard)
        for node, alias, guard in _guarded_import_aliases(extra.body)
        if alias.asname is not None and _import_binding(alias) == alias.evaluated_name
    ]
    return base.with_changes(body=[_upgrade_statement(statement, (), exports) for statement in base.body])


def _imported_names(statements: Sequence[_Statement]) -> set[str]:
    """Collect explicit import bindings without expanding wildcard imports."""
    return {_import_binding(alias) for node in _imports(statements) if not isinstance(node.names, cst.ImportStar) for alias in node.names}


def _annotation_forms(body: Sequence[_Statement]) -> dict[str, str]:
    """Map typing form spellings to canonical names for quoted-value handling."""
    forms = {name: name for name in _STRING_VALUE_FORMS | _TYPE_ALIAS_NAMES}
    for node in _imports(body):
        if isinstance(node, cst.Import):
            for alias in node.names:
                if alias.evaluated_name in _TYPING_MODULES:
                    forms.update({f"{_import_binding(alias)}.{name}": name for name in _STRING_VALUE_FORMS | _TYPE_ALIAS_NAMES})
        elif (
            not node.relative
            and node.module is not None
            and get_full_name_for_node(node.module) in _TYPING_MODULES
            and not isinstance(node.names, cst.ImportStar)
        ):
            for alias in node.names:
                if alias.evaluated_name in _STRING_VALUE_FORMS | _TYPE_ALIAS_NAMES:
                    forms[_import_binding(alias)] = alias.evaluated_name
    return forms


class _UsedNames(cst.CSTVisitor):
    """Collect names from copied CST fragments for import selection.

    Parse quoted types in annotations without treating literal values or
    annotation metadata as forward references.
    """

    def __init__(self, forms: dict[str, str], conflicts: set[str] | None = None) -> None:
        """Initialize the collector with the source module's annotation spellings."""
        self.names: set[str] = set()
        self.forms = forms
        self.conflicts = conflicts or set()
        self.in_annotation = False

    def has_conflict(self, node: cst.CSTNode) -> bool:
        """Check whether a fragment depends on a binding the merge cannot preserve."""
        return bool(self.dependencies(node) & self.conflicts)

    def dependencies(self, node: cst.CSTNode) -> set[str]:
        """Collect referenced names without modifying the names selected for output."""
        probe = _UsedNames(self.forms)
        node.visit(probe)
        return probe.names

    def visit_Name(self, node: cst.Name) -> None:
        """Record a name encountered in the copied fragment."""
        self.names.add(node.value)

    def visit_Attribute(self, node: cst.Attribute) -> bool:
        """Visit the attribute's base, since the member name is not a local binding."""
        node.value.visit(self)
        return False

    def visit_Param(self, node: cst.Param) -> bool:
        """Collect parameter types and defaults, not the parameter's local name."""
        if node.annotation is not None:
            node.annotation.visit(self)
        if node.default is not None:
            node.default.visit(self)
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
        in_annotation = self.in_annotation
        for i, element in enumerate(node.slice):
            self.in_annotation = self.forms[name] == "Annotated" and i == 0
            element.visit(self)
        self.in_annotation = in_annotation
        return False

    def visit_AnnAssign(self, node: cst.AnnAssign) -> bool:
        """Scan type-alias values as types while leaving ordinary assignment values alone."""
        node.target.visit(self)
        node.annotation.visit(self)
        alias_name = get_full_name_for_node(node.annotation.annotation)
        if node.value is not None:
            if alias_name in self.forms and self.forms[alias_name] == "TypeAlias":
                previous = self.in_annotation
                self.in_annotation = True
                node.value.visit(self)
                self.in_annotation = previous
            else:
                node.value.visit(self)
        return False

    def visit_TypeAlias(self, node: cst.TypeAlias) -> bool:
        """Treat PEP 695 alias values as type expressions."""
        node.name.visit(self)
        if node.type_parameters is not None:
            node.type_parameters.visit(self)
        previous = self.in_annotation
        self.in_annotation = True
        node.value.visit(self)
        self.in_annotation = previous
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


def _declaration_groups(body: Sequence[_Statement], guard: _Guard = ()) -> Iterator[tuple[str, list[_Statement], _Guard]]:
    """Yield declarations at module/class scope and inside every `if` branch."""
    for name, group in _by_name(body).items():
        yield name, group, guard
    for statement in body:
        if not isinstance(statement, cst.If):
            continue
        condition = cst.Module([]).code_for_node(statement.test)
        yield from _declaration_groups(_suite_body(statement.body), (*guard, (condition, True)))
        if isinstance(statement.orelse, cst.If):
            yield from _declaration_groups([statement.orelse], (*guard, (condition, False)))
        elif statement.orelse is not None:
            yield from _declaration_groups(_suite_body(statement.orelse.body), (*guard, (condition, False)))


def _declarations(body: Sequence[_Statement]) -> _Declarations:
    """Group declarations by name while retaining their enclosing guard paths."""
    result: _Declarations = {}
    for name, group, guard in _declaration_groups(body):
        result.setdefault(name, []).append((group, guard))
    return result


def _guard_tests(guard: _Guard) -> Iterator[cst.BaseExpression]:
    """Recover the original test expressions along a guard path."""
    for source, _ in guard:
        yield cst.parse_expression(source)


def _guard_test(guard: _Guard) -> cst.BaseExpression:
    """Combine the tests along a guard path into one equivalent condition."""
    if len(guard) == 1 and guard[0][1]:
        return cst.parse_expression(guard[0][0])
    tests = [cst.parse_expression(f"({source})" if expected else f"not ({source})") for source, expected in guard]
    condition = tests[0]
    for test in tests[1:]:
        condition = cst.BooleanOperation(condition, cst.And(), test)
    return condition


def _property_accessor(func: cst.FunctionDef) -> tuple[tuple[str, str], cst.Decorator] | None:
    """Return a property's accessor role and the decorator that defines it."""
    for decorator in func.decorators:
        name = get_full_name_for_node(decorator.decorator)
        if name in {"property", "builtins.property"}:
            return ("getter", name), decorator
        if name is not None and name.endswith((".setter", ".deleter")):
            target, role = name.rsplit(".", 1)
            if target.rsplit(".", 1)[-1] == func.name.value:
                return (role, target), decorator
    return None


def _matching_property_accessor(base: cst.FunctionDef, extra: cst.FunctionDef) -> bool:
    """Require the same property role, async behavior, and remaining decorators."""
    old = _property_accessor(base)
    new = _property_accessor(extra)
    if old is None or new is None or old[0] != new[0]:
        return False
    if (base.asynchronous is None) != (extra.asynchronous is None):
        return False
    old_decorators = [d for d in base.decorators if d is not old[1]]
    new_decorators = [d for d in extra.decorators if d is not new[1]]
    return len(old_decorators) == len(new_decorators) and all(
        before.decorator.deep_equals(after.decorator) for before, after in zip(old_decorators, new_decorators)
    )


class _Merger:
    """Enrich frozen declarations and track the names referenced by the added typing."""

    def __init__(self, base: Sequence[_Statement], extra: Sequence[_Statement], parent: _UsedNames | None = None) -> None:
        """Set up name collection and find helpers that depend on unavailable bindings."""
        forms = _annotation_forms(extra)
        conflicts = _binding_conflicts(base, extra)
        if parent is not None:
            forms = parent.forms | forms
            conflicts.update(parent.conflicts)
        self.references = _UsedNames(forms)
        frozen = _declarations(base)
        dependencies: dict[str, set[str]] = {}
        frozen_imports = list(_guarded_imports(base))
        for name, identity, guard in _guarded_imports(extra):
            if guard and not any(
                binding == name and existing == identity and _guard_covers(path, guard) for binding, existing, path in frozen_imports
            ):
                names = dependencies.setdefault(name, set())
                for test in _guard_tests(guard):
                    names.update(self.references.dependencies(test))
        for name, group, guard in _declaration_groups(extra):
            if any(_guard_covers(path, guard) for _, path in frozen.get(name, ())):
                continue
            names = dependencies.setdefault(name, set())
            for node in (*group, *_guard_tests(guard)):
                names.update(self.references.dependencies(node))
        while blocked := {name for name, names in dependencies.items() if name not in conflicts and names & conflicts}:
            conflicts.update(blocked)
        self.references.conflicts = conflicts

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
            if self.references.has_conflict(extra.params):
                params = base.params
            else:
                params = extra.params
                params.visit(self.references)
        else:
            params = _enrich_params(base.params, extra.params, self.references)
        returns = base.returns
        if (
            _is_typed(extra.returns)
            and not _is_typed(returns)
            and not _is_placeholder(extra)
            and not self.references.has_conflict(extra.returns)
        ):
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
        if all(isinstance(s, cst.FunctionDef) for s in [*base, *extra]):
            old_accessors = {accessor[0]: s for s in base if isinstance(s, cst.FunctionDef) and (accessor := _property_accessor(s))}
            new_accessors = {accessor[0]: s for s in extra if isinstance(s, cst.FunctionDef) and (accessor := _property_accessor(s))}
            if old_accessors and new_accessors:
                result = []
                for statement in base:
                    old_function = cst.ensure_type(statement, cst.FunctionDef)
                    accessor = _property_accessor(old_function)
                    match = new_accessors.get(accessor[0]) if accessor is not None else None
                    result.append(
                        self.function(old_function, match)
                        if match is not None and _matching_property_accessor(old_function, match)
                        else statement
                    )
                return result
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
                    fragment = new if old.value is None else new.annotation
                    if not self.references.has_conflict(fragment):
                        fragment.visit(self.references)
                        value = old.value if old.value is not None else new.value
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
            and not any(self.references.has_conflict(statement) for statement in after)
        ):
            for statement in after:
                statement.visit(self.references)
            return extra
        return base

    def _merge_suite(self, base: cst.BaseSuite, extra: cst.BaseSuite, *, has_bases: bool) -> cst.BaseSuite:
        """Merge corresponding guarded suites without changing the frozen suite shape."""
        base_body = _suite_body(base)
        merged = self.body(base_body, _suite_body(extra), has_bases=has_bases)
        if len(merged) == len(base_body) and all(old is new for old, new in zip(base_body, merged)):
            return base
        if isinstance(base, cst.SimpleStatementSuite) and all(isinstance(s, cst.SimpleStatementLine) for s in merged):
            return base.with_changes(body=[small for line in merged for small in cst.ensure_type(line, cst.SimpleStatementLine).body])
        block = base if isinstance(base, cst.IndentedBlock) else cst.IndentedBlock(body=[])
        return block.with_changes(body=merged)

    def _merge_if(self, base: cst.If, extra: cst.If, *, has_bases: bool) -> cst.If:
        """Merge matching conditional declarations while retaining their frozen guards."""
        body = self._merge_suite(base.body, extra.body, has_bases=has_bases)
        alternative = base.orelse
        if isinstance(base.orelse, cst.If) and isinstance(extra.orelse, cst.If):
            if base.orelse.test.deep_equals(extra.orelse.test) and not self.references.has_conflict(extra.orelse.test):
                alternative = self._merge_if(base.orelse, extra.orelse, has_bases=has_bases)
        elif isinstance(base.orelse, cst.Else) and isinstance(extra.orelse, cst.Else):
            merged_else = self._merge_suite(base.orelse.body, extra.orelse.body, has_bases=has_bases)
            alternative = base.orelse.with_changes(body=merged_else)
        return base.with_changes(body=body, orelse=alternative)

    def _with_guarded_variants(self, base: list[_Statement], variants: Sequence[tuple[list[_Statement], _Guard]]) -> list[_Statement]:
        """Use compatible guarded variants without redefining the frozen binding in their branches."""
        result: list[_Statement] = base
        for group, guard in variants:
            test = _guard_test(guard)
            if self.references.has_conflict(test):
                continue
            merged = self.group(base, group)
            if len(merged) == len(base) and all(old is new for old, new in zip(base, merged)):
                continue
            test.visit(self.references)
            result = [cst.If(test, cst.IndentedBlock(merged), cst.Else(cst.IndentedBlock(result)))]
        return result

    def _merge_guarded_suite(self, suite: cst.BaseSuite, extra_groups: dict[str, list[_Statement]], *, has_bases: bool) -> cst.BaseSuite:
        """Enrich declarations inside a frozen guard without lifting them out of it."""
        body = _suite_body(suite)
        groups = _by_name(body)
        result: list[_Statement] = []
        done: set[str] = set()
        for statement in body:
            name = _name_of(statement)
            if name in extra_groups:
                if name not in done:
                    done.add(name)
                    result.extend(self.group(groups[name], extra_groups[name]))
            elif isinstance(statement, cst.If):
                result.append(self._merge_guarded_if(statement, extra_groups, has_bases=has_bases))
            else:
                result.append(statement)
        if len(result) == len(body) and all(old is new for old, new in zip(body, result)):
            return suite
        if isinstance(suite, cst.SimpleStatementSuite) and all(isinstance(statement, cst.SimpleStatementLine) for statement in result):
            return suite.with_changes(body=[small for line in result for small in cst.ensure_type(line, cst.SimpleStatementLine).body])
        block = suite if isinstance(suite, cst.IndentedBlock) else cst.IndentedBlock(body=[])
        return block.with_changes(body=result)

    def _merge_guarded_if(self, statement: cst.If, extra_groups: dict[str, list[_Statement]], *, has_bases: bool) -> cst.If:
        body = self._merge_guarded_suite(statement.body, extra_groups, has_bases=has_bases)
        alternative = statement.orelse
        if isinstance(alternative, cst.If):
            alternative = self._merge_guarded_if(alternative, extra_groups, has_bases=has_bases)
        elif isinstance(alternative, cst.Else):
            alternative = alternative.with_changes(body=self._merge_guarded_suite(alternative.body, extra_groups, has_bases=has_bases))
        if body is statement.body and alternative is statement.orelse:
            return statement
        return statement.with_changes(body=body, orelse=alternative)

    def body(self, base: Sequence[_Statement], extra: Sequence[_Statement], *, has_bases: bool = False) -> list[_Statement]:
        """Merge matching declarations, then append missing ones.

        Respect existing import bindings and skip placeholder methods that would
        hide inherited signatures or stand in for a constructor.
        """
        base_groups = _by_name(base)
        extra_groups = _by_name(extra)
        guarded_variants = _declarations(extra)
        imported = _imported_names(base)
        guarded_names = {name for name, _, guard in _declaration_groups(base) if guard}

        result: list[_Statement] = []
        done: set[str] = set()
        matched_conditionals: set[int] = set()
        for statement in base:
            name = _name_of(statement)
            if isinstance(statement, cst.If):
                match_index = next(
                    (
                        index
                        for index, candidate in enumerate(extra)
                        if index not in matched_conditionals
                        and isinstance(candidate, cst.If)
                        and statement.test.deep_equals(candidate.test)
                        and not self.references.has_conflict(candidate.test)
                    ),
                    None,
                )
                if match_index is None:
                    result.append(statement)
                else:
                    matched_conditionals.add(match_index)
                    result.append(self._merge_if(statement, cst.ensure_type(extra[match_index], cst.If), has_bases=has_bases))
            elif name is None or (name not in extra_groups and not any(guard for _, guard in guarded_variants.get(name, ()))):
                result.append(statement)
            elif name not in done:
                done.add(name)
                group = self.group(base_groups[name], extra_groups[name]) if name in extra_groups else base_groups[name]
                variants = [(other, guard) for other, guard in guarded_variants.get(name, ()) if guard]
                result.extend(self._with_guarded_variants(group, variants))

        for name, group in extra_groups.items():
            if name in base_groups or name in imported or name in guarded_names:
                continue
            if not self.can_add_group(name, group, has_bases=has_bases):
                continue
            result.extend(group)
            for statement in group:
                statement.visit(self.references)
        return [
            self._merge_guarded_if(statement, extra_groups, has_bases=has_bases) if isinstance(statement, cst.If) else statement
            for statement in result
        ]

    def can_add_group(self, name: str, group: list[_Statement], *, has_bases: bool) -> bool:
        """Skip missing groups with unresolved bindings or untyped inherited signatures."""
        return not any(
            self.references.has_conflict(statement)
            or (isinstance(statement, cst.FunctionDef) and (has_bases or name == "__init__") and _is_placeholder(statement))
            for statement in group
        )

    def klass(self, base: cst.ClassDef, extra: cst.ClassDef) -> cst.ClassDef:
        """Merge class members and add typing bases only if no base or metaclass is declared."""
        bases = base.bases
        if not bases and not base.keywords:
            bases = [arg for arg in extra.bases if not self.references.has_conflict(arg)]
            for arg in bases:
                arg.visit(self.references)
        base_body = _suite_body(base.body)
        extra_body = _suite_body(extra.body)
        nested = _Merger(base_body, extra_body, self.references)
        merged = nested.body(base_body, extra_body, has_bases=bool(bases))
        selected = nested.select_dependencies(merged, extra_body, has_bases=bool(bases))
        _insert_dependencies(merged, selected, position=len(merged))
        self.references.names.update(nested.references.names)
        if len(merged) == len(base_body) and all(a is b for a, b in zip(merged, base_body)):
            return base if bases is base.bases else base.with_changes(bases=bases)
        block = base.body if isinstance(base.body, cst.IndentedBlock) else cst.IndentedBlock(body=[])
        return base.with_changes(bases=bases, body=block.with_changes(body=merged))

    def select_dependencies(self, base: Sequence[_Statement], extra: Sequence[_Statement], *, has_bases: bool = False) -> list[_Statement]:
        """Select imports and guarded declarations together until no new names are needed."""
        base_imports = list(_guarded_imports(base))
        base_declarations = _declarations(base)
        while True:
            needed = self.references.names.copy()
            selected = _select_imports(extra, needed, base_imports, base_declarations, self, has_bases=has_bases)
            _visit_guarded_declarations(selected, self.references)
            if self.references.names == needed:
                return selected


def _import_position(body: Sequence[cst.CSTNode]) -> int:
    """Index after the module docstring and any `__future__` imports."""
    position = 0
    for index, statement in enumerate(body):
        if m.matches(statement, m.SimpleStatementLine(body=[m.Expr(value=m.SimpleString() | m.ConcatenatedString())])) and index == 0:
            position = 1
        elif m.matches(statement, m.SimpleStatementLine(body=[m.ImportFrom(module=m.Name("__future__"))])):
            position = index + 1
    return position


def _insert_dependencies(body: list[_Statement], selected: list[_Statement], *, position: int) -> None:
    """Insert copied imports before guards that may use them, leaving guarded dependencies intact."""
    first_guard = next((index for index, statement in enumerate(body) if isinstance(statement, cst.If)), position)
    imports_at = min(first_guard, position)
    body[position:position] = [statement for statement in selected if isinstance(statement, cst.If)]
    body[imports_at:imports_at] = [statement for statement in selected if not isinstance(statement, cst.If)]


def _select_suite(
    suite: cst.BaseSuite,
    needed: set[str],
    base_imports: Sequence[tuple[str, tuple[str, ...], _Guard]],
    base_declarations: _Declarations,
    merger: _Merger,
    guard: _Guard,
    *,
    has_bases: bool,
) -> cst.BaseSuite | None:
    """Filter a guarded suite to needed imports and eligible declarations."""
    body = _select_imports(
        _suite_body(suite),
        needed,
        base_imports,
        base_declarations,
        merger,
        guard,
        has_bases=has_bases,
    )
    if not body:
        return None
    if isinstance(suite, cst.SimpleStatementSuite):
        return suite.with_changes(body=cst.ensure_type(body[0], cst.SimpleStatementLine).body)
    return cst.ensure_type(suite, cst.IndentedBlock).with_changes(body=body)


def _select_if(
    node: cst.If,
    needed: set[str],
    base_imports: Sequence[tuple[str, tuple[str, ...], _Guard]],
    base_declarations: _Declarations,
    merger: _Merger,
    guard: _Guard,
    *,
    has_bases: bool,
) -> cst.If | None:
    """Keep needed imports and declarations under their original guards and branches."""
    if merger.references.has_conflict(node.test):
        return None
    condition = cst.Module([]).code_for_node(node.test)
    body = _select_suite(
        node.body,
        needed,
        base_imports,
        base_declarations,
        merger,
        (*guard, (condition, True)),
        has_bases=has_bases,
    )
    alternative = node.orelse
    if isinstance(alternative, cst.If):
        alternative = _select_if(
            alternative,
            needed,
            base_imports,
            base_declarations,
            merger,
            (*guard, (condition, False)),
            has_bases=has_bases,
        )
    elif alternative is not None:
        other_body = _select_suite(
            alternative.body,
            needed,
            base_imports,
            base_declarations,
            merger,
            (*guard, (condition, False)),
            has_bases=has_bases,
        )
        alternative = alternative.with_changes(body=other_body) if other_body is not None else None
    if body is None and alternative is None:
        return None
    # Keep the original condition even when only the else branch imports a needed name.
    return node.with_changes(body=body or cst.IndentedBlock(body=[cst.SimpleStatementLine(body=[cst.Pass()])]), orelse=alternative)


def _select_imports(
    statements: Sequence[_Statement],
    needed: set[str],
    base_imports: Sequence[tuple[str, tuple[str, ...], _Guard]],
    base_declarations: _Declarations,
    merger: _Merger,
    guard: _Guard = (),
    *,
    has_bases: bool,
) -> list[_Statement]:
    """Copy needed imports and guarded declarations without changing their conditions."""
    selected: list[_Statement] = []
    groups = _by_name(statements) if guard else {}
    done: set[str] = set()
    for statement in statements:
        if isinstance(statement, cst.If):
            if selected_guard := _select_if(
                statement,
                needed,
                base_imports,
                base_declarations,
                merger,
                guard,
                has_bases=has_bases,
            ):
                selected.append(selected_guard)
        elif isinstance(statement, cst.SimpleStatementLine):
            imports: list[_Import] = []
            for small in statement.body:
                if not isinstance(small, (cst.Import, cst.ImportFrom)) or isinstance(small.names, cst.ImportStar):
                    continue
                if isinstance(small, cst.ImportFrom) and isinstance(small.module, cst.Name) and small.module.value == "__future__":
                    continue
                aliases = [
                    alias
                    for alias in small.names
                    if _import_binding(alias) in needed
                    and _import_binding(alias) not in merger.references.conflicts
                    and not any(
                        binding == _import_binding(alias)
                        and identity == _import_identity(small, alias)
                        and _guard_covers(existing_guard, guard)
                        for binding, identity, existing_guard in base_imports
                    )
                ]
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
        name = _name_of(statement)
        if name in groups and name not in done:
            done.add(name)
            group = groups[name]
            if (
                not any(_guards_overlap(path, guard) for _, path in base_declarations.get(name, ()))
                and not any(binding == name and _guards_overlap(path, guard) for binding, _, path in base_imports)
                and merger.can_add_group(name, group, has_bases=has_bases)
            ):
                selected.extend(group)
    return selected


def _visit_guarded_declarations(statements: Sequence[_Statement], references: _UsedNames) -> None:
    """Collect references only from selected declarations, not from copied import paths."""
    for statement in statements:
        if isinstance(statement, cst.If):
            statement.test.visit(references)
            _visit_guarded_declarations(_suite_body(statement.body), references)
            if isinstance(statement.orelse, cst.If):
                _visit_guarded_declarations([statement.orelse], references)
            elif statement.orelse is not None:
                _visit_guarded_declarations(_suite_body(statement.orelse.body), references)
        elif _name_of(statement) is not None:
            statement.visit(references)


def merge_sources(base_source: str, extra_source: str) -> str:
    """Enrich the frozen stub with declarations from the extra stub.

    Carry over explicit re-exports and imports needed by copied declarations or
    by conditions that guard those imports.
    """
    extra = cst.parse_module(extra_source)
    base = _upgrade_reexports(cst.parse_module(base_source), extra)
    merger = _Merger(base.body, extra.body)
    body = merger.body(base.body, extra.body)

    for node in _imports(extra.body):
        if not isinstance(node.names, cst.ImportStar):
            for alias in node.names:
                if alias.evaluated_alias == alias.evaluated_name and _import_binding(alias) not in merger.references.conflicts:
                    merger.references.names.add(alias.evaluated_name)

    imports = merger.select_dependencies(body, extra.body)

    position = next((i + 1 for i in range(len(body) - 1, -1, -1) if any(_imports([body[i]]))), _import_position(body))
    _insert_dependencies(body, imports, position=position)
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
