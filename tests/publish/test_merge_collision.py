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
from machine import Pin
from typing_extensions import TypeAlias

_Color: TypeAlias = tuple[int, int, int]

def bitstream(*args, **kwargs) -> Incomplete: ...

class NeoPixel:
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
    assert "def __init__(self, pin: Pin, n: int, /, *, bpp: int = 3) -> None:" in result
    assert "def fill(self, pixel: _Color, /) -> None:" in result
    assert "ORDER: tuple = ()" in result
    # from the frozen stub
    assert result.startswith('"""Frozen module."""')
    assert '"""Frozen docstring."""' in result
    assert "buf: Incomplete" in result
    # only in the merged stub, including the imports they need
    assert "def bitstream(" in result
    assert "_Color: TypeAlias" in result
    assert "from machine import Pin" in result
    assert "from typing_extensions import TypeAlias" in result
    assert result.count("import Incomplete") == 1


@pytest.mark.parametrize(
    "merged",
    [
        "def scan(*args, **kwargs) -> Incomplete: ...\n",
        "def scan(rom) -> None: ...\n",
        # better typed, but drops a parameter
        "def scan(rom: int) -> None: ...\n",
    ],
)
def test_weaker_signature_does_not_replace_frozen(merged: str):
    frozen = "def scan(rom, retry: int = 1) -> None: ...\n"
    assert merge_sources(frozen, merged) == frozen


def test_untyped_merged_method_does_not_hide_inherited_one():
    frozen = "class Sub(Base):\n    x: int\n"
    merged = "class Sub(Base):\n    def __init__(self, *argv, **kwargs) -> None: ...\n    def run(self, *args, **kwargs): ...\n"
    assert merge_sources(frozen, merged) == frozen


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
    assert "pin: Pin, n: int, /" in result
    assert "buf: Incomplete" in result
