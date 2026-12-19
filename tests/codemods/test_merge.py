# sourcery skip: snake-case-functions
import ast
import difflib
from pathlib import Path
from typing import Any, Optional, Sequence

import pytest
from libcst._parser.entrypoints import parse_module
from libcst._parser.types.config import PartialParserConfig
from libcst.codemod import CodemodContext
from libcst.codemod._runner import SkipFile
from libcst.codemod._testing import (
    CodemodTest,
    _CodemodTest,  # type: ignore
)

from stubber.codemod.merge_docstub import MergeCommand, _is_inspect_placeholder_params, _is_unknown_params

from .codemodcollector import TestCase as MyTestCase
from .codemodcollector import collect_test_cases

# mark all tests
pytestmark = [pytest.mark.stubber, pytest.mark.codemod]


@pytest.mark.parametrize("params", ["x0", "x1", "x1, x2, x3", "self, x1", "cls, x1, x2"])
def test_inspect_placeholder_params(params: str):
    assert _is_inspect_placeholder_params(params)


@pytest.mark.parametrize(
    "params",
    ["self", "self, timeout_ms", "self, x1, y1, x2, y2", "self, x1: int", "self, x1=None", "self, *, x1"],
)
def test_non_placeholder_params(params: str):
    assert not _is_inspect_placeholder_params(params)


@pytest.mark.parametrize(
    "params",
    ["", "...", "*args, **kwargs", "self", "self, *args, **kwargs", "cls", "cls, *args, **kwargs", "self, x1"],
)
def test_unknown_params(params: str):
    assert _is_unknown_params(params)


@pytest.mark.parametrize("params", ["self, timeout_ms", "self, x1, y1, x2, y2"])
def test_known_params(params: str):
    assert not _is_unknown_params(params)


@pytest.mark.parametrize(
    ("doc_params", "expected_warnings"),
    [
        ("first, second", []),
        ("first, second, third", ["inspect arity mismatch for foo: firmware reports 2, doc stub declares 3"]),
        ("first, *args, **kwargs", []),
    ],
)
def test_inspect_arity_warning(tmp_path: Path, doc_params: str, expected_warnings: list[str]):
    docstub = tmp_path / "source.pyi"
    docstub.write_text(f"def foo({doc_params}): ...\n", encoding="utf-8")
    tree = parse_module("from typing import Any\n\n# inspect: arity=2\ndef foo(*args, **kwargs) -> Any: ...\n")
    context = CodemodContext()

    MergeCommand(context, docstub_file=docstub).transform_module(tree)

    assert context.warnings == expected_warnings


@pytest.mark.parametrize(
    ("doc_params", "expected_warnings"),
    [
        ("cls, first", []),
        ("cls, first, second", ["inspect arity mismatch for Worker.create: firmware reports 2, doc stub declares 3"]),
        ("cls, first, *args, **kwargs", []),
    ],
)
def test_inspect_arity_warning_for_classmethod(tmp_path: Path, doc_params: str, expected_warnings: list[str]):
    docstub = tmp_path / "source.pyi"
    docstub.write_text(
        f"class Worker:\n    @classmethod\n    def create({doc_params}): ...\n",
        encoding="utf-8",
    )
    tree = parse_module("class Worker:\n    # inspect: arity=2\n    @classmethod\n    def create(cls, *args, **kwargs): ...\n")
    context = CodemodContext()

    MergeCommand(context, docstub_file=docstub).transform_module(tree)

    assert context.warnings == expected_warnings


def test_explicit_reexports_replace_module_definitions(tmp_path: Path):
    docstub = tmp_path / "source.pyi"
    docstub.write_text(
        "from package.storage import Storage as Storage\nfrom package.display import display as display\n",
        encoding="utf-8",
    )
    tree = parse_module("class Storage:\n    ...\n\ndef display(*args, **kwargs): ...\n\nclass Local:\n    ...\n")

    result = MergeCommand(CodemodContext(), docstub_file=docstub).transform_module(tree).code

    assert "from package.storage import Storage as Storage" in result
    assert "from package.display import display as display" in result
    assert "class Storage:" not in result
    assert "def display(" not in result
    assert "class Local:" in result


def test_existing_overloads_are_not_duplicated(tmp_path: Path):
    docstub = tmp_path / "source.pyi"
    docstub.write_text(
        """from typing import overload

class Element:
    @overload
    def __getitem__(self, key: int) -> Element: ...
    @overload
    def __getitem__(self, key: slice) -> list[Element]: ...
    @overload
    def __getitem__(self, key: str) -> Element | None: ...
""",
        encoding="utf-8",
    )
    tree = parse_module("class Element:\n    def __getitem__(self, key): ...\n")

    for _ in range(2):
        tree = MergeCommand(CodemodContext(), docstub_file=docstub).transform_module(tree)

    assert tree.code.count("@overload") == 3


@pytest.mark.parametrize(
    ("source_header", "expected_header"),
    [
        ("class Container:", "class Container(Generic[_T]):"),
        ("class Container(NewBase):", "class Container(NewBase):"),
        ("@mp_available()\nclass Container:", "class Container:"),
        ("@_mpy.mp_available\nclass Container:", "class Container:"),
    ],
)
def test_class_bases_require_information_or_explicit_override(tmp_path: Path, source_header: str, expected_header: str):
    docstub = tmp_path / "source.pyi"
    docstub.write_text(f'{source_header}\n    """Documented container."""\n    ...\n', encoding="utf-8")
    tree = parse_module("class Container(Generic[_T]):\n    ...\n")

    for _ in range(2):
        tree = MergeCommand(CodemodContext(), docstub_file=docstub).transform_module(tree)

    result_class = next(node for node in ast.parse(tree.code).body if isinstance(node, ast.ClassDef))
    expected_class = ast.parse(f"{expected_header}\n    ...\n").body[0]
    assert isinstance(expected_class, ast.ClassDef)
    assert [ast.dump(base) for base in result_class.bases] == [ast.dump(base) for base in expected_class.bases]
    assert "Documented container." in tree.code
    if expected_header == "class Container:":
        assert "class Container(Generic[_T]):" not in tree.code


@pytest.mark.parametrize(
    ("name", "target_base", "parent_override", "expected_base"),
    [
        ("dict", "MutableMapping[_KT, _VT]", None, "MutableMapping[_KT, _VT]"),
        ("list", "MutableSequence[_T]", None, "MutableSequence[_T]"),
        ("SoftSPI", "OldBase", None, "SPI"),
        ("CustomError", "OldBase", "", "object"),
    ],
)
def test_reader_class_bases_survive_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, target_base: str, parent_override: str | None, expected_base: str
):
    from stubber.rst.lookup import CHILD_PARENT_CLASS
    from stubber.rst.reader import RSTWriter

    if parent_override is not None:
        monkeypatch.setitem(CHILD_PARENT_CLASS, name, parent_override)
    reader = RSTWriter()
    reader.create_update_class(name, "", ["Documented class."])
    docstub = tmp_path / "source.pyi"
    docstub.write_text(str(reader.output_dict), encoding="utf-8")
    tree = parse_module(f"class {name}({target_base}): ...\n")

    result = MergeCommand(CodemodContext(), docstub_file=docstub).transform_module(tree)

    assert f"class {name}({expected_base}):" in result.code


@pytest.mark.parametrize("source_params", ["", "*args, **kwargs", "*argv, **kwargs"])
def test_placeholder_parameters_preserve_existing_signature(tmp_path: Path, source_params: str):
    docstub = tmp_path / "source.pyi"
    docstub.write_text(
        f'def predicate({source_params}) -> bool:\n    """Documented predicate."""\n    ...\n',
        encoding="utf-8",
    )
    signature = "def predicate(obj: object, name: str, /) -> bool:"
    tree = parse_module(f"{signature} ...\n")

    result = MergeCommand(CodemodContext(), docstub_file=docstub, copy_params=True).transform_module(tree)

    assert signature in result.code
    assert "Documented predicate." in result.code


@pytest.mark.parametrize("receiver", ["self", "cls"])
@pytest.mark.parametrize("vararg", ["args", "argv"])
def test_empty_documented_method_replaces_generated_variadic_params(tmp_path: Path, receiver: str, vararg: str):
    docstub = tmp_path / "source.pyi"
    signature = f"def __init__({receiver}) -> None:"
    docstub.write_text(f"class BLE:\n    {signature} ...\n", encoding="utf-8")
    tree = parse_module(f"class BLE:\n    def __init__({receiver}, *{vararg}, **kwargs) -> None: ...\n")

    result = MergeCommand(CodemodContext(), docstub_file=docstub, copy_params=True).transform_module(tree)

    assert signature in result.code
    assert f"*{vararg}" not in result.code


def test_mp_available_can_override_method_with_empty_signature(tmp_path: Path):
    docstub = tmp_path / "source.pyi"
    docstub.write_text("class Worker:\n    @mp_available()\n    def run(self) -> None: ...\n", encoding="utf-8")
    tree = parse_module("class Worker:\n    def run(self, value: int) -> None: ...\n")

    result = MergeCommand(CodemodContext(), docstub_file=docstub, copy_params=True).transform_module(tree)

    assert "def run(self) -> None:" in result.code
    assert "value: int" not in result.code


def print_diff(before: str, after: str):
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        lineterm="",
    )
    for line in diff:
        print(line)


class PytestCodemodTest(_CodemodTest):
    "CodeMod test that uses use _CodemodTest as the superclass as that does not inherit from unittest.TestCase which will break pytest.parametrize"

    def assertEqual(self, first: Any, second: Any, msg=None):
        """basic assertEqual implementation, not type specific."""
        assert isinstance(first, str)
        assert isinstance(second, str)
        first_ = first.replace("\n", "").replace("\r", "")
        second_ = second.replace("\n", "").replace("\r", "")
        if first_ != second_:
            print_diff(first, second)
            raise AssertionError(msg or f"Actual output did not match expected output")

    def assertCodemod(
        self,
        before: str,
        after: str,
        *args: object,
        context_override: Optional[CodemodContext] = None,
        python_version: Optional[str] = None,
        expected_warnings: Optional[Sequence[str]] = None,
        expected_skip: bool = False,
        save_output: Optional[Path] = None,
        **kwargs: object,
    ) -> None:
        """
        Given a before and after code string, and any args/kwargs that should
        be passed to the codemod constructor specified in
        :attr:`~CodemodTest.TRANSFORM`, validate that the codemod executes as
        expected.

        Verify that the codemod completes successfully, unless the
        ``expected_skip`` option is set to ``True``, in which case verify that
        the codemod skips.  Optionally, a :class:`CodemodContext` can be provided.
        If none is specified, a default, empty context is created for you.

        Additionally, the python version for the code parser can be overridden
        to a valid python version string such as `"3.6"`. If none is specified,
        the version of the interpreter running your tests will be used.

        Also, a list of warning strings can be specified and :meth:`~CodemodTest.assertCodemod`
        will verify that the codemod generates those warnings in the order
        specified. If it is left out, warnings are not checked.
        """

        context = context_override if context_override is not None else CodemodContext()
        # pyre-fixme[45]: Cannot instantiate abstract class `Codemod`.
        transform_instance = self.TRANSFORM(context, *args, **kwargs)
        input_tree = parse_module(
            CodemodTest.make_fixture_data(before),
            config=(PartialParserConfig(python_version=python_version) if python_version is not None else PartialParserConfig()),
        )
        try:
            output_tree = transform_instance.transform_module(input_tree)

            if save_output:
                with open(save_output, "w", encoding="utf-8") as file:
                    file.write(output_tree.code)
        except SkipFile:
            if not expected_skip:
                raise
            output_tree = input_tree
        else:
            if expected_skip:
                # pyre-ignore This mixin needs to be used with a UnitTest subclass.
                self.fail("Expected SkipFile but was not raised")

        # ignore spacing in # fmt: on/off
        after_txt = CodemodTest.make_fixture_data(after.replace("#fmt: o", "# fmt: o"))
        before_txt = CodemodTest.make_fixture_data(output_tree.code.replace("#fmt: o", "# fmt: o"))

        self.assertEqual(before_txt, after_txt)
        if expected_warnings is not None:
            # pyre-ignore This mixin needs to be used with a UnitTest subclass.
            self.assertSequenceEqual(expected_warnings, context.warnings)


@pytest.mark.parametrize("test_case", collect_test_cases(folder="codemod_test_cases"))
class TestMergeDocStubs(PytestCodemodTest):
    # The codemod that will be instantiated for us in assertCodemod.
    TRANSFORM = MergeCommand

    def test_merge_from_docstub(self, test_case: MyTestCase) -> None:
        # context will allows the detection of relative imports
        if "_skip" in str(test_case.path):
            pytest.skip("Skipping test because of _skip")
        if "_xfail" in str(test_case.path):
            pytest.xfail("xfail")

        # Create a test CodemodContext
        context = CodemodContext(filename=str(test_case.path), full_module_name="target_module")
        copy_params = "no_params" not in str(test_case.path)
        copy_docstr = "no_docstr" not in str(test_case.path)
        self.assertCodemod(
            test_case.before,
            test_case.expected,
            docstub_file=test_case.stub_file,
            save_output=test_case.output,
            context_override=context,
            copy_params=copy_params,
            copy_docstr=copy_docstr,
        )


# @pytest.mark.parametrize("test_case", collect_test_cases(folder="params_test_cases"))
# class TestMergeParams(PytestCodemodTest):
#     # The codemod that will be instantiated for us in assertCodemod.
#     TRANSFORM = MergeCommand

#     def test_merge_params(self, test_case: MyTestCase) -> None:
#         # context will allows the detection of relative imports
#         if "_skip" in str(test_case.path):
#             pytest.skip("Skipping test because of _skip")
#         if "_xfail" in str(test_case.path):
#             pytest.xfail("xfail")
#         copy_params = "no_params" not in str(test_case.path)
#         copy_docstr = "no_docstr" not in str(test_case.path)
#         self.assertCodemod(
#             test_case.before,
#             test_case.expected,
#             docstub_file=test_case.stub_file,
#             save_output=test_case.output,
#             copy_params=True,
#             copy_docstr=False,
#         )
