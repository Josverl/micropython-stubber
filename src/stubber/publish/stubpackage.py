"""
Create a stub-only package for a specific
- version
- port
- board
of micropython


"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import libcst as cst
import keyring
import tenacity
from keyring.errors import KeyringError
from libcst import ParserSyntaxError
from libcst.helpers import get_full_name_for_node
from mpflash.basicgit import get_git_describe

from stubber.publish.helpers import get_module_docstring

from typing import NewType

import tomli_w
from mpflash.logger import log
from mpflash.versions import SET_PREVIEW, V_PREVIEW, clean_version
from packaging.version import Version, parse

from stubber.modcat import COMPLEMENTARY_FROZEN_MODULES, STDLIB_UMODULES, STUBS_COPY_FILTER, package_stub_destination
from stubber.publish.bump import bump_version
from stubber.publish.defaults import GENERIC_U, default_board
from stubber.publish.enums import PackageType, StubSource
from stubber.publish.merge_collision import merge_sources
from stubber.publish.pypi import Version, get_pypi_versions
from stubber.utils.config import CONFIG

Status = NewType("Status", Dict[str, Union[str, None]])
StubSources = List[Tuple[StubSource, Path]]


class _RemoveLegacySocketImport(cst.CSTTransformer):
    """Remove only the obsolete wildcard, leaving the enriched declarations intact."""

    def leave_ImportFrom(self, original_node: cst.ImportFrom, updated_node: cst.ImportFrom) -> cst.ImportFrom | cst.RemovalSentinel:
        if (
            not original_node.relative
            and isinstance(original_node.names, cst.ImportStar)
            and get_full_name_for_node(original_node.module) == "stdlib.socket"
        ):
            return cst.RemoveFromParent()
        return updated_node


class _RebasePackageImports(cst.CSTTransformer):
    """Keep relative imports pointing to the same modules when a flat stub becomes an initializer."""

    def leave_ImportFrom(self, original_node: cst.ImportFrom, updated_node: cst.ImportFrom) -> cst.ImportFrom:
        if original_node.relative:
            return updated_node.with_changes(relative=(cst.Dot(), *updated_node.relative))
        return updated_node


def _alternate_stub_layout(path: Path) -> "Path | None":
    """Return the other file layout for the same import, if there is one."""
    if path.name != "__init__.pyi":
        return path.with_suffix("") / "__init__.pyi"
    return path.parent.with_name(f"{path.parent.name}.pyi") if path.parent.name else None


def _readme_manifest_row(origin: str, path: Path) -> "str | None":
    try:
        with path.open(encoding="utf-8") as file:
            manifest = json.load(file)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        log.warning(f"Invalid stub manifest {path}: {exc}")
        return None

    firmware = manifest.get("firmware") if isinstance(manifest, dict) else None
    if not isinstance(firmware, dict) or not all(
        isinstance(firmware.get(key), str) and firmware[key] for key in ("family", "port", "version")
    ):
        log.warning(f"Invalid stub manifest {path}: missing firmware family, port, or version")
        return None

    board = firmware.get("board") or firmware.get("machine") or "-"
    if origin in ("Documentation", "Core"):
        board = "-"
    if not isinstance(board, str):
        log.warning(f"Invalid stub manifest {path}: board must be a string")
        return None
    try:
        version = clean_version(firmware["version"])
    except ValueError as exc:
        log.warning(f"Invalid stub manifest {path}: {exc}")
        return None
    fields = (origin, firmware["family"], firmware["port"], board, version)
    return " | ".join(field.replace("|", r"\|").replace("\n", " ") for field in fields)


def get_top_level_names(source: str) -> Set[str]:
    """
    Get names of top-level class/function/variable definitions from Python or stub source.
    Uses libcst so that comments, decorators and whitespace are preserved for callers that
    need to round-trip the code.
    """
    try:
        module = cst.parse_module(source)
    except ParserSyntaxError:
        return set()
    names: Set[str] = set()
    for stmt in module.body:
        # In libcst, async functions are cst.FunctionDef with .asynchronous set,
        # not a separate AsyncFunctionDef — so one isinstance check covers both.
        if isinstance(stmt, (cst.ClassDef, cst.FunctionDef)):
            names.add(stmt.name.value)
        elif isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                if isinstance(small, cst.Assign):
                    for target in small.targets:
                        if isinstance(target.target, cst.Name):
                            names.add(target.target.value)
                elif isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
                    names.add(small.target.value)
    return names


def append_new_definitions(target_path: Path, complement_path: Path) -> bool:
    """
    Append definitions from *complement_path* that do not yet exist in *target_path*.

    This is used for complementary frozen modules that extend a C-module.  Only new
    top-level class/function/variable definitions are added; existing definitions in
    the target are never modified or duplicated.

    Uses libcst for parsing so that all formatting, comments and decorators are fully
    preserved when extracting code fragments.

    Returns ``True`` if any definitions were appended, ``False`` otherwise.
    """
    try:
        target_source = target_path.read_text(encoding="utf-8")
        complement_source = complement_path.read_text(encoding="utf-8")
    except OSError as e:
        log.warning(f"Could not read stub file for complementary merge: {e}")
        return False

    target_names = get_top_level_names(target_source)

    try:
        module = cst.parse_module(complement_source)
    except ParserSyntaxError as e:
        log.warning(f"Could not parse complementary frozen stub {complement_path}: {e}")
        return False

    new_defs: List[str] = []
    for stmt in module.body:
        name: Optional[str] = None
        # In libcst, async functions are cst.FunctionDef with .asynchronous set,
        # not a separate AsyncFunctionDef — so one isinstance check covers both.
        if isinstance(stmt, (cst.ClassDef, cst.FunctionDef)):
            name = stmt.name.value
        elif isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                if isinstance(small, cst.Assign):
                    for t in small.targets:
                        if isinstance(t.target, cst.Name):
                            name = t.target.value
                            break
                elif isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
                    name = small.target.value
                if name:
                    break

        # Skip dunder names and anything already defined in the target
        if name and not name.startswith("__") and name not in target_names:
            # code_for_node preserves all formatting, decorators and inline comments
            new_defs.append(module.code_for_node(stmt))

    if new_defs:
        with open(target_path, "a", encoding="utf-8") as f:
            f.write("\n# Definitions below are from the frozen complementary module\n")
            for def_code in new_defs:
                f.write(def_code.rstrip("\n") + "\n\n")
        return True
    return False


class VersionedPackage:
    """
    Represents a versioned package.

    Attributes:
        package_name (str): The name of the package.
        mpy_version (str): The MicroPython version.

    Methods:
        __init__(self, package_name: str, mpy_version: str): Initializes a new instance of the VersionedPackage class.
        is_preview(self): Checks if the package is a preview version.
        pkg_version(self) -> str: Returns the version of the package.
        pkg_version(self, version: str) -> None: Sets the version of the package.
        get_prerelease_package_version(self, production: bool = False) -> str: Gets the next prerelease version for the package.
        get_next_package_version(self, prod: bool = False, rc=False) -> str: Gets the next version for the package.
        next_pkg_version(self, production: bool) -> str: Gets the next version for the package.
        bump(self, *, rc: int = 0) -> str: Bumps the postrelease version of the package.
    """

    def __init__(self, package_name: str, *, mpy_version: str):
        super().__init__()
        self.package_name: str = package_name
        self.mpy_version: str = mpy_version
        self._pkg_version: str = mpy_version

    def __str__(self) -> str:
        return f"{self.package_name}=={self.mpy_version}"

    def __repr__(self) -> str:
        # todo: use pkg_version to allow for comparing different versions of the same package
        return f"{self.package_name}=={self.mpy_version}"

    def __eq__(self, o: object) -> bool:
        return str(self) == str(o)

    def __hash__(self) -> int:
        return hash(str(self))

    @property
    def pkg_version(self) -> str:
        "return the version of the package"
        return self._pkg_version

    @pkg_version.setter
    def pkg_version(self, version: str) -> None:
        "set the version of the package"
        self._pkg_version = version

    def next_package_version(self, production: bool) -> str:
        # sourcery skip: assign-if-exp
        """Get the next version for the package"""
        if self.is_preview():
            return self._get_next_preview_package_version(production)
        else:
            return self._get_next_package_version(production)

    def is_preview(self):
        return self.mpy_version in SET_PREVIEW or V_PREVIEW in self.mpy_version

    def _get_next_preview_package_version(self, production: bool = False) -> str:
        """
        Get the next prerelease version for the package.
        this is used for preview versions of micropython (-preview, formerly known as 'latest')
        """
        rc = 1
        if not (describe := get_git_describe(CONFIG.mpy_path.as_posix())):
            return "99.99.99post99"
        # use versiontag and the number of commits since the last tag
        # "v1.19.1-841-g3446"
        # 'v1.20.0-dirty'
        # 'v1.22.0-preview-19-g8eb7721b4'
        parts = describe.split("-", 3)
        ver = parts[0]
        if len(parts) > 1:
            rc = parts[1] if parts[1].isdigit() else parts[2] if len(parts) > 2 and parts[2].isdigit() else 1
        rc = int(rc)
        base = bump_version(Version(ver), minor_bump=True) if parts[1] != V_PREVIEW else Version(ver)
        return str(bump_version(base, rc=rc))
        # raise ValueError("cannot determine next version number micropython")

    def _get_next_package_version(self, prod: bool = False, rc=False) -> str:
        """Get the next version for the package."""
        base = Version(self.pkg_version)
        if pypi_versions := get_pypi_versions(self.package_name, production=prod, base=base):
            # get the latest version from pypi
            self.pkg_version = str(pypi_versions[-1])
        else:
            # no published package found , so we start at base version then bump 1 post release
            self.pkg_version = Version(self.pkg_version).base_version
        return self.bump()

    def bump(self, *, rc: int = 0) -> str:
        """
        bump the postrelease version of the package, and write the change to disk
        if rc >= 1, the version is bumped to the specified release candidate
        """
        try:
            current = Version(self.pkg_version)
            assert isinstance(current, Version)
            # bump the version
            self.pkg_version = str(bump_version(post_bump=True, current=current, rc=rc))
        except Exception as e:  # pragma: no cover
            log.error(f"Error: {e}")
        return self.pkg_version


class Builder(VersionedPackage):
    """
    Builder class for creating and updating MicroPython stub packages.

    Args:
        package_name (str): The name of the package.
        mpy_version (str, optional): The version of MicroPython. Defaults to "0.0.1".
        port (str): The port for the package.
        board (str, optional): The board for the package. Defaults to GENERIC_U.
        description (str, optional): The description of the package. Defaults to "MicroPython stubs".
        stubs (Optional[StubSources], optional): The stub sources for the package. Defaults to None.

    Attributes:
        package_name (str): The name of the package.
        mpy_version (str): The version of MicroPython.
        port (str): The port for the package.
        board (str): The board for the package.
        description (str): The description of the package.
        stub_sources (Optional[StubSources]): The stub sources for the package.
        hash (None): The hash of all the files in the package.
        stub_hash (None): The hash of the stub files.

    Properties:
        package_path (Path): The package path based on the package name and version, relative to the publish folder.
        toml_path (Path): The path to the `pyproject.toml` file.
        pyproject (Union[Dict[str, Any], None]): The parsed pyproject.toml or None.

    Methods:
        create_update_pyproject_toml(): Create or update/overwrite a `pyproject.toml` file.
        check(): Check if the package is valid.
        clean(): Remove the stub files from the package folder.
        copy_stubs(): Copy files from all listed stub folders to the package folder.
        update_package_files(): Update the stub-only package for a specific version of MicroPython.
        write_package_json(): Write the package.json file to disk.
        to_dict(): Return the package as a dict to store in the jsondb.
        from_dict(json_data: Dict): Load the package from a dict (from the jsondb).
        calculate_hash(include_md: bool = True): Create a SHA1 hash of all files in the package.
        update_hashes(): Update the package hashes.
        is_changed(include_md: bool = True): Check if the package has changed.
    """

    # BUF_SIZE is totally arbitrary,
    BUF_SIZE = 65536 * 16  # lets read stuff in 16 x 64kb chunks!

    def __init__(
        self,
        package_name: str,
        *,
        mpy_version: str = "0.0.1",
        port: str,
        board: str = GENERIC_U,
        variant: Optional[str] = None,
        description: str = "MicroPython stubs",
        stub_sources: Optional[StubSources] = None,
        # json_data: Optional[Dict[str, Any]] = None,
    ):  #  port: str, board: str
        super().__init__(package_name=package_name, mpy_version=mpy_version)
        self._publish = True  # intended for publishing
        self.package_name = package_name
        self.mpy_version = mpy_version
        self.port = port
        self.board = board
        self.variant = variant or ""
        self.description = description
        self.stub_sources = stub_sources or []
        self.hash = None  # intial hash
        """Hash of all the files in the package"""
        self.stub_hash = None  # intial hash
        """Hash of all .pyi files"""
        self._copied_stub_sources: Dict[Path, Path] = {}

    @property
    def package_path(self) -> Path:
        "package path based on the package name and version and relative to the publish folder"
        parts = self.package_name.split("-")
        parts[1:1] = [clean_version(self.mpy_version, flat=True)]
        return CONFIG.publish_path / "-".join(parts)

    @property
    def toml_path(self) -> Path:
        "the path to the `pyproject.toml` file"
        # todo: make sure this is always relative to the root path
        return self.package_path / "pyproject.toml"

    # -----------------------------------------------
    @property
    def pyproject(self) -> Union[Dict[str, Any], None]:
        "parsed pyproject.toml or None"
        pyproject = None
        _toml = self.toml_path
        if (_toml).exists():
            log.debug(f"Load pyproject from {_toml}")
            try:
                with open(_toml, "rb") as f:
                    pyproject = tomllib.load(f)
            except tomllib.TOMLDecodeError as e:
                log.error(f"Could not load pyproject.toml file {e}")
        return pyproject

    @pyproject.setter
    def pyproject(self, pyproject: Dict) -> None:
        # check if the result is a valid toml file
        try:
            tomllib.loads(tomli_w.dumps(pyproject))
        except tomllib.TOMLDecodeError as e:
            print("Could not create a valid TOML file")
            raise (e)
        # make sure parent folder exists
        _toml = self.toml_path
        (_toml).parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(_toml, "wb") as output:
                tomli_w.dump(pyproject, output)
        except OSError as e:
            log.error(e)
            log.debug(repr(_toml))

    # -----------------------------------------------
    def create_update_pyproject_toml(self) -> None:
        """
        create or update/overwrite a `pyproject.toml` file by combining a template file
        with the given parameters.
        """
        raise NotImplementedError("create_update_pyproject_toml not implemented")

    # -----------------------------------------------

    def check(self) -> bool:
        """Check if the package is valid, to be implemented by the subclass"""
        return True

    def clean(self) -> None:
        """
        Remove the stub files from the package folder

        This is used before update the stub package, to avoid lingering stub files,
        and after the package has been built, to avoid needing to store files multiple times.

        `.gitignore` cannot be used as this will prevent poetry from processing the files.
        """
        # remove all *.py and *.pyi files in the folder
        for wc in ["*.py", "*.pyi", "modules.json"]:
            for f in (self.package_path).rglob(wc):
                f.unlink()

    def copy_stubs(self) -> None:
        """
        Copy files from all listed stub folders to the package folder
        the order of the stub folders is relevant as "last copy wins",
        except for frozen stubs, which are merged with an earlier stub of the same module.
        A module/package layout collision uses the package initializer so submodules remain importable.

         - 1 - Copy all firmware stubs (or merged) to the package folder
         - 2 - copy the remaining stubs to the package folder
         - 3 - remove *.py files from the package folder
        """
        try:
            self._copied_stub_sources.clear()
            # Check if all stub source folders exist
            for stub_type, src_path in self.stub_sources:
                if not (CONFIG.stub_path / src_path).exists():
                    raise FileNotFoundError(f"Could not find stub source folder {CONFIG.stub_path / src_path}")

            # 1 - Copy  the stubs to the package, directly in the package folder (no folders)
            # for stub_type, fw_path in [s for s in self.stub_sources]:
            for n in range(len(self.stub_sources)):
                stub_type, src_path = self.stub_sources[n]
                try:
                    log.debug(f"Copy {stub_type:<20} from {src_path}")
                    self.copy_folder(stub_type, src_path)
                except FileExistsError:
                    raise
                except OSError as e:
                    if stub_type != StubSource.FROZEN:
                        raise FileNotFoundError(f"Could not find stub source folder {src_path}") from e
                    else:
                        log.debug(f"Error copying stubs from : {CONFIG.stub_path / src_path}, {e}")
        finally:
            # 3 - clean up a little bit
            # delete all the .py files in the package folder if there is a corresponding .pyi file
            for f in self.package_path.rglob("*.py"):
                if f.with_suffix(".pyi").exists():
                    f.unlink()
            self.update_umodules()

    def update_umodules(self):
        """
        Replace the STDLIB umodules with a simple import statement
        in order to allow the typecheckers to resovle the stdlib modules in the usual stdlib location.
        """
        for f in self.package_path.rglob("*.pyi"):
            if f.stem in STDLIB_UMODULES:
                # read the docstring of the module
                docstring = get_module_docstring(f) or ""
                comment = "# import module from stdlib/module"
                # replace the file with a simple import statement
                f.write_text(f'"""\n{docstring}\n"""\n{comment}\nfrom {f.stem[1:]} import *')

    def copy_folder(self, stub_type: StubSource, src_path: Path):
        Path(self.package_path).mkdir(parents=True, exist_ok=True)
        for item in (CONFIG.stub_path / src_path).rglob("*.pyi"):
            if item.is_file():
                # filter the 'poorly' decorated files
                if stub_type in STUBS_COPY_FILTER and (
                    item.stem in STUBS_COPY_FILTER[stub_type] or item.parent.name in STUBS_COPY_FILTER[stub_type]
                ):
                    # Check if this is a complementary frozen module that extends a C-module.
                    # If so, append its unique definitions to the existing stub rather than skipping.
                    if stub_type == StubSource.FROZEN:
                        # The frozen path structure is: {family}-{ver}-frozen/{port}/{board}/
                        # so parts[-2] is the port name (e.g. "esp32").
                        port = src_path.parts[-2] if len(src_path.parts) >= 2 else ""
                        if port in COMPLEMENTARY_FROZEN_MODULES and item.stem in COMPLEMENTARY_FROZEN_MODULES[port]:
                            target = Path(self.package_path) / item.relative_to(CONFIG.stub_path / src_path)
                            if target.exists():
                                log.debug(f"Merging complementary frozen stub {item.name} into {target.name}")
                                if append_new_definitions(target, item):
                                    log.info(f"Appended new definitions from frozen {item.name} (port: {port})")
                            else:
                                # Target doesn't exist yet; copy frozen stub as-is
                                target.parent.mkdir(parents=True, exist_ok=True)
                                target.write_bytes(item.read_bytes())
                                log.trace(f"Copied complementary frozen stub {item} to {target}")
                            continue
                    log.trace(f"Skipping {item.name}")
                    continue

                self._copy_stub(item, item.relative_to(CONFIG.stub_path / src_path), stub_type)

    def _copy_stub(self, item: Path, relative_path: Path, stub_type: StubSource) -> None:
        """Copy or merge one stub, detecting both file-path and import-path collisions."""
        destination = package_stub_destination(relative_path)
        previous_destination = destination
        alternate = _alternate_stub_layout(destination)
        if destination not in self._copied_stub_sources and alternate is not None and alternate in self._copied_stub_sources:
            previous_destination = alternate
            if alternate.name == "__init__.pyi":
                destination = alternate

        target = self.package_path / destination
        previous_target = self.package_path / previous_destination
        previous_source = self._copied_stub_sources.get(previous_destination)
        if previous_source is not None and previous_source not in (relative_path, _alternate_stub_layout(relative_path)):
            raise FileExistsError(f"Cannot copy stub {item}: install target {target} already exists from source path {previous_source}")
        contents = item.read_bytes()
        moved = destination.name == "__init__.pyi" and relative_path.name != "__init__.pyi"
        try:
            if moved:
                contents = cst.parse_module(contents).visit(_RebasePackageImports()).bytes
            if stub_type == StubSource.FROZEN and previous_source is not None:
                previous = previous_target.read_bytes()
                if previous_destination != destination:
                    previous = cst.parse_module(previous).visit(_RebasePackageImports()).bytes
                contents = merge_sources(contents.decode("utf-8"), previous.decode("utf-8")).encode("utf-8")
                log.debug(f"Merged colliding frozen stub {item} into {target}")
        except ParserSyntaxError as e:
            if moved or previous_destination != destination:
                raise ValueError(f"Cannot merge the two layouts for {target}: {item} and {previous_target}") from e
            log.warning(f"Could not merge {item} into {previous_target}: {e}")
        # The shared stdlib no longer ships socket; after relocation, the legacy import points back to this stub.
        if destination != relative_path and relative_path in (Path("socket.pyi"), Path("socket/__init__.pyi")):
            contents = cst.parse_module(contents).visit(_RemoveLegacySocketImport()).bytes
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
        if previous_destination != destination:
            previous_target.unlink()
            del self._copied_stub_sources[previous_destination]
        self._copied_stub_sources[destination] = relative_path
        log.trace(f"Copied {item} to {target}")

    def update_package_files(self) -> None:
        """
        Update the stub-only package for a specific version of micropython
         - cleans the package folder
         - copies the stubs from the list of stubs.
         - creates/updates the readme and the license file
        """
        # create the package folder
        self.package_path.mkdir(parents=True, exist_ok=True)
        self.clean()  # Delete any previous *.py? files
        self.copy_stubs()
        self.create_readme()
        self.create_license()

    def write_package_json(self) -> None:
        """write the package.json file to disk"""
        # make sure folder exists
        if not self.package_path.exists():
            self.package_path.mkdir(parents=True, exist_ok=True)
        # write the json to a file
        with open(self.package_path / "package.json", "w") as f:
            json.dump(self.to_dict(), f, indent=4)

    def to_dict(self) -> dict:
        """return the package as a Dict[str,str] to store in the db

        need to simplify some of the Objects to allow serialization to json
        - stub_sources
            List[Tuple[StubSource, Path]] -> List[List[str, str]]  # convert
            the paths to posix paths
        - the version (semver) to a string
        - toml file to list of lines

        """
        return {
            "name": self.package_name,
            "mpy_version": self.mpy_version,
            "publish": self._publish,
            "pkg_version": str(self.pkg_version),
            "path": self.package_path.name,  # only store the folder name , as it is relative to the publish folder
            "stub_sources": json.dumps([(name, Path(path).as_posix()) for (name, path) in self.stub_sources]),
            "description": self.description,
            "hash": self.hash,
            "stub_hash": self.stub_hash,
            "port": self.port,
            "board": self.board,
            "variant": "",  # TODO: get the variant
            "package_type": str(self.package_type),
        }

    def from_dict(self, json_data: Dict) -> None:
        """load the package from a dict (from the db)"""
        self.package_name = json_data["name"]
        # self.package_path = Path(json_data["path"])
        self.description = json_data["description"]
        self.mpy_version = json_data["mpy_version"]
        self._publish = json_data["publish"]
        self.hash = json_data["hash"]
        self.stub_hash = json_data["stub_hash"]
        self.port = json_data["port"]
        self.board = json_data["board"]
        self.variant = json_data["variant"]
        # Restore the build backend that was used when this package was originally
        # built/published.  Old DB rows won't have the key; fall back to
        # inferring from the on-disk pyproject.toml so the wrong builder is
        # never applied to an existing file.
        try:
            stored_type = json_data["package_type"]
        except (KeyError, IndexError):
            stored_type = None
        # Hatch is the default going forward. Never convert a package that is
        # already hatch on disk back to poetry, even when the stored DB value is
        # still 'poetry' (there is never a need to go from hatch back to poetry).
        inferred_type = self._infer_package_type()
        if inferred_type == PackageType.HATCH:
            self.package_type = PackageType.HATCH
        elif stored_type:
            self.package_type = PackageType(stored_type)
        else:
            self.package_type = inferred_type

        # create folder
        if not self.package_path.exists():
            self.package_path.mkdir(parents=True, exist_ok=True)
        #  create the pyproject.toml file
        self.create_update_pyproject_toml()
        # set pkg version after creating the toml file
        self.pkg_version = json_data["pkg_version"]
        self.stub_sources = []
        for name, path in json.loads(json_data["stub_sources"]):
            if path.startswith("stubs/"):
                path = path.replace("stubs/", "")
            self.stub_sources.append((name, Path(path)))

    def calculate_hash(self, include_md: bool = True) -> str:
        # sourcery skip: reintroduce-else, swap-if-else-branches, use-named-expression
        """
        Create a SHA1 hash of all files in the package, excluding the pyproject.toml file itself.
        the hash is based on the content of the .py/.pyi and .md files in the package.
        if include_md is False , the .md files are not hased, allowing the files in the packeges to be compared simply
        As a single hash is created across all files, the files are sorted prior to hashing to ensure that the hash is stable.

        Note: A changed hash will not indicate which of the files in the package have been changed.
        """
        file_hash = hashlib.sha1()
        # Stubs Only
        files = list((self.package_path).rglob("**/*.pyi"))
        if include_md:
            files += (
                [self.package_path / "LICENSE.md"] + [self.package_path / "README.md"]
                # do not include [self.toml_file]
            )
        for file in sorted(files):
            try:
                # retry on file not found
                self.add_file_hash(file, file_hash)
            except FileNotFoundError:
                log.warning(f"File not found {file}")
                # ignore file not found errors to allow the hash to be created WHILE GIT / VIRUS SCANNERS HOLD LINGERING FILES
        return file_hash.hexdigest()

    @tenacity.retry(wait=tenacity.wait_fixed(0.2), stop=tenacity.stop_after_attempt(3))
    def add_file_hash(self, file, file_hash):
        """
        Adds the hash of a file to the given file hash object.
        If an error occurs, the file is retried up to 3 times with a 0.2 second delay

        Args:
            file (str): The path to the file.
            file_hash (hashlib._Hash): The file hash object to update.

        Returns:
            None
        """
        with open(file, "rb") as f:
            while True:
                if data := f.read(Builder.BUF_SIZE):
                    file_hash.update(data)
                else:
                    break

    def update_hashes(self, ret=False) -> None:
        """Update the package hashes. Resets is_changed() to False"""
        self.hash = self.calculate_hash()
        self.stub_hash = self.calculate_hash(include_md=False)

    def is_changed(self, include_md: bool = True) -> bool:
        """Check if the package has changed, based on the current and the stored hash.
        The default checks the hash of all files, including the .md files.
        """
        current = self.calculate_hash(include_md=include_md)
        stored = self.hash if include_md else self.stub_hash
        log.trace(f"changed = {self.hash != current} | Stored: {stored} | Current: {current}")
        return stored != current

    def create_license(self) -> None:
        """
        Create a license file for the package
         - copied from the template license file
        """
        # copy the license file from the template to the package folder
        # option : append other license files
        shutil.copy(CONFIG.template_path / "LICENSE.md", self.package_path)

    def create_readme(self) -> None:
        """
        Create a readme file for the package
         - based on the template readme file
         - with a list of all included stub folders added to it (not the individual stub-files)
        """
        # read the readme file and update the version and description
        with open(CONFIG.template_path / "README.md", "r", encoding="utf-8") as f:
            TEMPLATE_README = f.read()

        rows = []
        for stub_type, folder in self.stub_sources:
            source_path = CONFIG.stub_path / folder
            if stub_type in (StubSource.MERGED, StubSource.FIRMWARE):
                firmware_path = source_path / "firmware_stubs.json"
                if stub_type == StubSource.FIRMWARE and not firmware_path.exists():
                    firmware_path = source_path / "modules.json"
                manifests = [("Firmware", firmware_path), ("Documentation", source_path / "doc_stubs.json")]
            elif stub_type == StubSource.DOC:
                manifests = [("Documentation", source_path / "modules.json")]
            elif stub_type == StubSource.FROZEN:
                manifests = [("Frozen", source_path / "modules.json")]
            elif stub_type == StubSource.CORE:
                manifests = [("Core", source_path / "modules.json")]
            else:
                continue
            for origin, path in manifests:
                if row := _readme_manifest_row(origin, path):
                    rows.append(row)

        # Prettify this by merging with template text
        with open(self.package_path / "README.md", "w", encoding="utf-8") as f:
            f.write(f"# {self.package_name}\n\n")
            f.write(TEMPLATE_README)
            f.write("Included stubs:\n")
            for name, folder in self.stub_sources:
                f.write(f"* {name} from `stubs/{Path(folder).as_posix()}`\n")

            if rows:
                f.write("\n\norigin | Family | Port | Board | Version\n")
                f.write("-------|--------|------|-------|--------\n")
                f.write("\n".join(rows) + "\n")


class PoetryBuilder(Builder):
    """
    Build a package using Poetry
    """

    def __init__(
        self,
        package_name: str,
        *,
        port: str,
        mpy_version: str = "0.0.1",
        board: str = GENERIC_U,
        description: str = "MicroPython stubs",
        stub_sources: Optional[StubSources] = None,
        json_data: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(
            package_name=package_name,
            mpy_version=mpy_version,
            port=port,
            board=board,
            description=description,
            stub_sources=stub_sources,
        )

    # -----------------------------------------------
    # get and set the version of the package directly from the toml file
    @property
    def pkg_version(self) -> str:
        "return the version of the package"
        # read the version from the toml file
        _toml = self.toml_path
        if not _toml.exists():
            return self.mpy_version
        with open(_toml, "rb") as f:
            pyproject = tomllib.load(f)
        # read the version new pyproject format / old format /  self.mpy_version
        try:
            ver = pyproject["project"]["version"]
        except KeyError:
            try:
                ver = pyproject["tool"]["poetry"]["version"]
            except KeyError:
                ver = self.mpy_version
        return str(parse(ver)) if ver not in SET_PREVIEW else ver

    @pkg_version.setter
    def pkg_version(self, version: str) -> None:
        # sourcery skip: remove-unnecessary-cast
        "set the version of the package"
        if not isinstance(version, str):  # type: ignore
            version = str(version)
        # read the current file
        _toml = self.toml_path
        try:
            with open(_toml, "rb") as f:
                pyproject = tomllib.load(f)
            if "project" in pyproject:
                pyproject["project"]["version"] = version
            else:
                pyproject["tool"]["poetry"]["version"] = version
            # update the version in the toml file
            with open(_toml, "wb") as output:
                tomli_w.dump(pyproject, output)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"pyproject.toml file not found at {_toml}") from e

    # -----------------------------------------------

    def poetry_build(self) -> bool:
        """build the package by running `poetry build`"""
        return self.run_poetry(["build", "-vvv"])

    def poetry_publish(self, production: bool = False) -> bool:
        if not self._publish:
            log.warning(f"Publishing is disabled for {self.package_name}")
            return False
        # update the package info
        self.write_package_json()
        if production:
            log.debug("Publishing to PRODUCTION https://pypy.org")
            params = ["publish"]
        else:
            log.debug("Publishing to TEST-PyPi https://test.pypy.org")
            params = ["publish", "-r", "test-pypi"]
        r = self.run_poetry(params)
        print("")  # add a newline after the output
        return r

    def run_poetry(self, parameters: List[str]) -> bool:
        """Run a poetry commandline in the package folder.
        Note: this may write some output to the console ('All set!')
        """
        # check for pyproject.toml in folder
        if not (self.package_path / "pyproject.toml").exists():  # pragma: no cover
            log.error(f"No pyproject.toml file found in {self.package_path}")
            return False
        # todo: call poetry directly to improve error handling
        try:
            log.debug(f"poetry {parameters} starting")
            subprocess.run(
                ["poetry"] + parameters,
                cwd=self.package_path,
                check=True,
                # stdout=subprocess.PIPE,
                stdout=subprocess.PIPE,  # interestingly: errors on stdout , output on stderr .....
                universal_newlines=True,
                encoding="utf-8",
            )
            log.trace(f"poetry {parameters} completed")
        except (
            NotADirectoryError,
            FileNotFoundError,
        ) as e:  # pragma: no cover # InvalidVersion
            log.error("Exception on process, {}".format(e))
            return False
        except subprocess.CalledProcessError as e:  # pragma: no cover
            # Detect and log  error detection om upload
            #   UploadError
            #   HTTP Error 400: File already exists. See https://test.pypi.org/help/#file-name-reuse for more information.
            # TODO: how to return the state so it can be handled
            print()  # linefeed after output
            errors = [l for l in e.stdout.splitlines()[1:7] if "Error" in l]
            for e in errors:
                log.error(e)

            # log.error("Exception on process, {}".format(e))
            return False
        return True

    def check(self) -> bool:
        """check if the package is valid by running `poetry check`
        Note: this will write some output to the console ('All set!')
        """
        return self.run_poetry(["check", "-vvv"])

    def create_update_pyproject_toml(self) -> None:
        """
        create or update/overwrite a `pyproject.toml` file by combining a template file
        with the given parameters.
        and updating it with the pyi files included
        """
        if (self.toml_path).exists():
            # do not overwrite the version of a pre-existing file
            _pyproject = self.pyproject
            assert _pyproject is not None
            # clear out the packages section
            _pyproject["tool"]["poetry"]["packages"] = []

        else:
            # read the template pyproject.toml file from the template folder
            try:
                with open(CONFIG.template_path / "pyproject.toml", "rb") as f:
                    _pyproject = tomllib.load(f)
                # note: can be 'latest' which is not semver
                # _pyproject["tool"]["poetry"]["version"] = self.mpy_version
                _pyproject["project"]["version"] = self.mpy_version
            except FileNotFoundError as e:
                log.error(f"Could not find template pyproject.toml file {e}")
                raise (e)

        # update the dependencies section with stdlib-stubs for the same version
        major_minor = ".".join(self.mpy_version.split(".")[:2])
        try:
            _pyproject["project"]["dependencies"] = [f"micropython-stdlib-stubs  ~={major_minor}.0"]
        except KeyError:
            log.warning("Old style project section in pyproject.toml, not updated")
        # update the name , version and description of the package
        if "project" in _pyproject:
            _pyproject["project"]["name"] = self.package_name
            _pyproject["project"]["description"] = self.description
        else:
            _pyproject["tool"]["poetry"]["name"] = self.package_name
            _pyproject["tool"]["poetry"]["description"] = self.description

        # write out the pyproject.toml file
        self.pyproject = _pyproject

    def update_pyproject_stubs(self) -> int:
        "Add the stub files to the pyproject.toml file"
        _pyproject = self.pyproject
        assert _pyproject is not None, "No pyproject.toml file found"
        _pyproject["tool"]["poetry"]["packages"] = [
            {"include": p.relative_to(self.package_path).as_posix()} for p in sorted((self.package_path).rglob("*.pyi"))
        ]
        # write out the pyproject.toml file
        self.pyproject = _pyproject
        return len(_pyproject["tool"]["poetry"]["packages"])


class HatchBuilder(Builder):
    """
    Build a package using Hatchling (modern PEP 517 build backend).

    This builder uses ``hatch build`` / ``hatch publish`` to create and distribute
    stub-only packages.  The generated ``pyproject.toml`` uses ``hatchling`` as the
    build-system backend and stores the list of included ``.pyi`` files in
    ``[tool.hatch.build.targets.wheel] include``.
    """

    # Shared glob include list used for both the wheel and sdist build targets.
    STUB_INCLUDE_GLOBS = ["*.pyi", "**/*.pyi", "README.md", "LICENSE.md", "pyproject.toml"]

    def __init__(
        self,
        package_name: str,
        *,
        port: str,
        mpy_version: str = "0.0.1",
        board: str = GENERIC_U,
        description: str = "MicroPython stubs",
        stub_sources: Optional[StubSources] = None,
        json_data: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(
            package_name=package_name,
            mpy_version=mpy_version,
            port=port,
            board=board,
            description=description,
            stub_sources=stub_sources,
        )

    # -----------------------------------------------
    # get and set the version of the package directly from the toml file
    @property
    def pkg_version(self) -> str:
        "return the version of the package"
        _toml = self.toml_path
        if not _toml.exists():
            return self.mpy_version
        with open(_toml, "rb") as f:
            pyproject = tomllib.load(f)
        try:
            ver = pyproject["project"]["version"]
        except KeyError:
            ver = self.mpy_version
        return str(parse(ver)) if ver not in SET_PREVIEW else ver

    @pkg_version.setter
    def pkg_version(self, version: str) -> None:
        "set the version of the package"
        if not isinstance(version, str):  # type: ignore
            version = str(version)
        _toml = self.toml_path
        try:
            with open(_toml, "rb") as f:
                pyproject = tomllib.load(f)
            pyproject["project"]["version"] = version
            with open(_toml, "wb") as output:
                tomli_w.dump(pyproject, output)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"pyproject.toml file not found at {_toml}") from e

    # -----------------------------------------------

    def hatch_build(self) -> bool:
        """Build the package by running ``uv build`` (using the hatchling backend)."""
        return self.run_hatch(["build"])

    def hatch_publish(self, production: bool = False) -> bool:
        """Publish the package to PyPI or Test-PyPI using ``uv publish``."""
        if not self._publish:
            log.warning(f"Publishing is disabled for {self.package_name}")
            return False

        publish_env = os.environ.copy()
        if not publish_env.get("UV_PUBLISH_TOKEN"):
            try:
                token = keyring.get_password("pypi", "uv_publish")
            except KeyringError as exc:
                log.error(f"Could not read the PyPI token from keyring: {exc}")
                return False
            if not token:
                log.error(
                    "No PyPI token found. Set UV_PUBLISH_TOKEN or store one in keyring with service='pypi' and username='uv_publish'."
                )
                return False
            publish_env["UV_PUBLISH_TOKEN"] = token

        self.write_package_json()
        if production:
            log.debug("Publishing to PRODUCTION https://pypi.org")
            params = ["publish"]
        else:
            log.debug("Publishing to TEST-PyPI https://test.pypi.org")
            params = ["publish", "--publish-url", "https://test.pypi.org/legacy/"]
        r = self.run_hatch(params, env=publish_env)
        print("")  # add a newline after the output
        return r

    def run_hatch(self, parameters: List[str], env: Optional[Dict[str, str]] = None) -> bool:
        """Run a ``uv`` command-line (build/publish) in the package folder.

        The hatchling backend is declared in each package's ``pyproject.toml``; ``uv``
        drives the actual build/publish so no separate ``hatch`` executable is required.
        """
        if not (self.package_path / "pyproject.toml").exists():  # pragma: no cover
            log.error(f"No pyproject.toml file found in {self.package_path}")
            return False
        try:
            log.debug(f"uv {parameters} starting")
            subprocess.run(
                ["uv"] + parameters,
                cwd=self.package_path,
                check=True,
                env=env,
                stdout=subprocess.PIPE,
                universal_newlines=True,
                encoding="utf-8",
            )
            log.trace(f"uv {parameters} completed")
        except (NotADirectoryError, FileNotFoundError) as e:  # pragma: no cover
            log.error("Exception on process, {}".format(e))
            return False
        except subprocess.CalledProcessError as e:  # pragma: no cover
            print()
            errors = [l for l in e.stdout.splitlines()[1:7] if "Error" in l]
            for err in errors:
                log.error(err)
            return False
        return True

    def check(self) -> bool:
        """Check the package; hatchling has no explicit check command – returns True."""
        return (self.package_path / "pyproject.toml").exists()

    def create_update_pyproject_toml(self) -> None:
        """
        Create or update a ``pyproject.toml`` file for a hatchling-based package.

        When the file already exists it is updated in-place (version/name/description
        and the wheel include list are preserved).  When it does not yet exist a fresh
        copy is created from ``CONFIG.template_path / "pyproject_hatch.toml"``.
        """
        if (self.toml_path).exists():
            _pyproject = self.pyproject
            assert _pyproject is not None
            # Convert a legacy poetry pyproject.toml to hatch:
            # drop the poetry-specific configuration so the file lists are not duplicated ...
            if "tool" in _pyproject:
                _pyproject["tool"].pop("poetry", None)
            # A hatch package requires a [project] table (name/version/dependencies).
            # Older or partially-converted files may be missing it entirely; restore
            # it from the template so the package stays buildable and the version can
            # be written back later.
            if "project" not in _pyproject:
                try:
                    with open(CONFIG.template_path / "pyproject_hatch.toml", "rb") as f:
                        _template = tomllib.load(f)
                    _pyproject["project"] = _template.get("project", {})
                    _pyproject["project"]["version"] = self.mpy_version
                except FileNotFoundError as e:
                    log.error(f"Could not find hatch template pyproject.toml file {e}")
                    raise e
            # ... and make sure the build backend is hatchling (not poetry-core)
            _pyproject["build-system"] = {
                "requires": ["hatchling"],
                "build-backend": "hatchling.build",
            }
            # ensure the hatch target sections exist and clear the include list so
            # update_pyproject_stubs can repopulate it
            targets = _pyproject.setdefault("tool", {}).setdefault("hatch", {}).setdefault("build", {}).setdefault("targets", {})
            targets.setdefault("wheel", {})["include"] = list(self.STUB_INCLUDE_GLOBS)
            targets.setdefault("sdist", {})["include"] = list(self.STUB_INCLUDE_GLOBS)
        else:
            try:
                with open(CONFIG.template_path / "pyproject_hatch.toml", "rb") as f:
                    _pyproject = tomllib.load(f)
                _pyproject["project"]["version"] = self.mpy_version
            except FileNotFoundError as e:
                log.error(f"Could not find hatch template pyproject.toml file {e}")
                raise e

        # update the dependencies section with stdlib-stubs for the same version
        major_minor = ".".join(self.mpy_version.split(".")[:2])
        try:
            _pyproject["project"]["dependencies"] = [f"micropython-stdlib-stubs  ~={major_minor}.0"]
        except KeyError:
            log.warning("Old style project section in pyproject.toml, not updated")

        # update the name, version and description
        if "project" in _pyproject:
            _pyproject["project"]["name"] = self.package_name
            _pyproject["project"]["description"] = self.description

        self.pyproject = _pyproject

    def update_pyproject_stubs(self) -> int:
        """Ensure the wheel and sdist targets share the same glob include list."""
        _pyproject = self.pyproject
        assert _pyproject is not None, "No pyproject.toml file found"

        include_globs = list(self.STUB_INCLUDE_GLOBS)

        # Ensure the nested key hierarchy exists
        targets = _pyproject.setdefault("tool", {}).setdefault("hatch", {}).setdefault("build", {}).setdefault("targets", {})
        targets.setdefault("wheel", {})["include"] = include_globs
        targets.setdefault("sdist", {})["include"] = include_globs

        self.pyproject = _pyproject
        # report the number of stub files actually matched by the globs
        return len(list(self.package_path.rglob("*.pyi")))


class StubPackage(PoetryBuilder, HatchBuilder):
    """
    Create a stub-only package for a specific version , port and board of micropython

    properties:
        - toml_path - the path to the `pyproject.toml` file
        - package_path - the path to the folder where the package info will be stored ('./publish').
        - pkg_version - the version of the package as used on PyPi (semver). Is stored directly in the `pyproject.toml` file
        - pyproject - the contents of the `pyproject.toml` file

    methods:
        - from_json - load the package from json
        - to_json - return the package as json

        - create_update_pyproject_toml - create or update the `pyproject.toml` file
        - create_readme - create the readme file
        - create_license - create the license file
        - copy_stubs - copy the stubs to the package folder
        - update_included_stubs - update the included stubs in the `pyproject.toml` file
        - create_hash - create a hash of the package files

        - update_package_files - combines clean, copy, and create reeadme & updates
    """

    def __init__(
        self,
        package_name: str,
        port: str,
        *,
        board: str = GENERIC_U,
        version: str = "0.0.1",
        description: str = "MicroPython stubs",
        stub_sources: Optional[StubSources] = None,
        json_data: Optional[Dict[str, Any]] = None,
        package_type: Union[PackageType, str] = CONFIG.package_type,
    ):
        """
        Create a stub-only package for a specific version of micropython
        parameters:

            - package_name - the name of the package as used on PyPi
            - version - the version of the package as used on PyPi (semver)
            - description
            - stubs - a list of tuples (name, path) of the stubs to copy
            - json_data - Optional:  a json databse record that will be used to create the package from.
              When `json_data` is provided, the version, description and stubs parameters are ignored

        paths:
            ROOT_PATH - the root path of the project ('./')
            PUBLISH_PATH - root-relative path to the folder where the package info will be stored ('./publish').
            TEMPLATE_PATH - root-relative path to the folder where the template files are stored ('./publish/template').
            STUB_PATH - root-relative path to the folder where the stubs are stored ('./stubs').

        """
        super().__init__(
            package_name=package_name,
            mpy_version=clean_version(version, drop_v=True),  # Initial version
            port=port,
            board=board,
            description=description,
            stub_sources=stub_sources or [],
        )
        self.port = port
        self.board = board
        self.package_type: PackageType = PackageType(package_type) if isinstance(package_type, str) else package_type
        if json_data is not None:
            self.from_dict(json_data)
        else:
            # store essentials
            self.package_name = package_name
            self.description = description
            # self.mpy_version = clean_version(version, drop_v=True)  # Initial version

            self.create_update_pyproject_toml()

        self.status: Status = Status(
            {
                "result": "-",
                "name": self.package_name,
                "version": self.pkg_version,
                "error": None,
                "path": self.package_path.as_posix(),
            }
        )

    def _handle_firmware_source(self, fw_path: Path) -> Path:
        """Handle FIRMWARE source: prefer -merged stubs over bare firmware stubs."""
        if fw_path.name.endswith("-merged"):
            merged_path = fw_path
        else:
            merged_path = fw_path.with_name(f"{fw_path.name}-merged")

        if (CONFIG.stub_path / merged_path).exists():
            return merged_path
        return fw_path

    def _handle_frozen_source(self, fw_path: Path) -> Optional[Path]:
        """Handle FROZEN source: fallback to GENERIC folder if board specific doesn't exist."""
        if (CONFIG.stub_path / fw_path).exists():
            return fw_path

        generic_path = fw_path.with_name("GENERIC")
        if (CONFIG.stub_path / generic_path).exists():
            return generic_path

        return None  # No frozen stubs available

    def _handle_merged_source(self, fw_path: Path) -> Path:
        """Handle MERGED source: use default board folder instead of GENERIC if available."""
        if self.board.upper() != GENERIC_U:
            return fw_path

        # For GENERIC board, try to find default board folder
        family = fw_path.name.split("-")[0]
        default_path = Path(
            f"{family}-{clean_version(self.mpy_version, flat=True)}-{self.port}-{default_board(self.port, self.mpy_version)}-merged"
        )

        if (CONFIG.stub_path / default_path).exists():
            return default_path
        return fw_path

    def _handle_default_source(self, fw_path: Path) -> Path:
        """Handle default source types: return path as-is."""
        return fw_path

    def update_sources(self) -> StubSources:
        """
        Update the stub sources with optimized paths:
        - FIRMWARE: prefer -merged stubs over bare firmware stubs
        - FROZEN: fallback to GENERIC folder if board specific folder doesn't exist
        - MERGED: use default board folder instead of GENERIC if available
        """
        # Handler registry for different stub source types
        handlers = {
            StubSource.FIRMWARE: self._handle_firmware_source,
            StubSource.FROZEN: self._handle_frozen_source,
            StubSource.MERGED: self._handle_merged_source,
        }

        updated_sources = []

        for stub_type, fw_path in self.stub_sources:
            handler = handlers.get(stub_type, self._handle_default_source)
            updated_path = handler(fw_path)

            # Only add sources that have a valid path (FROZEN can return None)
            if updated_path is not None:
                updated_sources.append((stub_type, updated_path))

        return updated_sources

    # -----------------------------------------------
    # Package-type dispatchers – route to the right builder based on self.package_type
    # -----------------------------------------------

    def create_update_pyproject_toml(self) -> None:
        """Create or update ``pyproject.toml``, dispatching to the correct builder."""
        if self.package_type == PackageType.HATCH:
            HatchBuilder.create_update_pyproject_toml(self)  # type: ignore[arg-type]
        else:
            PoetryBuilder.create_update_pyproject_toml(self)

    def update_pyproject_stubs(self) -> int:
        """Add stub files to ``pyproject.toml``, dispatching to the correct builder."""
        if self.package_type == PackageType.HATCH:
            return HatchBuilder.update_pyproject_stubs(self)  # type: ignore[arg-type]
        return PoetryBuilder.update_pyproject_stubs(self)

    def check(self) -> bool:
        """Validate the package, dispatching to the correct builder."""
        if self.package_type == PackageType.HATCH:
            return HatchBuilder.check(self)  # type: ignore[arg-type]
        return PoetryBuilder.check(self)

    # -----------------------------------------------

    def update_distribution(self, production: bool) -> bool:
        """Update the package .pyi files, if all the sources are available"""
        log.debug(f"- Update {self.package_path.name}")
        log.trace(f"{self.package_path.as_posix()}")

        # check if the sources exist
        ok = self.are_package_sources_available()
        if not ok:
            log.debug(f"{self.package_name}: skipping as one or more source stub folders are missing")
            self.status["error"] = "Skipped, No stubs found."
            shutil.rmtree(self.package_path.as_posix())
            self._publish = False  # type: ignore
            return False
        try:
            # update to -merged and fallback to GENERIC
            self.stub_sources = self.update_sources()
            self.update_package_files()
            self.update_pyproject_stubs()
            # for a new package the version could be 'latest', which is not a valid semver, so update
            self.pkg_version = self.next_package_version(production)
            return self.check()
        except Exception as e:  # pragma: no cover
            log.error(f"{self.package_name}: {e}")
            self.status["error"] = str(e)
            return False

    def build_distribution(
        self,
        production: bool,  # PyPI or Test-PyPi - USED TO FIND THE NEXT VERSION NUMBER
        force=False,  # BUILD even if no changes
    ) -> bool:  # sourcery skip: default-mutable-arg, extract-duplicate-method, require-parameter-annotation
        """
        Build a package
        look up the previous package version in the dabase
            - update package files
            - build the wheels and sdist

        :param production: PyPI or Test-PyPi -
        :param force: BUILD even if no changes
        :return: True if the package was built
        """

        ok = self.update_distribution(production)
        self.status["version"] = self.pkg_version
        if not ok:
            log.debug(f"{self.package_name}: skip - Could not build/update package")
            if not self.status["error"]:
                self.status["error"] = "Could not build/update package"
            return False
        log.info(f"Build: {self.package_path.name}")

        # If there are changes to the package, then publish it
        if self.is_changed() or force:
            if force:
                log.info(f"Force build: {self.package_name} {self.pkg_version} ")
            else:
                log.info(f"Found changes to package sources: {self.package_name} {self.pkg_version} ")
                log.trace(f"Old hash {self.hash} != New hash {self.calculate_hash()}")
            # A change requires an update: migrate legacy poetry packages to hatch
            if self.package_type == PackageType.POETRY:
                log.info(f"Converting {self.package_name} from a poetry to a hatch package")
                self.package_type = PackageType.HATCH
                # remove the poetry pyproject.toml so a fresh hatch one is generated from the template
                if self.toml_path.exists():
                    self.toml_path.unlink()
                self.create_update_pyproject_toml()
                self.update_pyproject_stubs()
            #  Build the distribution files
            old_ver = self.pkg_version
            self.pkg_version = self.next_package_version(production)
            self.status["version"] = self.pkg_version
            # to get the next version
            log.debug(f"{self.package_name}: bump version for {old_ver} to {self.pkg_version} {'production' if production else 'test'}")
            self.write_package_json()
            log.trace(f"New hash: {self.package_name} {self.pkg_version} {self.hash}")
            if self.package_type == PackageType.HATCH:
                build_ok = self.hatch_build()
                build_tool = "Hatch"
            else:
                build_ok = self.poetry_build()
                build_tool = "Poetry"
            if build_ok:
                self.status["result"] = "Build OK"
            else:
                log.warning(f"{self.package_name}: skipping as build failed")
                self.status["error"] = f"{build_tool} build failed"
                return False
        return True

    def publish_distribution_ifchanged(
        self,
        db_conn: sqlite3.Connection,
        *,
        production: bool,  # PyPI or Test-PyPi
        build=False,  #
        force=False,  # publish even if no changes
        dry_run=False,  # do not actually publish
        clean: bool = False,  # clean up afterwards
    ) -> bool:  # sourcery skip: assign-if-exp, default-mutable-arg, extract-method, remove-unnecessary-else, require-parameter-annotation, swap-if-else-branches, swap-if-expression
        """
        Publish a package to PyPi
        look up the previous package version in the dabase, and only publish if there are changes to the package
        - change determied by hash across all files

        Build
            - update package files
            - build the wheels and sdist
        Publish
            - publish to PyPi
            - update database with new hash
        """
        log.info(f"Publish: {self.package_path.name}")
        # count .pyi files in the package
        filecount = len(list(self.package_path.rglob("*.pyi")))
        if filecount == 0:
            log.debug(f"{self.package_name}: starting build as no .pyi files found")
            build = True

        if build or force or self.is_changed():
            self.build_distribution(production=production, force=force)

        if not self._publish:
            log.debug(f"{self.package_name}: skip publishing")
            return False

        self.next_package_version(production=production)
        # Publish the package to PyPi, Test-PyPi or Github
        if self.is_changed():
            if self.mpy_version in SET_PREVIEW and production and not force:
                log.warning("version: `latest` package will only be available on Github, and not published to PyPi.")
                self.status["result"] = "Published to GitHub"
            else:
                return self.publish_distribution(dry_run, production, db_conn)
        elif force:
            return self.publish_distribution(dry_run, production, db_conn)
        else:
            log.info(f"No changes to package : {self.package_name} {self.pkg_version}")

        if clean:
            self.clean()
        return True

    def publish_distribution(
        self,
        dry_run: bool,
        production: bool,
        db_conn: sqlite3.Connection,
    ) -> bool:
        """
        Publishes the package to PyPi or Test-PyPi.

        Args:
            dry_run (bool): If True, performs a dry run without actually publishing.
            production (bool): If True, publishes to PyPi. If False, publishes to Test-PyPi.
            db: The database object to save the package state.

        Returns:
            bool: True if the publish was successful, False otherwise.
        """
        self.update_hashes()  # resets is_changed to False
        if not dry_run:
            if self.package_type == PackageType.HATCH:
                pub_ok = self.hatch_publish(production=production)
            else:
                pub_ok = self.poetry_publish(production=production)
        else:
            log.warning(f"{self.package_name}: Dry run, not publishing to {'' if production else 'Test-'}PyPi")
            pub_ok = True
        if not pub_ok:
            log.warning(f"{self.package_name}: Publish failed for {self.pkg_version}")
            self.status["error"] = "Publish failed"
            return False
        self.status["result"] = "Published to PyPi" if production else "Published to Test-PyPi"
        self.update_hashes()
        if dry_run:
            log.warning(f"{self.package_name}: Dry run, not saving to database")
        else:
            cursor = db_conn.cursor()

            d = self.to_dict()

            cursor.execute(
                """
                INSERT INTO packages (name, description, mpy_version, pkg_version, publish, stub_sources, path, hash, stub_hash, port, board, variant, package_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d["name"],
                    d["description"],
                    d["mpy_version"],
                    d["pkg_version"],
                    d["publish"],
                    d["stub_sources"],
                    d["path"],
                    d["hash"],
                    d["stub_hash"],
                    d["port"],
                    d["board"],
                    d["variant"],
                    d["package_type"],
                ),
            )

            # get the package state and add it to the database
            # db_conn.add(self.to_dict())
            db_conn.commit()
        return True

    def are_package_sources_available(self) -> bool:
        """
        Check if (all) the packages sources exist.
        """
        ok = True
        for stub_type, src_path in self.update_sources():
            if (CONFIG.stub_path / src_path).exists():
                continue
            if stub_type == StubSource.FROZEN:
                # not a blocking issue if there are no frozen stubs, perhaps this port/board does not have any
                continue
            # todo: below is a workaround for different types, but where is the source of this difference coming from?
            msg = (
                f"{self.package_name}: source '{stub_type.value}' not found: {CONFIG.stub_path / src_path}"
                if isinstance(stub_type, StubSource)  # type: ignore
                else f"{self.package_name}: source '{stub_type}' not found: {CONFIG.stub_path / src_path}"
            )
            self.status["error"] = msg
            log.debug(msg)
            ok = False
        return ok

    def _infer_package_type(self) -> PackageType:
        """
        Infer the build backend from the on-disk ``pyproject.toml``.

        This is used as a fallback when loading packages that were created before
        the ``package_type`` column was added to the database.  The heuristic is:

        * ``hatchling.build``  → :attr:`PackageType.HATCH`
        * anything else        → :attr:`PackageType.POETRY` (safe default)
        """
        if not self.toml_path.exists():
            return self.package_type  # keep whatever was set in __init__
        try:
            with open(self.toml_path, "rb") as f:
                _pyproject = tomllib.load(f)
            backend = _pyproject.get("build-system", {}).get("build-backend", "")
            if "hatchling" in backend:
                return PackageType.HATCH
        except Exception:
            pass
        return PackageType.POETRY
