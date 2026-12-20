"""Restore MicroPython-specific contracts after typeshed/docstub enrichment."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Union

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

from ._common import (
    StdlibTransformError,
    _assigned,
    _class_body,
    _import_aliases,
    _module_classes,
    _name,
    _replace,
    _same_optional,
    _unique,
)

_Statement = Union[cst.SimpleStatementLine, cst.BaseCompoundStatement]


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
        "    version: tuple[int, int, int] | tuple[int, int, int, str]\n"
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
        if target.bases and tuple(_name(base.value) for base in target.bases) not in {("IO",), ("IOBase",), ("IOBase_mp",)}:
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
        insert_at = 1 if target.get_docstring() is not None else 0
        module = _replace(
            module,
            target,
            target.with_changes(
                bases=[cst.Arg(cst.Name("IOBase_mp"))],
                body=target.body.with_changes(body=[*body[:insert_at], *missing, *body[insert_at:]]),
            ),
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
