"""Focused regression cases for the stdlib builder's structural patches."""

import ast
from textwrap import dedent

import libcst as cst
import pytest

from stubber.codemod.stdlib import (
    StdlibTransformError,
    add_type_ignores,
    collect_module_variables,
    patch_asyncio,
    patch_builtins,
    patch_io,
    patch_ssl,
    patch_sys_implementation,
    patch_typing,
    promote_platform_functions,
    prune_module_variables,
    set_module_all,
    suppress_unsupported,
)

pytestmark = [pytest.mark.stubber, pytest.mark.codemod]


def source(text: str) -> str:
    return dedent(text).lstrip("\n")


def parsed(text: str) -> ast.Module:
    cst.parse_module(text)
    return ast.parse(text)


def test_module_bindings_and_pruning_are_direct_and_do_not_mutate_keep():
    before = source("""
        kept: int
        removed = (
            1 + 2
        )
        negative = -1
        first, second = 1, 2
        _support: int
        Alias: TypeAlias = list[str]
        T = TypeVar("T")
        IOError = OSError
        if sys.version_info >= (3, 10):
            conditional: int
        class C:
            local: int
        def f():
            local = 1
    """)
    assert collect_module_variables(before) == {"kept", "removed", "negative", "first", "second", "_support", "Alias", "T", "IOError"}
    keep = {"kept"}
    after = prune_module_variables(before, keep, preserve={"IOError"})
    assert keep == {"kept"}
    assert collect_module_variables(after) == {"kept", "_support", "Alias", "T", "IOError"}
    assert "conditional: int" in after and "local: int" in after and "local = 1" in after
    assert prune_module_variables(after, keep, preserve={"IOError"}) == after
    parsed(after)


def test_string_valued_firmware_global_is_collected_and_preserved():
    # Resolving the firmware os.pyi input exposes this supported global to the
    # collector; pruning must retain it once the caller supplies that input.
    keep = collect_module_variables('sep: str = "/"\n')
    assert keep == {"sep"}
    assert prune_module_variables("sep: str\nunsupported: int\n", keep) == "sep: str\n"


def test_all_changes_only_module_assignment_and_preserves_directive():
    before = source("""
        __all__: list[str] = [
            "old",
        ]  # noqa: F822
        other = ["old"]
        class C:
            __all__ = ["nested"]
    """)
    after = set_module_all(before, ["new", "other"])
    tree = parsed(after)
    assert isinstance(tree.body[0], ast.AnnAssign)
    assert ast.literal_eval(tree.body[0].value) == ["new", "other"]
    assert "# noqa: F822" in after
    assert 'other = ["old"]' in after
    assert '__all__ = ["nested"]' in after
    assert set_module_all(after, ["new", "other"]) == after


def test_all_insertion_follows_docstring_and_future_import():
    before = '"""Module."""\nfrom __future__ import annotations\nx: int\n'
    after = set_module_all(before, ["x"])
    assert isinstance(parsed(after).body[2], ast.Assign)
    with pytest.raises(StdlibTransformError, match="__all__"):
        set_module_all("__all__ = []\n__all__ = []\n", [])


@pytest.mark.parametrize(
    "decorators",
    [
        "@mp_available\n@overload",
        "@overload\n@mp_available",
        "@pkg.mp_available('all')\n@overload",
    ],
)
def test_platform_promotion_decorator_order_and_forms(decorators):
    before = "if sys.platform != 'win32':\n" + "\n".join(f"    {line}" for line in decorators.splitlines())
    before += "\n    def supported() -> int: ...\n"
    after = promote_platform_functions(before)
    tree = parsed(after)
    assert len(tree.body) == 1 and isinstance(tree.body[0], ast.FunctionDef)
    assert len(tree.body[0].decorator_list) == 2
    assert promote_platform_functions(after) == after


def test_promotion_does_not_lift_unmarked_statements_or_detach_else():
    before = source("""
        if sys.platform != "win32":
            # availability comment
            @mp_available
            def supported(): ...
            unrelated = 1
            def hidden(): ...
        else:
            windows_only = 2
    """)
    after = promote_platform_functions(before)
    tree = parsed(after)
    assert isinstance(tree.body[0], ast.If)
    assert [type(node) for node in tree.body[0].body] == [ast.Assign, ast.FunctionDef]
    assert len(tree.body[0].orelse) == 1
    assert isinstance(tree.body[1], ast.FunctionDef) and tree.body[1].name == "supported"
    assert "# availability comment" in after
    empty = promote_platform_functions(
        source("""
        if sys.platform != "win32":
            @mp_available
            def supported(): ...
        elif sys.platform == "other":
            unrelated = 1
    """)
    )
    assert isinstance(parsed(empty).body[0].body[0], ast.Pass)


@pytest.mark.parametrize(
    "condition",
    [
        "sys.version_info >= (3, 10)",
        'sys.platform != "win32" and sys.version_info >= (3, 10)',
        'sys.platform != "win32" and feature_enabled',
    ],
)
def test_promotion_preserves_meaningful_nonplatform_guards(condition):
    before = f"if {condition}:\n    @mp_available\n    def f(): ...\n"
    assert promote_platform_functions(before) == before


@pytest.mark.parametrize(
    ("module", "before"),
    [
        ("os", "path = _path\n"),
        ("asyncio/events", "from contextvars import (\n    Context,\n)\n"),
        ("asyncio/events", "def f(context: Context | None) -> None: ...\n"),
        ("_typeshed", "field: Field[Any]\n"),
        ("builtins", "def f(x: int = -1, flag: bool = True, data: bytes = b'') -> None: ...\n"),
        ("builtins", "class C:\n    def f(self, x: str | None = None): ...\n"),
        ("collections", "class deque(stdlib_deque):\n    def pop(self) -> _T: ...\n"),
        ("collections", "def f(x: OrderedDict[str, int]) -> Iterator[_KT]: ...\n"),
        ("io", "from io import *\n"),
    ],
)
def test_selected_ignores_are_structural_and_idempotent(module, before):
    after = add_type_ignores(before, module)
    assert "# type: ignore" in after
    assert add_type_ignores(after, module) == after
    parsed(after)


def test_ignores_do_not_match_strings_and_preserve_existing_directives():
    before = source("""
        # def inactive(x: int = -1): ...
        text = ": int = -1"
        def unrelated(x: int = 2): ...
        def selected(
            x: int = -1,
        ) -> None: ...  # noqa: PYI021
        def existing(x: bool = False): ...  # type: ignore[arg-type]  # noqa
    """)
    after = add_type_ignores(before, "builtins")
    assert after.count("# type: ignore") == 3
    assert "# def inactive(x: int = -1): ...\n" in after
    assert "# noqa: PYI021" in after
    assert "# type: ignore[arg-type]  # noqa" in after
    assert "x: int = -1,  # type: ignore\n" in after
    assert ") -> None: ...  # noqa: PYI021\n" in after
    assert "# type: ignore[arg-type]  # noqa  # type: ignore" in after
    assert add_type_ignores(after, "builtins") == after
    parsed(after)


def test_multiline_builtins_defaults_have_individual_parameter_ignores():
    before = source("""
        def compile(
            source: str,
            dont_inherit: bool = False,
            optimize: int = -1,
            *,
            _feature_version: int = -1,
        ) -> CodeType: ...
    """)
    after = add_type_ignores(before, "builtins")
    assert after == before.replace("dont_inherit: bool = False,", "dont_inherit: bool = False,  # type: ignore").replace(
        "optimize: int = -1,", "optimize: int = -1,  # type: ignore"
    ).replace("_feature_version: int = -1,", "_feature_version: int = -1,  # type: ignore")
    assert add_type_ignores(after, "builtins") == after


def test_context_parameters_do_not_expand_ignores_to_signature_or_return():
    before = source("""
        class Handle:
            def __init__(
                self,
                context: Context | None = None,  # type: ignore
            ) -> None: ...
            def get_context(self) -> Context: ...
            def other(self, context: list[Context]) -> None: ...
    """)
    assert add_type_ignores(before, "asyncio/events") == before


def test_collections_bare_typevar_requires_parameter_comma_or_exact_return():
    before = source("""
        def ignored(key: _KT, value: _VT) -> None: ...
        def last_parameter(key: _KT) -> None: ...
        def returns() -> _VT: ...
        def union_return() -> _VT | None: ...
        def defaulted(key: _KT = ...) -> None: ...
        def multiline(
            **kwargs: _VT,  # pyright: ignore[reportInvalidTypeVarUse]
        ) -> None: ...
    """)
    after = add_type_ignores(before, "collections")
    assert "def ignored(key: _KT, value: _VT) -> None: ...  # type: ignore\n" in after
    assert "def last_parameter(key: _KT) -> None: ...\n" in after
    assert "def returns() -> _VT: ...  # type: ignore\n" in after
    assert "def union_return() -> _VT | None: ...\n" in after
    assert "def defaulted(key: _KT = ...) -> None: ...\n" in after
    assert "**kwargs: _VT,  # pyright: ignore[reportInvalidTypeVarUse]  # type: ignore\n" in after
    assert ") -> None: ...\n" in after
    assert add_type_ignores(after, "collections") == after


def test_suppression_removes_only_selected_alias_and_maintains_suites():
    before = source("""
        from . import (
            path as _path,
            other as other,
        )
        if platform:
            def _exit(
                status: int,
            ) -> NoReturn: ...
        class C:
            def _exit(self): ...
        text = "def _exit(status: int) -> NoReturn: ..."
    """)
    after = suppress_unsupported(before, "os")
    tree = parsed(after)
    assert [alias.name for alias in tree.body[0].names] == ["other"]
    assert isinstance(tree.body[1].body[0], ast.Pass)
    assert "def _exit(self)" in after
    assert suppress_unsupported(after, "os") == after
    assert suppress_unsupported("from .subprocess import *\nx: int\n", "asyncio") == "x: int\n"


def test_ssl_selects_definitions_and_all_exact_module_version_guards():
    before = source("""
        text = "def create_default_context"
        def create_default_context(
            x: int,
        ): ...
        if sys.version_info < (3, 12):
            def unrelated(): ...
        if sys.version_info < (3, 12):
            def wrap_socket(): ...
        if sys.version_info < (3, 12):
            pass
        if sys.version_info < (3, 12):
            def match_hostname(): ...
        if sys.version_info < (3, 13):
            def other_version(): ...
        class C:
            def create_default_context(self): ...
            if sys.version_info < (3, 12):
                def method(self): ...
        def nested():
            if sys.version_info < (3, 12):
                pass
    """)
    after = patch_ssl(before)
    assert "def __mpy_has_no_create_default_context(" in after
    assert 'text = "def create_default_context"' in after
    assert "def create_default_context(self)" in after
    assert after.count("if sys.version_info < (3, 12):") == 2
    assert after.count("if True:") == 4
    assert "if sys.version_info < (3, 13):" in after
    assert patch_ssl(after) == after
    parsed(after)
    with pytest.raises(StdlibTransformError, match="missing create_default_context"):
        patch_ssl("if True:\n    def wrap_socket(): ...\n")


def test_sys_contract_replaces_only_the_selected_class():
    before = "class _implementation:\n    old: int\n\nclass Other:\n    old: int\n"
    after = patch_sys_implementation(before)
    tree = parsed(after)
    attributes = {node.target.id for node in tree.body[0].body if isinstance(node, ast.AnnAssign)}
    assert attributes == {"name", "version", "_machine", "_mpy", "_build", "_thread", "hexversion", "cache_tag"}
    assert "tuple[int, int, int, str]" in after
    assert "def __getattr__(self, name: str) -> Any" in after
    assert "class Other:\n    old: int" in after
    assert patch_sys_implementation(after) == after


BUILTINS = "class object:\n    ...\n\nclass bytes(Sequence[int]):\n    def existing(self): ...\n"
DECLARATIONS = source("""
    from typing import TypeAlias
    # BEGIN: BUILTINS
    # reference comment
    uint: TypeAlias = int  # noqa: PYI042
    class ptr(int):
        ...
    def const(x: int) -> int:
        '''A docstring containing # END: BUILTINS is not a marker.'''
        ...
    # END: BUILTINS
    outside: int
""")


def test_builtins_extracts_complete_declarations_from_comment_positions():
    after = patch_builtins(BUILTINS, DECLARATIONS)
    names = [node.name for node in parsed(after).body if isinstance(node, (ast.ClassDef, ast.FunctionDef))]
    assert names == ["ptr", "const", "object", "bytes"]
    assert "# reference comment" in after and "# noqa: PYI042" in after
    assert "outside: int" not in after and "from typing" not in after
    assert "def format(self, *args: object, **kwargs: object) -> bytes" in after
    assert "def existing(self)" in after
    assert patch_builtins(after, DECLARATIONS) == after
    assert patch_builtins(BUILTINS, "def const(x: int) -> int: ...\n")


@pytest.mark.parametrize(
    "declarations",
    [
        "# BEGIN: BUILTINS\nx: int\n",
        "# END: BUILTINS\nx: int\n# BEGIN: BUILTINS\n",
        "# BEGIN: BUILTINS\n# BEGIN: BUILTINS\nx: int\n# END: BUILTINS\n",
        "class C:\n    # BEGIN: BUILTINS\n    x: int\n    # END: BUILTINS\n",
    ],
)
def test_builtins_rejects_bad_markers(declarations):
    with pytest.raises(StdlibTransformError, match="BUILTINS"):
        patch_builtins(BUILTINS, declarations)


def test_builtins_empty_selected_block_still_patches_bytes():
    after = patch_builtins(BUILTINS, "# BEGIN: BUILTINS\n# END: BUILTINS\n")
    assert "def format(self, *args: object, **kwargs: object) -> bytes:" in after
    assert patch_builtins(after, "# BEGIN: BUILTINS\n# END: BUILTINS\n") == after


def test_io_restores_methods_and_removes_only_conflicting_reexports():
    before = source("""
        from _io import (
            StringIO as StringIO,
            BytesIO as BytesIO,
            StringIO as NativeStringIO,
            BufferedReader as BufferedReader,
        )
        class StringIO:
            def existing(self): ...
        class BytesIO:
            def existing(self): ...
    """)
    after = patch_io(before)
    assert "class StringIO(IOBase_mp):" in after
    assert "class BytesIO(IOBase_mp):" in after
    assert "def read(self, size: int | None = -1, /) -> str:" in after
    assert "def read(self, size: int | None = -1, /) -> bytes:" in after
    assert "def write(self, b: AnyReadableBuf, /) -> int:" in after
    aliases = parsed(after).body[0].names
    assert [(alias.name, alias.asname) for alias in aliases] == [("StringIO", "NativeStringIO"), ("BufferedReader", "BufferedReader")]
    assert patch_io(after) == after


def test_asyncio_exports_task_once_without_touching_other_modules():
    before = "from .tasks import *\nfrom other.tasks import Task\n"
    after = patch_asyncio(before)
    assert after == "from .tasks import *\nfrom .tasks import Task as Task\nfrom other.tasks import Task\n"
    assert patch_asyncio(after) == after
    assert patch_asyncio("from .tasks import (Task as Task, other)\n")


def test_typing_inserts_abstract_readinto_only_into_io_and_keeps_other_methods():
    before = source("""
        class Other:
            @abstractmethod
            def readable(self) -> bool: ...
        class IO(Generic[AnyStr]):
            @abstractmethod
            def readable(self) -> bool: ...
            def write(self, buffer: bytes) -> int: ...
    """)
    after = patch_typing(before)
    tree = parsed(after)
    assert [node.name for node in tree.body[0].body] == ["readable"]
    assert [node.name for node in tree.body[1].body] == ["readinto", "readable", "write"]
    assert "max_len: int = ..." in after
    assert isinstance(tree.body[1].body[0].decorator_list[0], ast.Name)
    assert patch_typing(after) == after


@pytest.mark.parametrize(
    ("transform", "before", "target"),
    [
        (patch_sys_implementation, "class Other: ...\n", "_implementation"),
        (patch_sys_implementation, "class _implementation: ...\nclass _implementation: ...\n", "_implementation"),
        (patch_io, "class StringIO:\n    ...\n", "BytesIO"),
        (patch_asyncio, "from .futures import *\n", "tasks"),
        (patch_typing, "class IO:\n    def other(self): ...\n", "readable"),
        (lambda text: patch_builtins(text, DECLARATIONS), "class bytes:\n    ...\n", "object"),
    ],
)
def test_required_targets_fail_explicitly(transform, before, target):
    with pytest.raises(StdlibTransformError, match=target):
        transform(before)


def test_starred_assignments_and_os_import_removal_preserve_valid_syntax():
    assert collect_module_variables("head, *tail = values\nobj.item = 1\n") == {"head", "tail"}
    assert suppress_unsupported("from . import path as _path, other\n", "os") == "from . import other\n"
    assert suppress_unsupported("from . import path as _path\n", "os") == "\n"


def test_platform_promotion_handles_negation_and_leading_comments():
    before = "# platform comment\nif not (sys.platform == 'win32'):\n    @mp_available\n    def supported(): ...\n"
    after = promote_platform_functions(before)
    assert after.startswith("# platform comment\n@mp_available\n")
    unchanged = "if sys.platform == 'win32' or sys.platform == 'darwin':\n    value = 1\n"
    assert promote_platform_functions(unchanged) == unchanged
    unchanged = "if sys.platform == 'win32':\n    value = 1\n"
    assert promote_platform_functions(unchanged) == unchanged


def test_ssl_requires_version_guards_unless_already_patched():
    with pytest.raises(StdlibTransformError, match="version guards"):
        patch_ssl("def create_default_context(): ...\n")
    assert patch_ssl("def __mpy_has_no_create_default_context(): ...\n") == ("def __mpy_has_no_create_default_context(): ...\n")


def test_all_rejects_shared_assignment_target():
    with pytest.raises(StdlibTransformError, match="single name target"):
        set_module_all("__all__, exports = [], []\n", ["public"])


def test_builtin_conflicts_and_empty_marker_declarations():
    with pytest.raises(StdlibTransformError, match="Conflicting builtins declaration"):
        patch_builtins(BUILTINS + "def ptr(value: int) -> int: ...\n", DECLARATIONS)
    with pytest.raises(StdlibTransformError, match="bytes.format"):
        patch_builtins(
            "class object: ...\nclass bytes:\n    def format(self, value: str) -> str: ...\n",
            "# BEGIN: BUILTINS\n# END: BUILTINS\n",
        )
    with pytest.raises(StdlibTransformError, match="named declarations"):
        patch_builtins(BUILTINS, "# BEGIN: BUILTINS\npass\n# END: BUILTINS\n")


def test_io_rejects_incompatible_contracts_and_skips_nested_reexports():
    with pytest.raises(StdlibTransformError, match="unexpected existing bases"):
        patch_io("class StringIO(Other): ...\nclass BytesIO: ...\n")
    with pytest.raises(StdlibTransformError, match="conflicting read"):
        patch_io("class StringIO:\n    def read(self) -> str: ...\nclass BytesIO: ...\n")
    source = (
        "from _io import *\ndef nested():\n    from _io import StringIO as StringIO\nclass StringIO:\n    ...\nclass BytesIO:\n    ...\n"
    )
    result = patch_io(source)
    assert "from _io import *" in result
    assert "from _io import StringIO as StringIO" in result


def test_typing_rejects_non_abstract_matching_readinto():
    before = source("""
        class IO:
            def readinto(self: IO[bytes], buffer: WriteableBuffer, max_len: int = ..., /) -> int | None: ...
            def readable(self) -> bool: ...
    """)
    with pytest.raises(StdlibTransformError, match="missing @abstractmethod"):
        patch_typing(before)


def test_ignore_rules_keep_multiline_annotations_and_unrelated_context_imports():
    before = source("""
        def f(value: Context | Other | None = None): ...
        def g(
            value: Context
            | Other
            | None = None,
        ): ...
        from .contextvars import Context
        from contextvars import Other
    """)
    after = add_type_ignores(before, "asyncio/events")
    assert after.count("# type: ignore") == 2
    assert "from .contextvars import Context" in after
    assert "from contextvars import Other" in after
