"""Control API visibility through platform guards and CPython-only declarations."""

from __future__ import annotations

import libcst as cst

from stubber.codemod.merge_docstub import is_mp_available_decorator

from ._common import StdlibTransformError, _import_aliases, _name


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
