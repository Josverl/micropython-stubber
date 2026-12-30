# sourcery skip: require-parameter-annotation, require-return-annotation
"""Test the package creation and manipulation"""

import json
from collections.abc import Iterable
from pathlib import Path
from zipfile import ZipFile

import pytest
from pytest_mock import MockerFixture

from stubber.publish.enums import StubSource
from stubber.publish.package import create_package, package_name
from stubber.publish.stubpackage import StubPackage

from .fakeconfig import FakeConfig

pytestmark = [pytest.mark.stubber]


# test generation of different package names
@pytest.mark.parametrize(
    "family, port, board, expected",
    [
        ("micropython", "esp32", "GENERIC", "micropython-esp32-stubs"),
        ("micropython", "esp32", "GENERIC_S3", "micropython-esp32-generic_s3-stubs"),
        ("micropython", "esp32", "generic", "micropython-esp32-stubs"),
        ("micropython", "esp32", "TINY", "micropython-esp32-tiny-stubs"),
        ("micropython", "esp32", "tiny", "micropython-esp32-tiny-stubs"),
    ],
)
def test_package_name(family, port, board, expected):
    x = package_name(family=family, port=port, board=board)
    assert x == expected


# test creating a package
# @pytest.mark.parametrize(
#     "version",
#     [
#         "v1.24.1",
#         # "v1.21.0",
#         # "v1.19.1",
#     ],
# )
@pytest.mark.parametrize(
    "version, port, board",
    [
        ("v1.24.1", "rp2", "RPI_PICO"),
        ("v1.24.1", "rp2", "RPI_PICOW"),
        ("v1.99.1", "rp2", "RPI_PICOW"),
        # ("esp32", "GENERIC"),
        # ("esp32", "GENERIC_S3"),
        # ("esp32", "UM_TINYPICO"),
        # ("stm32", "PYBV1"),
        # ("esp32", "generic"),
    ],
)
# CORE_STUBS
def test_create_package(tmp_path, pytestconfig, version, port, board, mocker, monkeypatch: pytest.MonkeyPatch):
    """ "
    test Create a new package with the DOC_STUBS type
    - test the different methods to manipulate the package on disk
    """
    publish_path = tmp_path / "publish"
    publish_path.mkdir(parents=True)

    stub_path = Path("./repos/micropython-stubs/stubs")
    template_path = pytestconfig.rootpath / "tests/publish/data/template"

    config = FakeConfig(
        publish_path=publish_path,
        stub_path=stub_path,
        template_path=template_path,
    )

    # setup mock to configure the config
    mocker.patch("stubber.publish.stubpackage.CONFIG", config)

    family = "micropython"
    pkg_name = f"foobar-{port}-{board.lower()}-stubs"

    package = create_package(
        pkg_name,
        mpy_version=version,
        family=family,
        port=port,
        board=board,
        # stub_source="./all-stubs",  # for debugging
    )
    assert isinstance(package, StubPackage)
    run_common_package_tests(package, pkg_name, publish_path=publish_path, stub_path=stub_path)

    assert len(package.stub_sources) == 3, "new package must have 3 stub sources"

    all_found = False
    for s in package.stub_sources:
        if not (stub_path / s[1]).exists():
            all_found = False
            break

    if all_found:
        # some extra checks
        updated_sources = package.update_sources()
        assert updated_sources
        assert len(updated_sources) == 3, "new package must still have 3 stub sources"


read_db_data = [
    {
        "name": "foo-bar-stubs",
        "port": "foo",
        "board": "GENERIC",
        "variant": "",
        "mpy_version": "1.18",
        "publish": True,
        "pkg_version": "1.18.post6",
        "path": "foo-v1_18-bar-stubs",
        "stub_sources": """[
            ["MCU stubs", "micropython-v1_17-stm32"],
            ["Frozen stubs", "micropython-v1_17-frozen/stm32/GENERIC"],
            ["Core Stubs", "cpython_core-pycopy"]
        ]""",
        "description": "foo bar stubs",
        "hash": "b09f9c819c9e98cbd9dfbc8158079146587e2d66",
        "stub_hash": "",
    },
    {
        "name": "foo-bar-stubs",
        "port": "foo",
        "board": "bar",
        "variant": "",
        "mpy_version": "1.18",
        "publish": True,
        "pkg_version": "1.18.post6",
        "path": "foo-v1_18-bar-stubs",
        "stub_sources": """[
            ["MCU stubs", "stubs/micropython-v1_17-stm32"],
            ["Frozen stubs", "stubs/micropython-v1_17-frozen/stm32/GENERIC"],
            ["Core Stubs", "stubs/cpython_core-pycopy"]
        ]""",
        "description": "foo bar stubs",
        "hash": "b09f9c819c9e98cbd9dfbc8158079146587e2d66",
        "stub_hash": "",
    },
    {
        "name": "foo-bar-stubs",
        "port": "foo",
        "board": "bar",
        "variant": "ota",
        "mpy_version": "1.18",
        "publish": True,
        "pkg_version": "1.18.post6",
        "path": "publish/foo-v1_18-bar-stubs",
        "stub_sources": """[
            ["MCU stubs", "micropython-v1_17-stm32"]
        ]""",
        "description": "foo bar stubs",
        "hash": "b09f9c819c9e98cbd9dfbc8158079146587e2d66",
        "stub_hash": "1234567890",
    },
]


@pytest.mark.parametrize("json", read_db_data)
@pytest.mark.mocked
def test_package_from_json(tmp_path, pytestconfig, mocker: MockerFixture, json):
    # setup test configuration
    config = FakeConfig(tmp_path=tmp_path, rootpath=pytestconfig.rootpath)
    mocker.patch("stubber.publish.stubpackage.CONFIG", config)

    mpy_version = "v1.18"
    pkg_name = "foo-bar-stubs"
    port = "foo"
    board = "bar"
    # todo: include stubs in the test data
    # note uses `stubs` relative to the stubs_folder
    package = StubPackage(pkg_name, port, board=board, version=mpy_version, json_data=json)
    assert isinstance(package, StubPackage)
    run_common_package_tests(
        package,
        pkg_name,
        config.publish_path,
        stub_path=config.stub_path,
        test_build=False,
    )


def create_synthetic_package(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    mocker: MockerFixture,
    sources: Iterable[tuple[StubSource, Path]],
) -> StubPackage:
    config = FakeConfig(
        publish_path=tmp_path / "publish",
        stub_path=tmp_path / "stubs",
        template_path=pytestconfig.rootpath / "tests/publish/data/template",
    )
    config.stub_path.mkdir(parents=True)
    mocker.patch("stubber.publish.stubpackage.CONFIG", config)
    return StubPackage(
        "micropython-rp2-stubs",
        port="rp2",
        board="RPI_PICO",
        version="v1.24.1",
        stub_sources=list(sources),
    )


def test_readme_uses_selected_source_manifests(tmp_path, pytestconfig, mocker):
    merged, frozen, core = Path("merged"), Path("frozen"), Path("core")
    package = create_synthetic_package(
        tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged), (StubSource.FROZEN, frozen), (StubSource.CORE, core)]
    )
    for source in (merged, frozen, core):
        (tmp_path / "stubs" / source).mkdir()
    manifests = {
        merged / "firmware_stubs.json": {"family": "micropython", "port": "rp2", "board": "RPI_PICO_W", "version": "1.29.0"},
        merged / "doc_stubs.json": {"family": "micropython", "port": "-", "version": "v1.29.0"},
        frozen / "modules.json": {"family": "micropython", "port": "rp2", "board": "GENERIC", "version": "v1.29.0"},
    }
    for path, firmware in manifests.items():
        (tmp_path / "stubs" / path).write_text(json.dumps({"firmware": firmware}), encoding="utf-8")
    (package.package_path / "firmware_stubs.json").write_text('{"firmware": {"family": "stale"}}', encoding="utf-8")

    package.update_package_files()

    readme = (package.package_path / "README.md").read_text(encoding="utf-8")
    assert "Firmware | micropython | rp2 | RPI_PICO_W | v1.29.0" in readme
    assert "Documentation | micropython | - | - | v1.29.0" in readme
    assert "Frozen | micropython | rp2 | GENERIC | v1.29.0" in readme
    assert "Core |" not in readme
    assert "stale" not in readme
    assert not (package.package_path / "doc_stubs.json").exists()


def test_readme_supports_legacy_firmware_and_independent_manifests(tmp_path, pytestconfig, mocker):
    firmware, doc, core = Path("firmware"), Path("doc"), Path("core")
    package = create_synthetic_package(
        tmp_path, pytestconfig, mocker, [(StubSource.FIRMWARE, firmware), (StubSource.DOC, doc), (StubSource.CORE, core)]
    )
    for source in (firmware, doc, core):
        (tmp_path / "stubs" / source).mkdir()
    (tmp_path / "stubs" / firmware / "modules.json").write_text(
        json.dumps({"firmware": {"family": "micropython", "port": "rp2", "machine": "Pico with RP2040", "version": "1.18"}}),
        encoding="utf-8",
    )
    (tmp_path / "stubs" / doc / "modules.json").write_text(
        json.dumps({"firmware": {"family": "micropython", "port": "-", "version": "v1.18"}}), encoding="utf-8"
    )
    (tmp_path / "stubs" / core / "modules.json").write_text(
        json.dumps({"firmware": {"family": "micropython", "port": "rp2", "version": "v1.18"}}), encoding="utf-8"
    )

    package.update_package_files()

    readme = (package.package_path / "README.md").read_text(encoding="utf-8")
    assert "Firmware | micropython | rp2 | Pico with RP2040 | v1.18" in readme
    assert "Documentation | micropython | - | - | v1.18" in readme
    assert "Core | micropython | rp2 | - | v1.18" in readme


def test_readme_omits_empty_table_and_warns_for_invalid_manifest(tmp_path, pytestconfig, mocker):
    merged = Path("merged")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged)])
    source = tmp_path / "stubs" / merged
    source.mkdir()
    (source / "doc_stubs.json").write_text("{invalid", encoding="utf-8")
    warning = mocker.patch("stubber.publish.stubpackage.log.warning")

    package.update_package_files()

    readme = (package.package_path / "README.md").read_text(encoding="utf-8")
    assert "origin | Family | Port | Board | Version" not in readme
    assert "Merged stubs from `stubs/merged`" in readme
    warning.assert_called_once()
    assert "doc_stubs.json" in str(warning.call_args)


def test_readme_renders_valid_manifest_when_another_is_missing_or_invalid(tmp_path, pytestconfig, mocker):
    merged, frozen = Path("merged"), Path("frozen")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged), (StubSource.FROZEN, frozen)])
    for source in (merged, frozen):
        (tmp_path / "stubs" / source).mkdir()
    (tmp_path / "stubs" / merged / "doc_stubs.json").write_text(
        json.dumps({"firmware": {"family": "micropython", "port": "-", "version": "v1.29.0"}}), encoding="utf-8"
    )
    (tmp_path / "stubs" / frozen / "modules.json").write_text('{"firmware": {}}', encoding="utf-8")
    warning = mocker.patch("stubber.publish.stubpackage.log.warning")

    package.update_package_files()

    readme = (package.package_path / "README.md").read_text(encoding="utf-8")
    assert "Documentation | micropython | - | - | v1.29.0" in readme
    assert "Firmware |" not in readme
    assert "Frozen |" not in readme
    warning.assert_called_once()
    assert "modules.json" in str(warning.call_args)


def test_stdlib_shadowing_stubs_use_canonical_layout(tmp_path, pytestconfig, mocker):
    source = Path("synthetic")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, source)])
    source_path = tmp_path / "stubs" / source
    (source_path / "html").mkdir(parents=True)
    (source_path / "time.pyi").write_text("def ticks_ms() -> int: ...\n")
    (source_path / "html" / "__init__.pyi").write_text("class HTMLParser: ...\n")
    (source_path / "html" / "parser.pyi").write_text("class Parser: ...\n")
    (source_path / "machine.pyi").write_text("class Pin: ...\n")

    package.copy_stubs()

    paths = {path.relative_to(package.package_path).as_posix() for path in package.package_path.rglob("*.pyi")}
    assert paths == {
        "machine.pyi",
        "stdlib/html/__init__.pyi",
        "stdlib/html/parser.pyi",
        "stdlib/time.pyi",
    }


@pytest.mark.parametrize("socket_path", ["socket.pyi", "socket/__init__.pyi"])
def test_relocated_socket_preserves_exports_without_self_import(tmp_path, pytestconfig, mocker, socket_path):
    source = Path("merged")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, source)])
    source_path = tmp_path / "stubs" / source
    socket_stub = source_path / socket_path
    socket_stub.parent.mkdir(parents=True)
    exports = b"from typing import Final\n\nSO_REUSEADDR: Final[int] = 4\n\nclass socket:\n    def read(self, size: int) -> bytes: ...\n"
    legacy_import = b"from stdlib.socket import *  # type: ignore\n"
    socket_stub.write_bytes(legacy_import + exports)
    (source_path / "usocket.pyi").write_bytes(b"from socket import *\n")

    package.copy_stubs()

    assert (package.package_path / "stdlib" / socket_path).read_bytes() == exports
    assert (package.package_path / "usocket.pyi").read_bytes() == b"from socket import *\n"
    assert socket_stub.read_bytes() == legacy_import + exports


@pytest.mark.parametrize("socket_path", ["socket.pyi", "socket/__init__.pyi"])
def test_relocated_socket_removes_self_import_after_frozen_merge(tmp_path, pytestconfig, mocker, socket_path):
    merged, frozen = Path("merged"), Path("frozen")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged), (StubSource.FROZEN, frozen)])
    for source in (merged, frozen):
        (tmp_path / "stubs" / source / socket_path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "stubs" / merged / socket_path).write_text("def connect(host: str) -> None: ...\n")
    (tmp_path / "stubs" / frozen / socket_path).write_text("from stdlib.socket import *\ndef connect(host): ...\n")

    package.copy_stubs()

    result = (package.package_path / "stdlib" / socket_path).read_text()
    assert "from stdlib.socket import *" not in result
    assert "def connect(host: str) -> None: ..." in result


def test_stdlib_shadowing_collision_is_actionable(tmp_path, pytestconfig, mocker):
    merged = Path("merged")
    core = Path("core")
    package = create_synthetic_package(
        tmp_path,
        pytestconfig,
        mocker,
        [(StubSource.MERGED, merged), (StubSource.CORE, core)],
    )
    (tmp_path / "stubs" / merged).mkdir(parents=True)
    (tmp_path / "stubs" / merged / "time.pyi").write_text("def ticks_ms() -> int: ...\n")
    (tmp_path / "stubs" / core / "stdlib").mkdir(parents=True)
    (tmp_path / "stubs" / core / "stdlib" / "time.pyi").write_text("def time() -> int: ...\n")

    with pytest.raises(FileExistsError, match=r"stdlib[/\\]time\.pyi already exists"):
        package.copy_stubs()


@pytest.mark.parametrize("frozen_package", [True, False])
def test_module_package_collision_merges_into_package_initializer(tmp_path, pytestconfig, mocker, frozen_package):
    merged, frozen = Path("merged"), Path("frozen")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged), (StubSource.FROZEN, frozen)])
    merged_root, frozen_root = (tmp_path / "stubs" / source for source in (merged, frozen))
    package_root = frozen_root if frozen_package else merged_root
    (package_root / "string").mkdir(parents=True)
    (package_root / "string" / "templatelib.pyi").write_text("class Template: ...\n", encoding="utf-8")

    module_root = merged_root if frozen_package else frozen_root
    module_root.mkdir()
    merged_path = merged_root / ("string.pyi" if frozen_package else "string/__init__.pyi")
    merged_path.write_text("def translate(s: str, map: dict[int, int]) -> str: ...\n", encoding="utf-8")
    frozen_path = frozen_root / ("string/__init__.pyi" if frozen_package else "string.pyi")
    frozen_path.write_text("def translate(s, map): ...\n", encoding="utf-8")

    package.copy_stubs()

    stdlib = package.package_path / "stdlib"
    assert not (stdlib / "string.pyi").exists()
    assert (stdlib / "string" / "__init__.pyi").read_text(encoding="utf-8") == "def translate(s: str, map: dict[int, int]) -> str: ...\n"
    assert (stdlib / "string" / "templatelib.pyi").read_text(encoding="utf-8") == "class Template: ...\n"


def test_flat_stub_moved_into_nested_package_rebases_relative_imports(tmp_path, pytestconfig, mocker):
    merged, frozen = Path("merged"), Path("frozen")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged), (StubSource.FROZEN, frozen)])
    merged_root, frozen_root = (tmp_path / "stubs" / source / "outer" for source in (merged, frozen))
    (merged_root / "inner").mkdir(parents=True)
    (frozen_root / "shared").mkdir(parents=True)
    (merged_root / "inner" / "__init__.pyi").write_text("def load() -> int: ...\n", encoding="utf-8")
    (frozen_root / "inner.pyi").write_text("from .shared import Thing as Thing\n", encoding="utf-8")
    (frozen_root / "shared" / "__init__.pyi").write_text("class Thing: ...\n", encoding="utf-8")

    package.copy_stubs()

    output = package.package_path / "outer"
    assert not (output / "inner.pyi").exists()
    assert (output / "inner" / "__init__.pyi").read_text(
        encoding="utf-8"
    ) == "from ..shared import Thing as Thing\ndef load() -> int: ...\n"


def test_core_override_keeps_package_layout_after_frozen_merge(tmp_path, pytestconfig, mocker):
    merged, frozen, core = Path("merged"), Path("frozen"), Path("core")
    package = create_synthetic_package(
        tmp_path, pytestconfig, mocker, [(StubSource.MERGED, merged), (StubSource.FROZEN, frozen), (StubSource.CORE, core)]
    )
    for source, relative, contents in (
        (merged, "string.pyi", "def translate(s: str) -> str: ...\n"),
        (frozen, "string/__init__.pyi", "def translate(s): ...\n"),
        (core, "string.pyi", "def translate(s: bytes) -> bytes: ...\n"),
    ):
        item = tmp_path / "stubs" / source / relative
        item.parent.mkdir(parents=True)
        item.write_text(contents, encoding="utf-8")

    package.copy_stubs()

    stdlib = package.package_path / "stdlib"
    assert not (stdlib / "string.pyi").exists()
    assert (stdlib / "string" / "__init__.pyi").read_text(encoding="utf-8") == "def translate(s: bytes) -> bytes: ...\n"


def test_copy_stubs_rejects_missing_source(tmp_path, pytestconfig, mocker):
    missing = Path("missing")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, missing)])

    with pytest.raises(FileNotFoundError, match=r"Could not find stub source folder.*missing"):
        package.copy_stubs()


@pytest.mark.integration
def test_hatch_wheel_contains_canonical_stdlib_payload_once(tmp_path, pytestconfig, mocker):
    source = Path("synthetic")
    package = create_synthetic_package(tmp_path, pytestconfig, mocker, [(StubSource.MERGED, source)])
    source_path = tmp_path / "stubs" / source
    source_path.mkdir(parents=True)
    (source_path / "time.pyi").write_text("def ticks_ms() -> int: ...\n")
    (source_path / "machine.pyi").write_text("class Pin: ...\n")

    package.copy_stubs()
    package.create_readme()
    package.create_license()
    assert package.update_pyproject_stubs() == 2
    assert package.hatch_build()

    wheels = list((package.package_path / "dist").glob("*.whl"))
    assert len(wheels) == 1
    with ZipFile(wheels[0]) as wheel:
        names = wheel.namelist()
    assert names.count("stdlib/time.pyi") == 1
    assert names.count("machine.pyi") == 1
    assert "time.pyi" not in names


def run_common_package_tests(package: StubPackage, pkg_name, publish_path: Path, stub_path: Path, test_build=True):
    # sourcery skip: no-long-functions
    "a series of tests to re-use for all packages"
    assert isinstance(package, StubPackage)
    assert package.package_name == pkg_name
    # Package path
    assert package.package_path.relative_to(publish_path), "package path should be relative to publish path"
    assert (package.package_path).exists()
    assert (package.package_path / "pyproject.toml").exists()
    # package path is all lowercase
    assert package.package_path.name == package.package_path.name.lower()

    assert len(package.stub_sources) >= 1

    # if stub_path.exists():
    #     for s in package.stub_sources:
    #         folder = stub_path / s[1]
    #         assert folder.is_dir(), "stub source should be folder"
    #         # assert folder.exists(), "stubs source should exists"
    #         assert not s[1].is_absolute(), "should be a relative path"

    # BOARD Name in frozen must be uppercase
    if src := [s for s in package.stub_sources if s[0] == StubSource.FROZEN]:
        board_name = src[0][1].name
        assert board_name == board_name.upper(), "BOARD Name in frozen must be uppercase"

    # update existing pyproject.toml
    package.create_update_pyproject_toml()
    assert (package.package_path / "pyproject.toml").exists()

    package.create_readme()
    assert (package.package_path / "README.md").exists()
    package.create_license()
    assert (package.package_path / "LICENSE.md").exists()

    new_version = package.bump()
    assert new_version
    assert isinstance(new_version, str)

    if not (stub_path.exists() and src and src[0][1].exists()):
        # withouth sources there is nothing to build
        return

    package.copy_stubs()
    filelist = list((package.package_path).rglob("*.py")) + list((package.package_path).rglob("*.pyi"))
    assert len(filelist) >= 1

    # do it all at once
    package.update_package_files()
    filelist = list((package.package_path).rglob("*.py")) + list((package.package_path).rglob("*.pyi"))
    assert len(filelist) >= 1

    package.update_pyproject_stubs()
    stubs_in_pkg = package.pyproject["tool"]["poetry"]["packages"]  # type: ignore
    assert len(stubs_in_pkg) >= 1

    packet_hash = package.calculate_hash()
    assert isinstance(packet_hash, str)
    assert len(packet_hash) > 30  # 41 bytes ?

    assert package.is_changed() == True

    result = package.check()
    assert result == True

    if test_build:
        built = package.poetry_build()
        assert built
        assert (package.package_path / "dist").exists(), "Distribution folder should exist"
        filelist = list((package.package_path / "dist").glob("*.whl")) + list((package.package_path / "dist").glob("*.tar.gz"))
        assert len(filelist) >= 2

    package.clean()
    filelist = list((package.package_path).rglob("*.py")) + list((package.package_path).rglob("*.pyi"))
    assert len(filelist) == 0
