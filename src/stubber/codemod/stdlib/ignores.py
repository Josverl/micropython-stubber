"""Reproduce legacy type-checker suppressions without changing their line scope."""

from __future__ import annotations

from collections.abc import Set

import libcst as cst
from libcst.metadata import CodeRange, MetadataWrapper, PositionProvider

from ._common import _assigned, _name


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
    """Place the broad ignore first while retaining any existing comment.

    An existing code-specific ignore does not replace a broad suppression.
    Keep the broad directive first so type checkers recognize it on reruns.
    """
    old = whitespace.comment.value if whitespace.comment is not None else ""
    if old == "# type: ignore" or old.startswith(("# type: ignore ", "# type: ignore\t")):
        return whitespace
    comment = f"# type: ignore  {old}" if old else "# type: ignore"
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
