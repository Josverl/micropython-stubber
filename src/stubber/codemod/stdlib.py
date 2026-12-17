"""Pure, structural transformations used by the MicroPython stdlib builder.

The builder starts from CPython typeshed, enriches it with MicroPython docstubs,
then uses these transforms to hide unsupported APIs and restore MicroPython
contracts that enrichment alone cannot express. This is not another merge
engine: file selection, optional-module policy, enrichment and formatting remain
the caller's responsibility.

Public transforms accept source text and return source text without file I/O.
They select declarations by syntax and scope so matching words in docstrings,
comments or nested classes are not accidentally rewritten. Required targets
must be unambiguous; compatibility patches recognize already-applied changes or
reject conflicting declarations rather than overwriting them silently.

The ignore rules deliberately reproduce the builder's existing suppressions,
including their physical-line scope. Moving an ignore from a parameter to the
function header can change type-checker behavior even when the parsed API is
identical. Position metadata is therefore used only to place comments after
structural target selection, not as a substitute for parsing Python.
"""

from __future__ import annotations

from collections.abc import Sequence, Set
from typing import TypeVar, Union

import libcst as cst
from libcst.helpers import get_full_name_for_node
from libcst.metadata import CodeRange, MetadataWrapper, PositionProvider

from stubber.codemod.merge_docstub import is_mp_available_decorator


class StdlibTransformError(ValueError):
    """A selected stdlib module does not have the expected structural target."""


_Node = TypeVar("_Node")
_EMPTY_NAMES: Set[str] = frozenset()
_Statement = Union[cst.SimpleStatementLine, cst.BaseCompoundStatement]


def _name(node: cst.CSTNode | None) -> str | None:
    return get_full_name_for_node(node) if node is not None else None


def _unique(nodes: Sequence[_Node], description: str) -> _Node:
    """Reject missing or ambiguous patch anchors instead of guessing a target."""
    if len(nodes) != 1:
        raise StdlibTransformError(f"Expected exactly one {description}; found {len(nodes)}")
    return nodes[0]


def _replace(module: cst.Module, old: cst.CSTNode, new: cst.CSTNode) -> cst.Module:
    result = module.deep_replace(old, new)
    assert isinstance(result, cst.Module)
    return result


def _same_optional(left: cst.CSTNode | None, right: cst.CSTNode | None) -> bool:
    """Compare optional annotations without conflating absence with a CST node."""
    return left is right if left is None or right is None else left.deep_equals(right)


def _bindings(target: cst.CSTNode) -> set[str]:
    """Find names bound by a target, excluding attribute/subscript mutations."""
    if isinstance(target, cst.Name):
        return {target.value}
    if isinstance(target, (cst.Tuple, cst.List)):
        return set().union(*(_bindings(element.value) for element in target.elements if element is not None))
    if isinstance(target, cst.StarredElement):
        return _bindings(target.value)
    return set()


def _assigned(node: cst.CSTNode) -> set[str]:
    """Collect all bindings of an assignment, including chained assignments."""
    if isinstance(node, cst.Assign):
        return set().union(*(_bindings(target.target) for target in node.targets))
    if isinstance(node, cst.AnnAssign):
        return _bindings(node.target)
    return set()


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


def _platform_test(test: cst.BaseExpression) -> bool:
    """Recognize platform-only comparisons, including boolean combinations.

    Availability on MicroPython can override a host-platform restriction, but
    not a Python-version or feature restriction. Every boolean operand must
    therefore be a supported platform test before promotion is allowed.
    """
    if isinstance(test, cst.UnaryOperation) and isinstance(test.operator, cst.Not):
        return _platform_test(test.expression)
    if isinstance(test, cst.BooleanOperation):
        return _platform_test(test.left) and _platform_test(test.right)
    if not isinstance(test, cst.Comparison):
        return False
    operands = [test.left, *(part.comparator for part in test.comparisons)]
    return any(_name(part) == "sys.platform" for part in operands) and all(
        _name(part) == "sys.platform" or isinstance(part, (cst.SimpleString, cst.Tuple, cst.List)) for part in operands
    )


def promote_platform_functions(source: str) -> str:
    """Lift only availability-marked functions from direct platform guards.

    Unmarked statements and the complete else/elif chain remain guarded. An
    emptied branch with an else is kept as ``pass``, rather than detaching else.
    Version/feature tests, including mixed platform/version tests, stay intact.

    Only the direct ``if`` body is considered; nested guards and the alternative
    branches are not recursively promoted. Marked functions retain their order
    and decorators and are placed after the remaining conditional.
    """
    module = cst.parse_module(source)
    body: list[cst.BaseStatement] = []
    for statement in module.body:
        if not isinstance(statement, cst.If) or not _platform_test(statement.test) or not isinstance(statement.body, cst.IndentedBlock):
            body.append(statement)
            continue
        promoted = [
            node
            for node in statement.body.body
            if isinstance(node, cst.FunctionDef) and any(is_mp_available_decorator(dec) for dec in node.decorators)
        ]
        if not promoted:
            body.append(statement)
            continue
        remaining = [node for node in statement.body.body if node not in promoted]
        if remaining or statement.orelse is not None:
            suite = statement.body.with_changes(body=remaining or [cst.SimpleStatementLine([cst.Pass()])])
            body.append(statement.with_changes(body=suite))
        else:
            # Removing the entire guard would otherwise discard its leading comments.
            promoted[0] = promoted[0].with_changes(leading_lines=[*statement.leading_lines, *promoted[0].leading_lines])
        body.extend(promoted)
    return module.with_changes(body=body).code


def _subscript(node: cst.CSTNode, name: str, args: tuple[str, ...] | None = None) -> bool:
    """Match a generic annotation by base name and optional exact arguments."""
    if not isinstance(node, cst.Subscript) or _name(node.value) != name:
        return False
    if args is None:
        return True
    return tuple(_name(element.slice.value) if isinstance(element.slice, cst.Index) else None for element in node.slice) == args


def _annotation_starts(node: cst.BaseExpression, name: str) -> bool:
    """Match the leading union member used by the legacy ``: Context`` rule."""
    while isinstance(node, cst.BinaryOperation) and isinstance(node.operator, cst.BitOr):
        node = node.left
    return _name(node) == name


def _builtin_default(annotation: cst.BaseExpression, default: cst.BaseExpression | None) -> bool:
    """Select annotation/default pairs covered by the old builtins ignore rules.

    MicroPython enrichment can introduce literal defaults that disagree with
    inherited typeshed signatures. Keep this compatibility list narrow rather
    than suppressing every annotated default in the module.
    """
    if default is None:
        return False
    if _name(annotation) == "int" and (
        isinstance(default, cst.Integer)
        and default.evaluated_value == 0
        or isinstance(default, cst.UnaryOperation)
        and isinstance(default.operator, cst.Minus)
        and isinstance(default.expression, cst.Integer)
        and default.expression.evaluated_value == 1
    ):
        return True
    if _name(annotation) == "bool" and _name(default) in {"True", "False"}:
        return True
    if isinstance(annotation, cst.BinaryOperation) and isinstance(annotation.operator, cst.BitOr):
        if _name(annotation.right) == "None" and _name(default) == "None":
            return True
    if isinstance(default, cst.SimpleString):
        if isinstance(default.evaluated_value, str):
            return _name(annotation) == "str" or (
                isinstance(annotation, cst.BinaryOperation) and _name(annotation.left) == "str" and _name(annotation.right) == "None"
            )
        return _name(annotation) == "bytes" or (isinstance(annotation, cst.BinaryOperation) and _name(annotation.right) == "bytearray")
    return False


def _ignored(whitespace: cst.TrailingWhitespace) -> cst.TrailingWhitespace:
    """Append the legacy broad ignore while retaining an existing comment.

    An existing code-specific ignore is not equivalent to a broad one. Preserve
    it and append the broad suppression, but do not append it again on reruns.
    """
    old = whitespace.comment.value if whitespace.comment is not None else ""
    if old.rstrip().endswith("# type: ignore"):
        return whitespace
    comment = f"{old}  # type: ignore" if old else "# type: ignore"
    return whitespace.with_changes(whitespace=cst.SimpleWhitespace("  "), comment=cst.Comment(comment))


class _IgnoreTargets(cst.CSTVisitor):
    """Select legacy suppression targets structurally and record their lines.

    Rules are module-specific: similarly named annotations in another module
    must not acquire suppressions. The separate transformer can then update the
    appropriate CST whitespace even inside a multiline signature.
    """

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, module: str) -> None:
        self.module = module
        self.lines: set[int] = set()
        self.context = module in {
            "asyncio/taskgroups",
            "asyncio/base_events",
            "asyncio/base_futures",
            "asyncio/events",
            "asyncio/runners",
        }

    def _line(self, node: cst.CSTNode) -> int:
        position = self.get_metadata(PositionProvider, node)
        assert isinstance(position, CodeRange)
        return position.start.line

    def _default(self, annotation: cst.BaseExpression, default: cst.BaseExpression | None) -> None:
        """Ignore only defaults whose matching annotation suffix shares a line."""
        if self.module != "builtins" or default is None or not _builtin_default(annotation, default):
            return
        suffix = annotation.right if isinstance(annotation, cst.BinaryOperation) else annotation
        if self._line(suffix) == self._line(default):
            self.lines.add(self._line(default))

    def visit_Param(self, node: cst.Param) -> None:
        if node.annotation is None:
            return
        annotation = node.annotation.annotation
        self._default(annotation, node.default)
        if self.context and _annotation_starts(annotation, "Context"):
            self.lines.add(self._line(annotation))
        if (
            self.module == "collections"
            and _name(annotation) in {"_T", "_KT", "_VT"}
            and node.default is None
            and isinstance(node.comma, cst.Comma)
        ):
            # The legacy collections rule selected a bare TypeVar followed by a comma.
            if self._line(annotation) == self._line(node.comma):
                self.lines.add(self._line(annotation))

    def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
        annotation = node.annotation.annotation
        self._default(annotation, node.value)
        if self.context and _annotation_starts(annotation, "Context"):
            self.lines.add(self._line(annotation))

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        if self.module == "collections" and node.returns is not None and _name(node.returns.annotation) in {"_T", "_KT", "_VT"}:
            self.lines.add(self._line(node.returns.annotation))

    def visit_Subscript(self, node: cst.Subscript) -> None:
        """Select known generic mismatches without broadening multiline ignores."""
        if self.module == "collections" and _name(node.value) == "OrderedDict":
            self.lines.add(self._line(node.value))
            return
        selected = self.module == "_typeshed" and _subscript(node, "Field", ("Any",))
        if self.module == "collections":
            selected = (
                _subscript(node, "deque", ("_T",))
                or _subscript(node, "Iterator", ("_T",))
                or _subscript(node, "Iterator", ("_KT",))
                or tuple(_name(element.slice.value) if isinstance(element.slice, cst.Index) else None for element in node.slice)
                == ("_KT", "_VT")
            )
        position = self.get_metadata(PositionProvider, node)
        assert isinstance(position, CodeRange)
        if selected and position.start.line == position.end.line:
            self.lines.add(position.start.line)

    def visit_ClassDef(self, node: cst.ClassDef) -> None:
        if self.module == "collections" and (node.name.value, tuple(_name(base.value) for base in node.bases)) in {
            ("deque", ("stdlib_deque",)),
            ("OrderedDict", ("stdlib_OrderedDict",)),
        }:
            self.lines.add(self._line(node.name))

    def visit_Assign(self, node: cst.Assign) -> None:
        if self.module == "os" and _assigned(node) == {"path"} and _name(node.value) == "_path":
            self.lines.add(self._line(node))

    def visit_ImportFrom(self, node: cst.ImportFrom) -> None:
        if node.relative:
            return
        if self.context and _name(node.module) == "contextvars" and not isinstance(node.names, cst.ImportStar):
            if any(_name(alias.name) == "Context" for alias in node.names):
                self.lines.add(self._line(node))
        if self.module == "io" and _name(node.module) == "io" and isinstance(node.names, cst.ImportStar):
            self.lines.add(self._line(node))


class _IgnoreTransformer(cst.CSTTransformer):
    """Attach comments to selected line endings, not whole function bodies."""

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, lines: Set[int]) -> None:
        self.lines = lines

    def leave_TrailingWhitespace(
        self, original_node: cst.TrailingWhitespace, updated_node: cst.TrailingWhitespace
    ) -> cst.TrailingWhitespace:
        position = self.get_metadata(PositionProvider, original_node)
        assert isinstance(position, CodeRange)
        if position.start.line in self.lines:
            return _ignored(updated_node)
        return updated_node


def add_type_ignores(source: str, module: str) -> str:
    """Reproduce selected suppressions for a slash-separated module name.

    For example, ``asyncio/events`` enables its Context rules. Selection and
    insertion use the same metadata-wrapped tree so positions refer to the
    original source, including parameter-local line endings.
    """
    wrapper = MetadataWrapper(cst.parse_module(source))
    targets = _IgnoreTargets(module)
    wrapper.visit(targets)
    return wrapper.visit(_IgnoreTransformer(targets.lines)).code


def suppress_unsupported(source: str, module: str) -> str:
    """Remove CPython-only APIs that must not leak into MicroPython completion.

    Suppress the asyncio subprocess star import, the os.path helper import and
    os._exit. Preserve unrelated aliases in grouped imports. Do not descend into
    classes or function bodies, where the same names may mean something else.
    """

    class Suppress(cst.CSTTransformer):
        def visit_ClassDef(self, node: cst.ClassDef) -> bool:
            return False

        def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
            return False

        def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef | cst.RemovalSentinel:
            if module == "os" and updated_node.name.value == "_exit":
                return cst.RemoveFromParent()
            return updated_node

        def leave_ImportFrom(self, original_node: cst.ImportFrom, updated_node: cst.ImportFrom) -> cst.ImportFrom | cst.RemovalSentinel:
            if module == "asyncio" and len(updated_node.relative) == 1 and _name(updated_node.module) == "subprocess":
                if isinstance(updated_node.names, cst.ImportStar):
                    return cst.RemoveFromParent()
            if module == "os" and len(updated_node.relative) == 1 and updated_node.module is None:
                if not isinstance(updated_node.names, cst.ImportStar):
                    aliases = [
                        alias
                        for alias in updated_node.names
                        if not (_name(alias.name) == "path" and alias.asname is not None and _name(alias.asname.name) == "_path")
                    ]
                    return _import_aliases(updated_node, aliases)
            return updated_node

    return cst.parse_module(source).visit(Suppress()).code


def _import_aliases(node: cst.ImportFrom, aliases: Sequence[cst.ImportAlias]) -> cst.ImportFrom | cst.RemovalSentinel:
    """Keep an edited import syntactically valid, or remove it when empty."""
    if not aliases:
        return cst.RemoveFromParent()
    if node.lpar is None:
        # A trailing comma is valid in a parenthesized import, but not a bare one.
        aliases = [*aliases[:-1], aliases[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)]
    return node.with_changes(names=aliases)


def _module_classes(module: cst.Module, name: str) -> list[cst.ClassDef]:
    """Find direct class anchors without accidentally selecting nested classes."""
    return [node for node in module.body if isinstance(node, cst.ClassDef) and node.name.value == name]


def _class_body(node: cst.ClassDef) -> list[cst.BaseStatement]:
    """Require the block-shaped class body expected by member insertion."""
    if not isinstance(node.body, cst.IndentedBlock):
        raise StdlibTransformError(f"Class {node.name.value} requires an indented body")
    return list(node.body.body)


def patch_ssl(source: str) -> str:
    """Adapt typeshed SSL visibility to the existing MicroPython build contract.

    Rename the unsupported factory so completion no longer advertises it.
    Replace exact ``sys.version_info < (3, 12)`` guards outside class/function
    bodies with True. This intentionally covers every such guard, not just
    wrap_socket's: narrowing the old builder rule changes the generated API.
    Recognize the renamed factory on reruns and leave string literals untouched.
    """

    class SSL(cst.CSTTransformer):
        renamed: int = 0
        guards: int = 0
        already_patched: bool = False

        def visit_ClassDef(self, node: cst.ClassDef) -> bool:
            return False

        def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
            return False

        def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
            if updated_node.name.value in {"create_default_context", "__mpy_has_no_create_default_context"}:
                self.renamed += 1
                self.already_patched = self.already_patched or updated_node.name.value == "__mpy_has_no_create_default_context"
                return updated_node.with_changes(name=cst.Name("__mpy_has_no_create_default_context"))
            return updated_node

        def leave_If(self, original_node: cst.If, updated_node: cst.If) -> cst.If:
            test = updated_node.test
            matches = (
                isinstance(test, cst.Comparison)
                and _name(test.left) == "sys.version_info"
                and len(test.comparisons) == 1
                and isinstance(test.comparisons[0].operator, cst.LessThan)
                and isinstance(test.comparisons[0].comparator, cst.Tuple)
                and len(test.comparisons[0].comparator.elements) == 2
                and tuple(
                    element.value.evaluated_value
                    for element in test.comparisons[0].comparator.elements
                    if element is not None and isinstance(element.value, cst.Integer)
                )
                == (3, 12)
            )
            if matches:
                self.guards += 1
                return updated_node.with_changes(test=cst.Name("True"))
            return updated_node

    transform = SSL()
    result = cst.parse_module(source).visit(transform)
    if not transform.renamed:
        raise StdlibTransformError("ssl: missing create_default_context function")
    if not transform.guards and not transform.already_patched:
        raise StdlibTransformError("ssl: missing pre-3.12 module version guards")
    return result.code


def patch_sys_implementation(source: str) -> str:
    """Replace typeshed's implementation record with MicroPython's attributes.

    MicroPython's version tuple and private firmware/build fields differ from
    CPython's record. Keep __getattr__ because implementations may expose further
    non-standard attributes. Replace only the body of the unique direct class;
    surrounding imports and the module's implementation binding stay intact.
    """
    module = cst.parse_module(source)
    target = _unique(_module_classes(module, "_implementation"), "sys._implementation class")
    replacement = cst.parse_statement(
        "class _implementation:\n"
        "    name: str\n"
        "    version: tuple[int, int, int, str]\n"
        "    _machine: str\n"
        "    _mpy: int\n"
        "    _build: str\n"
        "    _thread: str\n"
        "    hexversion: int\n"
        "    cache_tag: str\n"
        "    # Define __getattr__, as the documentation states:\n"
        "    # > sys.implementation may contain additional attributes specific to the Python implementation.\n"
        "    # > These non-standard attributes must start with an underscore, and are not described here.\n"
        "    def __getattr__(self, name: str) -> Any: ...\n"
    )
    assert isinstance(replacement, cst.ClassDef)
    return _replace(module, target, target.with_changes(body=replacement.body)).code


def _declarations(source: str) -> Sequence[_Statement]:
    """Select complete builtin overlays between reference comment markers.

    Imports outside the markers are dependencies of the reference module, not
    declarations to inject into builtins. Callers may instead supply an already
    selected source fragment with neither marker. Reject partial/reversed marker
    pairs and markers inside declarations instead of slicing invalid Python.
    """
    wrapper = MetadataWrapper(cst.parse_module(source))
    positions = wrapper.resolve(PositionProvider)
    starts: list[int] = []
    ends: list[int] = []

    class Markers(cst.CSTVisitor):
        def visit_Comment(self, node: cst.Comment) -> None:
            if node.value == "# BEGIN: BUILTINS":
                starts.append(positions[node].start.line)
            elif node.value == "# END: BUILTINS":
                ends.append(positions[node].start.line)

    wrapper.module.visit(Markers())
    if not starts and not ends:
        return wrapper.module.body
    start = _unique(starts, "BEGIN: BUILTINS marker")
    end = _unique(ends, "END: BUILTINS marker")
    if start >= end:
        raise StdlibTransformError("BUILTINS markers are reversed")
    selected: list[_Statement] = []
    for node in wrapper.module.body:
        position = positions[node]
        if position.start.line <= start <= position.end.line or position.start.line <= end <= position.end.line:
            raise StdlibTransformError("BUILTINS markers must enclose complete module declarations")
        if start < position.start.line and position.end.line < end:
            lines = tuple(line for line in node.leading_lines if start < positions[line].start.line < end)
            selected.append(node.with_changes(leading_lines=lines))
    if not selected:
        return []
    # Header comments belong to Module rather than its first statement.
    first = selected[0]
    header = [line for line in wrapper.module.header if start < positions[line].start.line < end]
    selected[0] = first.with_changes(leading_lines=[*header, *first.leading_lines])
    return selected


def _declaration_names(node: cst.BaseStatement) -> set[str]:
    """Identify overlay declarations so existing public names can be checked."""
    if isinstance(node, (cst.ClassDef, cst.FunctionDef)):
        return {node.name.value}
    if isinstance(node, cst.SimpleStatementLine):
        return set().union(*(_assigned(small) for small in node.body))
    return set()


def patch_builtins(source: str, declarations_source: str) -> str:
    """Expose compiler-provided builtins and MicroPython's bytes.format method.

    Read overlay declarations from a marked reference module or a preselected
    source fragment. Insert missing names before object, in source order; never
    overwrite a conflicting declaration with the same name. The bytes method
    is added independently because it belongs inside an existing typeshed class.
    Already-present declarations and method signatures are checked on reruns.
    """
    module = cst.parse_module(source)
    object_class = _unique(_module_classes(module, "object"), "builtins.object class")
    bytes_class = _unique(_module_classes(module, "bytes"), "builtins.bytes class")
    declarations = _declarations(declarations_source)
    body: list[cst.BaseStatement] = list(module.body)
    missing: list[cst.BaseStatement] = []
    for declaration in declarations:
        names = _declaration_names(declaration)
        if not names:
            raise StdlibTransformError("BUILTINS block must contain named declarations")
        existing = [node for node in body if names & _declaration_names(node)]
        if existing:
            target = _unique(existing, f"builtins declaration {', '.join(sorted(names))}")
            assert isinstance(target, (cst.SimpleStatementLine, cst.BaseCompoundStatement))
            # Ignore ordinary comment/layout changes, but never silently overwrite
            # a conflicting public declaration.
            if not cst.Module([]).code_for_node(target).strip() == cst.Module([]).code_for_node(declaration).strip():
                if not target.deep_equals(declaration.with_changes(leading_lines=target.leading_lines)):
                    raise StdlibTransformError(f"Conflicting builtins declaration: {', '.join(sorted(names))}")
        else:
            missing.append(declaration)
    methods = _class_body(bytes_class)
    formats = [node for node in methods if isinstance(node, cst.FunctionDef) and node.name.value == "format"]
    expected = cst.parse_statement("def format(self, *args: object, **kwargs: object) -> bytes: ...\n")
    assert isinstance(expected, cst.FunctionDef)
    if formats:
        existing_format = _unique(formats, "bytes.format method")
        if not existing_format.params.deep_equals(expected.params) or not _same_optional(existing_format.returns, expected.returns):
            raise StdlibTransformError("Conflicting bytes.format signature")
    else:
        assert isinstance(bytes_class.body, cst.IndentedBlock)
        replacement = bytes_class.with_changes(body=bytes_class.body.with_changes(body=[expected, *methods]))
        body[body.index(bytes_class)] = replacement
    index = body.index(object_class)
    body[index:index] = missing
    return module.with_changes(body=body).code


def patch_io(source: str) -> str:
    """Restore MicroPython stream contracts lost during docstub enrichment.

    StringIO and BytesIO need IOBase_mp inheritance plus concrete read/write and
    getvalue signatures. Reject incompatible existing bases or method signatures
    rather than hiding a changed input contract. Remove their competing _io
    re-exports so they cannot shadow the local classes; retain unrelated or
    differently aliased imports.
    """
    module = cst.parse_module(source)
    for name, result, parameter in (("StringIO", "str", "s: str"), ("BytesIO", "bytes", "b: AnyReadableBuf")):
        target = _unique(_module_classes(module, name), f"io.{name} class")
        if target.bases and tuple(_name(base.value) for base in target.bases) != ("IOBase_mp",):
            raise StdlibTransformError(f"io.{name}: unexpected existing bases")
        expected = cst.parse_module(
            f"def getvalue(self) -> {result}: ...\n"
            f"def read(self, size: int | None = -1, /) -> {result}: ...\n"
            f"def write(self, {parameter}, /) -> int: ...\n"
        ).body
        body = _class_body(target)
        missing: list[cst.BaseStatement] = []
        for method in expected:
            assert isinstance(method, cst.FunctionDef)
            existing = [node for node in body if isinstance(node, cst.FunctionDef) and node.name.value == method.name.value]
            if not existing:
                missing.append(method)
            elif (
                len(existing) != 1
                or not existing[0].params.deep_equals(method.params)
                or not _same_optional(existing[0].returns, method.returns)
            ):
                raise StdlibTransformError(f"io.{name}: conflicting {method.name.value} method")
        assert isinstance(target.body, cst.IndentedBlock)
        module = _replace(
            module,
            target,
            target.with_changes(bases=[cst.Arg(cst.Name("IOBase_mp"))], body=target.body.with_changes(body=[*missing, *body])),
        )

    class RemoveReexports(cst.CSTTransformer):
        def visit_ClassDef(self, node: cst.ClassDef) -> bool:
            return False

        def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
            return False

        def leave_ImportFrom(self, original_node: cst.ImportFrom, updated_node: cst.ImportFrom) -> cst.ImportFrom | cst.RemovalSentinel:
            if _name(updated_node.module) != "_io" or isinstance(updated_node.names, cst.ImportStar):
                return updated_node
            aliases = [
                alias
                for alias in updated_node.names
                if not (
                    _name(alias.name) in {"StringIO", "BytesIO"} and (alias.asname is None or _name(alias.asname.name) == _name(alias.name))
                )
            ]
            return _import_aliases(updated_node, aliases)

    return module.visit(RemoveReexports()).code


def patch_asyncio(source: str) -> str:
    """Make Task an explicit public export of the handcrafted asyncio package.

    A star import alone does not express the intended re-export as reliably as
    ``Task as Task`` to type checkers. Insert that alias beside the unique tasks
    star import, or retain an existing explicit export without duplicating it.
    """
    module = cst.parse_module(source)
    imports = [
        small
        for node in module.body
        if isinstance(node, cst.SimpleStatementLine)
        for small in node.body
        if isinstance(small, cst.ImportFrom) and len(small.relative) == 1 and _name(small.module) == "tasks"
    ]
    exports = [
        alias
        for node in imports
        if not isinstance(node.names, cst.ImportStar)
        for alias in node.names
        if _name(alias.name) == "Task" and alias.asname is not None and _name(alias.asname.name) == "Task"
    ]
    if exports:
        _unique(exports, "asyncio Task re-export")
        return source
    target = _unique([node for node in imports if isinstance(node.names, cst.ImportStar)], "asyncio tasks star import")
    line = _unique(
        [node for node in module.body if isinstance(node, cst.SimpleStatementLine) and target in node.body],
        "asyncio tasks import statement",
    )
    index = list(module.body).index(line) + 1
    export = cst.parse_statement("from .tasks import Task as Task\n")
    return module.with_changes(body=[*module.body[:index], export, *module.body[index:]]).code


def patch_typing(source: str) -> str:
    """Add MicroPython's buffer/max_len readinto contract to typing.IO.

    Enrichment runs first, but the bytes-specific self annotation and additional
    max_len argument still need an explicit abstract signature. Insert it before
    readable without replacing other readinto overloads. If the exact signature
    already exists, require its abstractmethod decorator instead of duplicating
    or silently repairing a conflicting declaration.
    """
    module = cst.parse_module(source)
    target = _unique(_module_classes(module, "IO"), "typing.IO class")
    body = _class_body(target)
    expected = cst.parse_statement(
        "@abstractmethod\ndef readinto(self: IO[bytes], buffer: WriteableBuffer, max_len: int = ..., /) -> int | None: ...\n"
    )
    assert isinstance(expected, cst.FunctionDef)
    existing = [node for node in body if isinstance(node, cst.FunctionDef) and node.name.value == "readinto"]
    matching = [node for node in existing if node.params.deep_equals(expected.params) and _same_optional(node.returns, expected.returns)]
    if matching:
        match = _unique(matching, "typing.IO MicroPython readinto signature")
        if not any(_name(decorator.decorator) == "abstractmethod" for decorator in match.decorators):
            raise StdlibTransformError("typing.IO.readinto is missing @abstractmethod")
        return source
    readable = _unique(
        [node for node in body if isinstance(node, cst.FunctionDef) and node.name.value == "readable"],
        "typing.IO.readable insertion anchor",
    )
    body.insert(body.index(readable), expected)
    assert isinstance(target.body, cst.IndentedBlock)
    return _replace(module, target, target.with_changes(body=target.body.with_changes(body=body))).code
