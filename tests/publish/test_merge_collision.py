"""Tests for merging stubs that collide while a package is assembled."""

import ast
from pathlib import Path

import pytest

from stubber.publish.enums import StubSource
from stubber.publish.merge_collision import merge_sources
from stubber.publish.stubpackage import Builder

from .fakeconfig import FakeConfig

pytestmark = [pytest.mark.stubber]

_MERGED = '''\
"""Documented module."""
from __future__ import annotations
from _typeshed import Incomplete
from _mpy_shed import _NeoPixelBase
from machine import Pin
from typing_extensions import TypeAlias

_Color: TypeAlias = tuple[int, int, int]

def bitstream(*args, **kwargs) -> Incomplete: ...

class NeoPixel(_NeoPixelBase):
    ORDER: tuple = ()
    def __init__(self, pin: Pin, n: int, /, *, bpp: int = 3) -> None: ...
    def fill(self, pixel: _Color, /) -> None: ...
'''

_FROZEN = '''\
"""Frozen module."""
from __future__ import annotations
from _typeshed import Incomplete

class NeoPixel:
    ORDER: Incomplete
    buf: Incomplete
    def __init__(self, pin, n, bpp: int = 3) -> None:
        """Frozen docstring."""
    def fill(self, v) -> None: ...
'''


def test_richer_signatures_and_missing_declarations_are_kept():
    result = merge_sources(_FROZEN, _MERGED)

    ast.parse(result)
    assert "class NeoPixel(_NeoPixelBase):" in result
    assert "def __init__(self, pin: Pin, n: int, bpp: int = 3) -> None:" in result
    assert "def fill(self, v: _Color) -> None:" in result
    assert "ORDER: tuple = ()" in result
    # from the frozen stub
    assert result.startswith('"""Frozen module."""')
    assert '"""Frozen docstring."""' in result
    assert "buf: Incomplete" in result
    # only in the merged stub, including the imports they need
    assert "def bitstream(" in result
    assert "_Color: TypeAlias" in result
    assert "from _mpy_shed import _NeoPixelBase" in result
    assert "from machine import Pin" in result
    assert "from typing_extensions import TypeAlias" in result
    assert result.count("import Incomplete") == 1


@pytest.mark.parametrize(
    "merged",
    [
        "def scan(*args, **kwargs) -> Incomplete: ...\n",
        "def scan(rom) -> None: ...\n",
    ],
)
def test_weaker_signature_does_not_replace_frozen(merged: str):
    frozen = "def scan(rom, retry: int = 1) -> None: ...\n"
    assert merge_sources(frozen, merged) == frozen


@pytest.mark.parametrize("tail", ["", ", *args: bytes, **kwargs: str"])
def test_signature_enriches_parameters_without_changing_the_frozen_contract(tail: str):
    frozen = f"def scan(rom, retry: int = 1{tail}) -> int: ...\n"
    merged = "def scan(rom: int, retry: str, *, timeout: float) -> str: ...\n"

    assert merge_sources(frozen, merged) == f"def scan(rom: int, retry: int = 1{tail}) -> int: ...\n"


@pytest.mark.parametrize(
    "frozen, merged, expected",
    [
        # NeoPixel: the union is restored, keyword `pin` and `n` stay valid
        (
            "pin, n, bpp: int = 3, timing: int = 1",
            "pin: Pin, n: int, /, bpp: int = 3, timing: int | tuple[int, int, int, int] = 1",
            "pin: Pin, n: int, bpp: int = 3, timing: int | tuple[int, int, int, int] = 1",
        ),
        ("x: int = -1", "x: Union[int, str] = 0", "x: Union[int, str] = -1"),
        ("x: Incomplete | None = None", "x: Optional[Pin] = None", "x: Optional[Pin] = None"),
        # would narrow or contradict the frozen annotation
        ("x: int = 1", "x: str | bytes = ''", "x: int = 1"),
        ("x: str = 1", "x: str | None = None", "x: str = 1"),
        ("x: int | str = 1", "x: int | str | None = 1", "x: int | str = 1"),
        ("x: int", "x: int | None", "x: int"),
    ],
)
def test_union_widens_annotation_guessed_from_default(frozen: str, merged: str, expected: str):
    result = merge_sources(f"def f({frozen}): ...\n", f"def f({merged}): ...\n")

    assert result == f"def f({expected}): ...\n"


def test_annotated_variadic_signature_is_not_a_placeholder():
    frozen = "def scan(*items: bytes) -> int: ...\n"
    merged = "def scan(item: bytes) -> int: ...\n"

    assert merge_sources(frozen, merged) == frozen


@pytest.mark.parametrize(
    ("frozen_marker", "merged_marker", "replaced"),
    [
        ("", "", False),
        ("", "@mp_available\n", True),
        ("", "@_mpy_shed.mp_available()\n", True),
        ("@mp_available\n", "@mp_available\n", False),
    ],
)
def test_only_intentional_signature_replaces_frozen_variadics(frozen_marker: str, merged_marker: str, replaced: bool):
    frozen = f"{frozen_marker}def log(*args, **kwargs): ...\n"
    merged = f"{merged_marker}def log(msg: str): ...\n"

    expected = f"{frozen_marker}def log({'msg: str' if replaced else '*args, **kwargs'}): ...\n"
    assert merge_sources(frozen, merged) == expected


@pytest.mark.parametrize(("marker", "replaced"), [("", False), ("@mp_available\n", True)])
def test_only_intentional_overloads_replace_frozen_variadics(marker: str, replaced: bool):
    frozen = "def log(*args, **kwargs): ...\n"
    merged = (
        "from typing import overload\nfrom _mpy_shed import mp_available\n"
        f"@overload\n{marker}def log(msg: str): ...\n"
        f"@overload\n{marker}def log(msg: bytes): ...\n"
    )

    assert merge_sources(frozen, merged) == (merged if replaced else frozen)


def test_intentional_variadic_method_is_added_to_a_class_with_bases():
    frozen = "class Sub(Base): ...\n"
    merged = "from _mpy_shed import mp_available\nclass Sub(Base):\n    @mp_available\n    def run(self, *args, **kwargs): ...\n"

    result = merge_sources(frozen, merged)

    assert "def run(self, *args, **kwargs)" in result
    assert "from _mpy_shed import mp_available\n" in result


@pytest.mark.parametrize(
    ("retry", "use_overloads"),
    [
        ("", False),
        (", retry: int", False),
        (", *, retry: int = 1", False),
        (", retry: str = '1'", False),
        (", retry: int = 1", True),
    ],
)
def test_overloads_preserve_the_frozen_call_shape(retry: str, use_overloads: bool):
    frozen = "def scan(rom, flags, retry: int = 1) -> int: ...\n"
    merged = (
        f"from typing import overload\n"
        f"@overload\ndef scan(rom: int, flags: int{retry}) -> int: ...\n"
        f"@overload\ndef scan(rom: str, flags: int{retry}) -> int: ...\n"
    )

    assert merge_sources(frozen, merged) == (merged if use_overloads else frozen)


def test_every_replacement_overload_preserves_a_frozen_signature():
    frozen = "def scan(rom, retry: int = 1): ...\n"
    merged = "from typing import overload\n@overload\ndef scan(rom: int, retry: int = 1): ...\n@overload\ndef scan(rom: str): ...\n"

    assert merge_sources(frozen, merged) == frozen


@pytest.mark.parametrize(
    ("frozen", "expected"),
    [
        ("LIMIT = 16\n", "LIMIT: int = 16\n"),
        ("LIMIT: Incomplete = 16\n", "LIMIT: int = 16\n"),
        ("LIMIT: Incomplete\n", "LIMIT: int = 32\n"),
        ("LIMIT = OTHER = 16\n", "LIMIT = OTHER = 16\n"),
    ],
)
def test_variable_enrichment_preserves_frozen_initializers(frozen: str, expected: str):
    assert merge_sources(frozen, "LIMIT: int = 32\n") == expected


def test_imports_for_forward_annotations_but_not_string_values():
    frozen = "def scan(pins, mode, /): ...\n"
    merged = """\
from machine import Pin, Value, Label
from typing import Annotated, Literal as L
def scan(pins: Annotated[list["Pin"], "Label"], mode: L["Value"], /) -> "Pin": ...
"""

    result = merge_sources(frozen, merged)

    assert "from machine import Pin\n" in result
    assert 'def scan(pins: Annotated[list["Pin"], "Label"], mode: L["Value"], /) -> "Pin": ...' in result


def test_type_alias_values_keep_forward_type_imports_not_metadata_or_literal_names():
    frozen = ""
    merged = """\
from machine import Pin, Label
import typing as type_module
from typing import TypeAlias as TA, Literal as L, Annotated as A, Final
_Pins: TA = list["Pin"]
_Annotated: type_module.TypeAlias = A["Pin", "Label"]
_Literal: TA = L["Label"]
_Final: Final = "Label"
type _ModernPins = list["Pin"]
"""

    result = merge_sources(frozen, merged)

    assert "from machine import Pin\n" in result
    assert "from machine import Label" not in result
    assert '_Pins: TA = list["Pin"]' in result
    assert '_Annotated: type_module.TypeAlias = A["Pin", "Label"]' in result
    assert '_Literal: TA = L["Label"]' in result
    assert '_Final: Final = "Label"' in result
    assert 'type _ModernPins = list["Pin"]' in result


def test_enriched_type_alias_collects_imports_from_its_quoted_initializer():
    frozen = "Pins: Incomplete\n"
    merged = 'from machine import Pin\nfrom typing import TypeAlias\nPins: TypeAlias = list["Pin"]\n'

    assert merge_sources(frozen, merged) == merged


def test_guarded_declarations_and_their_dependencies_keep_original_branches():
    frozen = "def scan(helper): ...\n"
    merged = """\
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from machine import Pin
    class Helper:
        value: Pin
else:
    from host import Pin
    class Helper:
        value: Pin
def scan(helper: Helper): ...
"""

    result = merge_sources(frozen, merged)

    assert "helper: Helper" in result
    assert "if TYPE_CHECKING:\n    from machine import Pin\n    class Helper:" in result
    assert "else:\n    from host import Pin\n    class Helper:" in result
    assert result.index("from typing import TYPE_CHECKING") < result.index("if TYPE_CHECKING:")


def test_property_getter_and_setter_are_enriched_by_matching_accessor():
    frozen = """\
class Device:
    @property
    def value(self): ...
    @value.setter
    def value(self, new_value): ...
"""
    merged = """\
class Device:
    @property
    def value(self) -> int: ...
    @value.setter
    def value(self, new_value: str) -> None: ...
"""

    result = merge_sources(frozen, merged)

    assert "@property\n    def value(self) -> int:" in result
    assert "@value.setter\n    def value(self, new_value: str) -> None:" in result


def test_property_merge_does_not_invent_setters_or_match_incompatible_accessors():
    frozen = "class Device:\n    @property\n    def value(self): ...\n"
    extra_setter = """\
class Device:
    @property
    def value(self) -> int: ...
    @value.setter
    def value(self, new_value: str): ...
"""
    assert merge_sources(frozen, extra_setter) == "class Device:\n    @property\n    def value(self) -> int: ...\n"

    async_accessor = "class Device:\n    @property\n    async def value(self) -> int: ...\n"
    assert merge_sources(frozen, async_accessor) == frozen

    decorated = """\
class Device:
    @property
    @keep
    def value(self) -> int: ...
"""
    assert merge_sources(frozen, decorated) == frozen


def test_matching_import_is_upgraded_to_explicit_reexport():
    frozen = "from misc import Visible\n"
    merged = "from misc import Visible as Visible\n"

    assert merge_sources(frozen, merged) == "from misc import Visible as Visible\n"


def test_guarded_reexport_only_upgrades_imports_with_covered_guard_context():
    frozen = """\
if FLAG:
    from misc import Visible
"""
    same_guard = """\
if FLAG:
    from misc import Visible as Visible
"""
    assert merge_sources(frozen, same_guard) == "if FLAG:\n    from misc import Visible as Visible\n"

    different_guard = """\
if FLAG:
    pass
else:
    from misc import Visible as Visible
"""
    result = merge_sources(frozen, different_guard)
    assert "if FLAG:\n    from misc import Visible\n" in result
    assert "else:\n    from misc import Visible as Visible\n" in result


def test_wildcard_imports_are_not_rewritten_or_copied():
    frozen = "from legacy import *\n"
    merged = "from machine import *\n"

    assert merge_sources(frozen, merged) == frozen


def test_conflicting_import_identity_skips_only_affected_enrichment():
    frozen = """\
from legacy import Pin
def scan(pin, count): ...
def update(value): ...
"""
    merged = """\
from machine import Pin
def scan(pin: Pin, count: int): ...
def update(value: str): ...
"""

    result = merge_sources(frozen, merged)

    assert "from legacy import Pin" in result
    assert "from machine import Pin" not in result
    assert "def scan(pin, count: int): ..." in result
    assert "def update(value: str): ..." in result


def test_frozen_declaration_cannot_supply_an_unrelated_imported_type():
    frozen = "class Pin: ...\ndef scan(pin, count): ...\n"
    merged = "from machine import Pin\ndef scan(pin: Pin, count: int): ...\n"

    assert merge_sources(frozen, merged) == "class Pin: ...\ndef scan(pin, count: int): ...\n"


@pytest.mark.parametrize("frozen_binding", ["from legacy import Pin", "class Pin: ..."])
def test_conflict_in_a_transitive_type_dependency_blocks_only_that_annotation(frozen_binding: str):
    frozen = f"{frozen_binding}\ndef scan(pins, count): ...\n"
    merged = """\
from machine import Pin
from typing import TypeAlias
_Pins: TypeAlias = list["Pin"]
_Groups: TypeAlias = list[_Pins]
def scan(pins: _Groups, count: int): ...
"""

    assert merge_sources(frozen, merged) == f"{frozen_binding}\ndef scan(pins, count: int): ...\n"


def test_conflict_in_an_import_guard_blocks_types_that_need_that_import():
    frozen = "from legacy import FLAG\ndef scan(pin): ...\n"
    merged = "from config import FLAG\nif FLAG:\n    from machine import Pin\ndef scan(pin: Pin): ...\n"

    assert merge_sources(frozen, merged) == frozen


def test_guarded_alternate_imports_with_matching_identities_are_not_conflicts():
    frozen = """\
if sys.platform == "a":
    from legacy import Pin
else:
    from machine import Pin
def scan(pin): ...
"""
    merged = """\
if sys.platform == "a":
    from legacy import Pin
else:
    from machine import Pin
def scan(pin: Pin): ...
"""

    result = merge_sources(frozen, merged)

    assert "def scan(pin: Pin): ..." in result
    assert result.count("from legacy import Pin") == 1
    assert result.count("from machine import Pin") == 1


def test_distinct_imports_in_disjoint_guard_branches_do_not_conflict():
    frozen = """\
import sys
if sys.platform == "a":
    from legacy import Pin
def scan(helper): ...
"""
    merged = """\
import sys
if sys.platform == "a":
    pass
else:
    from machine import Pin
    class Helper:
        value: Pin
def scan(helper: Helper): ...
"""

    result = merge_sources(frozen, merged)

    assert "helper: Helper" in result
    assert 'if sys.platform == "a":\n    from legacy import Pin' in result
    assert "else:\n    from machine import Pin\n    class Helper:" in result


def test_guarded_declaration_matching_frozen_top_level_is_merged_under_guard():
    frozen = """\
from typing import TYPE_CHECKING
def scan(value): ...
"""
    merged = """\
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    def scan(value: int): ...
"""

    result = merge_sources(frozen, merged)

    assert result.count("def scan(") == 2
    assert "if TYPE_CHECKING:\n    def scan(value: int): ..." in result
    assert "else:\n    def scan(value): ..." in result


def test_matching_guarded_declarations_merge_in_place():
    frozen = """\
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    def scan(value): ...
"""
    merged = """\
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    def scan(value: int): ...
"""

    result = merge_sources(frozen, merged)

    assert result.count("def scan(") == 1
    assert "if TYPE_CHECKING:\n    def scan(value: int): ..." in result


def test_identical_guard_text_does_not_match_a_different_frozen_binding():
    frozen = "from legacy import FLAG\nif FLAG:\n    def scan(value): ...\n"
    merged = "from config import FLAG\nif FLAG:\n    def scan(value: int): ...\n"

    assert merge_sources(frozen, merged) == frozen


@pytest.mark.parametrize("alternative", ["else", "elif EXTRA"])
def test_added_guard_branch_keeps_guard_and_annotation_imports(alternative: str):
    frozen = "if FLAG:\n    def scan(): ...\n"
    merged = f"""\
from machine import Pin
from config import EXTRA
if FLAG:
    def scan(): ...
{alternative}:
    def update(pin: Pin): ...
"""

    result = merge_sources(frozen, merged)

    assert "from machine import Pin\n" in result
    assert ("from config import EXTRA\n" in result) == (alternative == "elif EXTRA")
    assert f"{alternative}:\n    def update(pin: Pin): ..." in result
    assert result.count("def update(") == 1


def test_missing_guarded_apis_follow_frozen_method_rules():
    frozen = "class Device(Base):\n    status: int\n"
    merged = """\
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    def public_api() -> int: ...
class Device(Base):
    if TYPE_CHECKING:
        def update(self, value: int) -> None: ...
        def __init__(self, *args, **kwargs): ...
        def read(self, *args, **kwargs): ...
"""

    result = merge_sources(frozen, merged)

    assert "from typing import TYPE_CHECKING\n" in result
    assert "\nif TYPE_CHECKING:\n    def public_api() -> int: ..." in result
    assert "class Device(Base):\n    status: int\n    if TYPE_CHECKING:\n        def update(self, value: int) -> None: ..." in result
    assert "def __init__(" not in result
    assert "def read(" not in result


@pytest.mark.parametrize("default", ["", " = 1"])
def test_guarded_overloads_are_checked_and_copied_as_a_group(default: str):
    frozen = "def scan(value, retry: int = 1) -> int: ...\n"
    merged = f"""\
from typing import TYPE_CHECKING, overload
if TYPE_CHECKING:
    @overload
    def scan(value: int, retry: int = 1) -> int: ...
    @overload
    def scan(value: str, retry: int{default}) -> int: ...
"""

    result = merge_sources(frozen, merged)

    if default:
        assert result.count("def scan(") == 3
        assert (
            f"""\
if TYPE_CHECKING:
    @overload
    def scan(value: int, retry: int = 1) -> int: ...
    @overload
    def scan(value: str, retry: int{default}) -> int: ..."""
            in result
        )
        assert "else:\n    def scan(value, retry: int = 1) -> int: ..." in result
    else:
        assert result == frozen


def test_new_guard_import_is_inserted_before_the_guard():
    frozen = "def scan(value): ...\nif FLAG:\n    from legacy import Pin\n"
    merged = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    def scan(value: int): ...\n"

    result = merge_sources(frozen, merged)

    assert result.index("from typing import TYPE_CHECKING") < result.index("if TYPE_CHECKING:")


def test_unguarded_extra_enriches_frozen_guarded_declaration_without_lifting_it():
    frozen = """\
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    def scan(value): ...
"""
    merged = "def scan(value: int): ...\n"

    result = merge_sources(frozen, merged)

    assert result.count("def scan(") == 1
    assert "if TYPE_CHECKING:\n    def scan(value: int): ..." in result


def test_guarded_class_member_matching_frozen_member_is_merged_under_guard():
    frozen = """\
from typing import TYPE_CHECKING
class Device:
    def read(self): ...
"""
    merged = """\
from typing import TYPE_CHECKING
class Device:
    if TYPE_CHECKING:
        def read(self) -> int: ...
"""

    result = merge_sources(frozen, merged)

    assert result.count("def read(") == 2
    assert "if TYPE_CHECKING:\n        def read(self) -> int: ..." in result
    assert "else:\n        def read(self): ..." in result


def test_imports_keep_their_guards_and_re_exports():
    frozen = "import sys\n\ndef scan(pin, alias): ...\n"
    merged = """\
import sys
from typing import TYPE_CHECKING
from misc import Visible as Visible
if TYPE_CHECKING:
    from machine import Pin, Unused
if sys.version_info >= (3, 13):
    from modern import Alias
else:
    from legacy import Alias
def scan(pin: Pin, alias: Alias): ...
"""

    result = merge_sources(frozen, merged)

    assert result.index("import sys") < result.index("if sys.version_info")
    assert result.count("import sys") == 1
    assert result.index("from typing import TYPE_CHECKING") < result.index("if TYPE_CHECKING:")
    assert "if TYPE_CHECKING:\n    from machine import Pin\n" in result
    assert "    from modern import Alias\nelse:\n    from legacy import Alias\n" in result
    assert "from misc import Visible as Visible\n" in result


def test_untyped_merged_method_does_not_hide_inherited_one():
    frozen = "class Sub(Base):\n    x: int\n"
    merged = "class Sub(Base):\n    def __init__(self, *argv, **kwargs) -> None: ...\n    def run(self, *args, **kwargs): ...\n"
    assert merge_sources(frozen, merged) == frozen


def test_keeps_frozen_base_and_enriches_single_line_class():
    frozen = "class Sub(FrozenBase): ...\n"
    merged = "from other import DocBase\nclass Sub(DocBase): x: int\n"

    result = merge_sources(frozen, merged)

    assert "class Sub(FrozenBase):\n" in result
    assert "x: int" in result
    assert "DocBase" not in result


def test_copy_stubs_merges_frozen_into_merged(tmp_path: Path, mocker):
    config = FakeConfig(publish_path=tmp_path / "publish", stub_path=tmp_path / "stubs")
    mocker.patch("stubber.publish.stubpackage.CONFIG", config)
    for folder, source in (("merged", _MERGED), ("frozen", _FROZEN)):
        (config.stub_path / folder).mkdir(parents=True)
        (config.stub_path / folder / "neopixel.pyi").write_text(source, encoding="utf-8")
    builder = Builder("micropython-rp2-stubs", port="rp2", mpy_version="1.24.1")
    builder.stub_sources = [(StubSource.MERGED, Path("merged")), (StubSource.FROZEN, Path("frozen"))]

    builder.copy_stubs()

    result = (builder.package_path / "neopixel.pyi").read_text(encoding="utf-8")
    assert "pin: Pin, n: int, bpp: int = 3" in result
    assert "class NeoPixel(_NeoPixelBase):" in result
    assert "buf: Incomplete" in result
