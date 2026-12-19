"""Shared syntax helpers and error contract for the stdlib transforms."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TypeVar

import libcst as cst
from libcst.helpers import get_full_name_for_node


class StdlibTransformError(ValueError):
    """A selected stdlib module does not have the expected structural target."""


_Node = TypeVar("_Node")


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
