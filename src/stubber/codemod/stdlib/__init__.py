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

Implementation modules:
    interface: supported globals and explicit exports.
    availability: platform promotion and CPython-only API suppression.
    ignores: structural selection and physical-line comment placement.
    overlays: MicroPython-specific class, method and re-export contracts.
    _common: shared CST helpers and the transform error type.

Import from this package to keep callers independent of that internal layout.
"""

from ._common import StdlibTransformError
from .availability import patch_ssl, promote_platform_functions, suppress_unsupported
from .ignores import add_type_ignores
from .interface import collect_module_variables, prune_module_variables, set_module_all
from .overlays import patch_asyncio, patch_builtins, patch_io, patch_sys_implementation, patch_typing

__all__ = [
    "StdlibTransformError",
    "add_type_ignores",
    "collect_module_variables",
    "patch_asyncio",
    "patch_builtins",
    "patch_io",
    "patch_ssl",
    "patch_sys_implementation",
    "patch_typing",
    "promote_platform_functions",
    "prune_module_variables",
    "set_module_all",
    "suppress_unsupported",
]
