import pytest

from stubber import merge_config, stubs_from_docs, umodules
from stubber.umodules import public_stub_names, write_umodule_stub


def test_public_stub_names_uses_explicit_all(tmp_path):
    stub = tmp_path / "module.pyi"
    stub.write_text(
        "__all__ = ['visible', '_explicit']\ndef visible() -> None: ...\ndef omitted() -> None: ...\n_explicit: int\n",
        encoding="utf-8",
    )

    assert public_stub_names(stub) == ["visible", "_explicit"]


@pytest.mark.parametrize("all_value", ["exports", "[1, 'visible']"])
def test_public_stub_names_falls_back_for_dynamic_or_non_string_all(tmp_path, all_value):
    stub = tmp_path / "module.pyi"
    stub.write_text(f"__all__ = {all_value}\ndef visible() -> None: ...\n_hidden: int\n", encoding="utf-8")

    assert public_stub_names(stub) == ["visible"]


def test_public_stub_names_collects_nested_declarations_and_deduplicates(tmp_path):
    stub = tmp_path / "module.pyi"
    stub.write_text(
        "import os as os\nfrom typing import Any as Any\nfrom typing import *\n"
        "left, (right, *rest) = 1, (2, [3])\nobj.field = 1\nitem: int\n"
        "async def fetch() -> None: ...\nclass Thing: ...\n"
        "if condition:\n    conditional: int\nelse:\n    alternative = 1\n"
        "try:\n    attempted = 1\nexcept Error:\n    handled = 1\nelse:\n    succeeded = 1\nfinally:\n    completed = 1\n"
        "match value:\n    case 1:\n        matched = 1\n"
        "left: int\n",
        encoding="utf-8",
    )

    assert public_stub_names(stub) == [
        "os",
        "Any",
        "left",
        "right",
        "rest",
        "item",
        "fetch",
        "Thing",
        "conditional",
        "alternative",
        "attempted",
        "succeeded",
        "completed",
        "handled",
        "matched",
    ]


def test_write_umodule_stub_reexports_public_surface(tmp_path):
    package = tmp_path / "time"
    package.mkdir()
    (package / "__init__.pyi").write_text(
        "from typing import Final\n"
        "from support import exported as exported\n"
        "EPOCH: Final[int]\n"
        "def time() -> float: ...\n"
        "class Clock: ...\n"
        "def _private() -> None: ...\n",
        encoding="utf-8",
    )

    target = write_umodule_stub(tmp_path, "time")

    assert target.read_text(encoding="utf-8") == (
        "# This umodule is a MicroPython reference to time\n"
        "from time import exported as exported\n"
        "from time import EPOCH as EPOCH\n"
        "from time import time as time\n"
        "from time import Clock as Clock\n"
    )


def test_write_umodule_stub_uses_package_stub_and_wildcard_fallback(tmp_path, mocker):
    warning = mocker.patch("stubber.umodules.log.warning", autospec=True)
    package = tmp_path / "json"
    package.mkdir()
    (package / "__init__.pyi").write_text("def loads(data: str) -> object: ...\n", encoding="utf-8")

    target = write_umodule_stub(tmp_path, "json")

    assert target.read_text(encoding="utf-8") == ("# This umodule is a MicroPython reference to json\nfrom json import loads as loads\n")
    fallback = write_umodule_stub(tmp_path, "missing")
    assert fallback.read_text(encoding="utf-8") == ("# This umodule is a MicroPython reference to missing\nfrom missing import *\n")
    warning.assert_called_once()


@pytest.mark.parametrize("relative_stub", ["array.pyi", "array/__init__.pyi"])
def test_write_umodule_stub_uses_configured_stdlib_without_warning(tmp_path, mocker, relative_stub):
    target = tmp_path / "merged"
    target.mkdir()
    publish = tmp_path / "custom-publish"
    canonical = publish / "micropython-stdlib-stubs" / "stdlib" / relative_stub
    canonical.parent.mkdir(parents=True)
    canonical.write_text("class Array: ...\n", encoding="utf-8")
    mocker.patch.object(umodules, "CONFIG", publish_path=publish)
    warning = mocker.patch("stubber.umodules.log.warning", autospec=True)

    alias = write_umodule_stub(target, "array")

    assert alias.read_text(encoding="utf-8") == (
        "# This umodule is a MicroPython reference to the stdlib module array\nfrom array import Array as Array\n"
    )
    warning.assert_not_called()


def test_write_umodule_stub_prefers_target_then_source_over_stdlib(tmp_path, mocker):
    target, source, publish = (tmp_path / name for name in ("target", "source", "publish"))
    stdlib = publish / "micropython-stdlib-stubs" / "stdlib"
    mocker.patch.object(umodules, "CONFIG", publish_path=publish)
    for folder, declaration in ((target, "Local"), (source, "Documented"), (stdlib, "Shared")):
        folder.mkdir(parents=True)
        (folder / "array.pyi").write_text(f"class {declaration}: ...\n", encoding="utf-8")

    alias = write_umodule_stub(target, "array", source_folder=source)
    assert alias.read_text(encoding="utf-8") == "# This umodule is a MicroPython reference to array\nfrom array import Local as Local\n"

    (target / "array.pyi").unlink()
    alias = write_umodule_stub(target, "array", source_folder=source)
    assert alias.read_text(encoding="utf-8") == (
        "# This umodule is a MicroPython reference to array\nfrom array import Documented as Documented\n"
    )


def test_recreate_umodules_replaces_package_alias(monkeypatch, tmp_path):
    (tmp_path / "os.pyi").write_text("def stat(path: str, /) -> object: ...\n", encoding="utf-8")
    old_alias = tmp_path / "uos"
    old_alias.mkdir()
    (old_alias / "__init__.pyi").write_text("from os import *\n", encoding="utf-8")
    monkeypatch.setattr(merge_config, "U_MODULES", ["os"])

    merge_config.recreate_umodules(tmp_path)

    assert not old_alias.exists()
    assert (tmp_path / "uos.pyi").read_text(encoding="utf-8") == (
        "# This umodule is a MicroPython reference to os\nfrom os import stat as stat\n"
    )


def test_recreate_umodules_uses_docstub_when_canonical_target_was_removed(monkeypatch, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    source = tmp_path / "source"
    package = source / "os"
    package.mkdir(parents=True)
    (package / "__init__.pyi").write_text("def stat(path: str, /) -> object: ...\n", encoding="utf-8")
    monkeypatch.setattr(merge_config, "U_MODULES", ["os"])

    merge_config.recreate_umodules(target, source_folder=source)

    assert (target / "uos.pyi").read_text(encoding="utf-8") == (
        "# This umodule is a MicroPython reference to os\nfrom os import stat as stat\n"
    )


def test_make_docstubs_writes_explicit_aliases(monkeypatch, tmp_path):
    package = tmp_path / "binascii"
    package.mkdir()
    (package / "__init__.pyi").write_text("def hexlify(data: bytes, /) -> bytes: ...\n", encoding="utf-8")
    monkeypatch.setattr(stubs_from_docs, "U_MODULES", ["binascii"])

    stubs_from_docs.make_docstubs(tmp_path, "v1.29.0", "1.29.0", ".pyi", [], clean_rst=True)

    assert (tmp_path / "ubinascii.pyi").read_text(encoding="utf-8") == (
        "# This umodule is a MicroPython reference to binascii\nfrom binascii import hexlify as hexlify\n"
    )


def test_merged_aliases_include_enriched_reexports(monkeypatch, tmp_path):
    from stubber.publish import merge_docstubs
    from stubber.publish.merge_docstubs import copy_and_merge_docstubs

    monkeypatch.setattr(merge_docstubs, "RM_MERGED", [])
    firmware = tmp_path / "firmware"
    firmware.mkdir()
    (firmware / "asyncio.pyi").write_text("class Event: ...\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "asyncio.pyi").write_text("from asyncio.core import run as run\n", encoding="utf-8")
    monkeypatch.setattr(merge_config, "U_MODULES", ["asyncio"])
    target = tmp_path / "merged"

    def enrich(*, target_folder, **kwargs):
        canonical = target_folder / "asyncio.pyi"
        with canonical.open("a", encoding="utf-8") as stub:
            stub.write("from asyncio.core import run as run\n")
        return 1

    monkeypatch.setattr(merge_docstubs, "enrich_folder", enrich)
    copy_and_merge_docstubs(firmware, target, docs)

    assert "from asyncio import run as run\n" in (target / "uasyncio.pyi").read_text(encoding="utf-8")


def test_docstub_aliases_include_reference_reexports(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from click.testing import CliRunner

    from stubber.commands import get_docstubs_cmd as command

    destination = tmp_path / "stubs"
    destination.mkdir()
    reference = tmp_path / "reference/micropython/asyncio"
    reference.mkdir(parents=True)
    (reference / "__init__.pyi").write_text("from asyncio.core import run as run\n", encoding="utf-8")

    def generate(rst_path, dst_path, *args, **kwargs):
        package = dst_path / "asyncio"
        package.mkdir(parents=True)
        (package / "__init__.pyi").write_text("class Event: ...\n", encoding="utf-8")
        write_umodule_stub(dst_path, "asyncio")

    monkeypatch.setattr(
        command,
        "CONFIG",
        SimpleNamespace(repo_path=tmp_path, mpy_path=tmp_path / "micropython", stub_path=destination),
    )
    monkeypatch.setattr(command.utils, "checkedout_version", lambda path: "v1.29.0")
    monkeypatch.setattr(command.git, "get_local_tag", lambda *args, **kwargs: "v1.29.0")
    monkeypatch.setattr(command, "generate_from_rst", generate)
    monkeypatch.setattr(command, "copy_type_modules", lambda *args: None)
    monkeypatch.setattr(command, "do_post_processing", lambda *args, **kwargs: None)
    monkeypatch.setattr(merge_config, "U_MODULES", ["asyncio"])

    result = CliRunner().invoke(command.cli_docstubs, ["--stub-path", str(destination), "--enrich"])

    assert result.exit_code == 0, result.output
    alias = destination / "micropython-v1_29_0-docstubs/uasyncio.pyi"
    assert "from asyncio import run as run\n" in alias.read_text(encoding="utf-8")
