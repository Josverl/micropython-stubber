"""
Merge firmware stubs and docstubs into a single folder.
"""

import shutil
from pathlib import Path
from typing import List, Optional, Union

import libcst as cst
from mpflash.logger import log
from stubber.codemod.enrich import enrich_folder
from stubber.merge_config import RM_MERGED, recreate_umodules, remove_modules
from stubber.publish.candidates import board_candidates, filter_list, frozen_candidates, list_frozen_ports, best_matching_port, is_auto
from stubber.publish.defaults import GENERIC, GENERIC_L, default_board
from stubber.publish.pathnames import get_base, get_board_path, get_merged_path, get_frozen_board_path
from stubber.utils.config import CONFIG
from stubber.utils.post import format_stubs
from stubber.modcat import CP_REFERENCE_TO_DOCSTUB

PYSCRIPT_TOP_LEVEL_MODULES = {"_pyscript.pyi", "polyscript.pyi"}


def copy_missing_pyscript_stubs(source_path: Path, target_path: Path) -> int:
    """Copy PyScript reference files that are absent from firmware stubs."""
    copied = 0
    for source_file in source_path.rglob("*"):
        if not source_file.is_file():
            continue
        relative_path = source_file.relative_to(source_path)
        if relative_path.as_posix() in PYSCRIPT_TOP_LEVEL_MODULES:
            target_file = target_path / relative_path
        else:
            target_file = target_path / "pyscript" / relative_path
        if target_file.exists():
            continue
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, target_file)
        copied += 1
    return copied


def merge_all_docstubs(
    versions: Optional[Union[List[str], str]] = None,
    family: str = "micropython",
    ports: Optional[Union[List[str], str]] = None,
    boards: Optional[Union[List[str], str]] = None,
    clean: bool = True,
):
    """Merge docstubs and firmware stubs into merged stubs."""
    if versions is None:
        versions = [CONFIG.stable_version]
    if "stable" in versions:
        versions = [CONFIG.stable_version if v == "stable" else v for v in versions]
    if ports is None:
        ports = ["all"]
    if boards is None:
        boards = [GENERIC_L]
    if isinstance(versions, str):
        versions = [versions]
    if isinstance(ports, str):
        ports = [ports]
    if isinstance(boards, str):
        boards = [boards]

    candidates = list(board_candidates(versions=versions, family=family))
    candidates = filter_list(candidates, ports, boards)

    # Track whether we're using frozen candidates (fallback for out-of-tree boards)
    # and store the original board names to use in the output merged path
    using_frozen = False
    original_boards_map = {}  # Maps from generic candidate to original board name

    # Fallback: if no candidates found and a specific board was requested, try with GENERIC frozen stubs
    # This handles out-of-tree boards (e.g., PROMICRO_NRF52840) that are not in the official
    # MicroPython repository. Instead of failing, we fall back to GENERIC frozen board stubs for that port.
    # Only trigger for a concrete port + board request; never for 'all'/'auto', otherwise the literal
    # 'all' would be used as a board name and produce bogus '<port>-all-merged' folders.
    if not candidates and boards and boards != [GENERIC_L] and not is_auto(boards) and not is_auto(ports):
        requested_boards = boards if isinstance(boards, list) else [boards]
        # Check if any of the requested boards are not GENERIC variants
        if not all(b.lower() in {g.lower() for g in GENERIC} for b in requested_boards):
            # Out-of-tree boards may report a port name (e.g. 'nrf52') that is not a real
            # MicroPython port. Reduce each reported port to the best matching MicroPython
            # port (e.g. 'nrf52' -> 'nrf') so the GENERIC frozen stubs can be located.
            frozen_ports = []
            for p in ports:
                matched = best_matching_port(p, family=family)
                if matched and matched != p:
                    log.warning(f"Port '{p}' is not a known MicroPython port; using best matching port '{matched}' for frozen stubs")
                    frozen_ports.append(matched)
                else:
                    frozen_ports.append(matched or p)
            log.warning(
                f"No board-specific frozen stubs found for board(s): {requested_boards}. "
                f"Falling back to GENERIC frozen board stubs for port(s): {frozen_ports}"
            )
            # Retry with GENERIC frozen stubs for the same port and version
            candidates = list(frozen_candidates(versions=versions, family=family, ports=frozen_ports, boards=GENERIC_L))
            candidates = filter_list(candidates, frozen_ports, [GENERIC_L])
            # Map each candidate to the original board name so we can use it in the output path
            for candidate in candidates:
                original_boards_map[id(candidate)] = requested_boards[0] if requested_boards else GENERIC_L
            using_frozen = True

    if not candidates:
        log.error("No candidates found")
        return

    log.info(f"checking {len(candidates)} possible board candidates")
    merged = 0
    for candidate in candidates:
        # For frozen fallback, restore the original board name for the output merged path
        original_board = original_boards_map.get(id(candidate))
        if original_board:
            candidate_for_path = dict(candidate)  # Copy to avoid modifying original
            candidate_for_path["board"] = original_board
            log.debug(f"Using original board name '{original_board}' for merged path (source: GENERIC frozen stubs)")
        else:
            candidate_for_path = candidate

        # use the default board for the port
        if candidate["board"] in GENERIC:
            candidate["board"] = default_board(port=candidate["port"], version=candidate["version"])
        # check if we have firmware stubs for this version and port
        doc_path = CONFIG.stub_path / f"{get_base(candidate)}-docstubs"
        # src and dest paths - use frozen path if using frozen candidates
        if using_frozen:
            board_path = get_frozen_board_path(candidate)
            log.debug(f"Using frozen board path: {board_path}")
        else:
            board_path = get_board_path(candidate)
        # Use candidate_for_path for merged output (preserves original board name)
        merged_path = get_merged_path(candidate_for_path)

        # only continue if both folders exist
        if not doc_path.exists():
            log.warning(f"No docstubs found for {candidate['version']}")
            continue
        if not board_path.exists():
            log.warning(f"No firmware stubs found at {board_path} (using_frozen={using_frozen})")
            continue
        log.info(f"Merge {candidate['version']} docstubs with boardstubs to {merged_path.name}")
        log.debug(f"  from board_path: {board_path}")
        log.debug(f"  to merged_path: {merged_path}")
        try:
            # TODO : webassembly: Need to merge from reference/pyscript as well
            result = copy_and_merge_docstubs(board_path, merged_path, doc_path, clean=clean)
            log.debug(f"copy_and_merge_docstubs returned: {result}")
            if candidate["port"] == "webassembly":
                pyscript_reference = CONFIG.mpy_stubs_path / "reference/pyscript"
                copied = copy_missing_pyscript_stubs(pyscript_reference, merged_path)
                log.debug(f"Copied {copied} missing PyScript reference stubs")
                enrich_folder(
                    source_folder=pyscript_reference,
                    target_folder=merged_path,
                    write_back=True,
                    copy_params=True,
                    copy_docstr=True,
                )
                pass
        except Exception as e:
            log.error(f"Error parsing {candidate['version']} docstubs: {e}")
            continue
        # Count as merged if the destination folder was created, regardless of enrichment result
        if merged_path.exists():
            merged += 1
            log.debug(f"Successfully merged to {merged_path.name}")
        else:
            log.warning(f"Merge failed: destination folder not created at {merged_path}")
    log.info(f"merged {merged} of {len(candidates)} candidates")
    return merged


def copy_and_merge_docstubs(fw_path: Path, dest_path: Path, docstub_path: Path, clean: bool = True):
    """
    Parameters:
        fw_path: Path to the source firmware stubs (absolute path)
        dest_path: Path to destination (absolute path)
        docstub_path: Path to docstubs


    Copy files from the firmware stub folders to the merged
    - 1 - Copy all firmware stubs to the package folder
    - 1.B - clean up a little bit
    - 2 - Enrich the firmware stubs with the document stubs

    """
    if clean and dest_path.exists():
        # delete all files and folders from the destination
        shutil.rmtree(dest_path, ignore_errors=True)
    dest_path.mkdir(parents=True, exist_ok=True)

    # 1 - Copy  the stubs to the package, directly in the package folder (no folders)
    try:
        log.debug(f"Copying firmware stubs from {fw_path}")
        shutil.copytree(fw_path, dest_path, symlinks=True, dirs_exist_ok=True)
    except OSError as e:
        log.error(f"Error copying stubs from : {fw_path}, {e}")
        raise (e)
    # rename the module.json file to firmware.json
    if (dest_path / "modules.json").exists():
        (dest_path / "modules.json").rename(dest_path / "firmware_stubs.json")

    # avoid duplicate modules : folder - file combinations
    # prefer folder from frozen stubs, over file from firmware stubs
    # No frozen here - OLD code ?
    for f in dest_path.glob("*"):
        if f.is_dir():
            for suffix in [".py", ".pyi"]:
                if (dest_path / f.name).with_suffix(suffix).exists():
                    (dest_path / f.name).with_suffix(suffix).unlink()

    # remove unwanted modules
    remove_modules(dest_path, RM_MERGED)
    # 2 - Enrich the firmware stubs with the document stubs
    result = enrich_folder(
        source_folder=docstub_path,
        target_folder=dest_path,
        write_back=True,
        copy_params=True,
        copy_docstr=True,
    )

    refactor_rp2_module(dest_path)
    recreate_umodules(dest_path, source_folder=docstub_path)
    if format_stubs(dest_path) != 0:
        raise RuntimeError(f"Formatting merged stubs failed: {dest_path}")

    # copy the docstubs manifest.json file to the package folder
    if (docstub_path / "modules.json").exists():
        shutil.copy(docstub_path / "modules.json", dest_path / "doc_stubs.json")
    return result


def refactor_rp2_module(dest_path: Path):
    """refactor the rp2 module to allow for submodules"""
    rp2_file = dest_path / "rp2.pyi"
    if not rp2_file.exists():
        # not a rp2
        return

    log.info("refactor rps module stub")
    rp2_folder = dest_path / "rp2"
    rp2_folder.mkdir(exist_ok=True)
    if not (rp2_folder / "__init__.pyi").exists():
        # do not overwrite docstubs __init__.pyi
        rp2_file.rename(rp2_folder / "__init__.pyi")
    log.info("copy the rp2/asm_pio files from the reference folder")
    for submod in [p for p in CP_REFERENCE_TO_DOCSTUB if p.startswith("rp2/asm")]:
        file = CONFIG.mpy_stubs_path / "reference/micropython" / submod
        if file.exists():
            log.info(f" - add rp2/{file.name}")
            shutil.copy(file, rp2_folder / file.name)
        else:
            log.warning(f" - rp2/{file.name} not found")

    patch_rp2_init_pyi(rp2_folder / "__init__.pyi")


def _extract_rp2_definitions(source_file: Path) -> tuple[cst.FunctionDef, cst.ClassDef, cst.ClassDef]:
    module = cst.parse_module(source_file.read_text(encoding="utf-8"))
    asm_pio_definition = None
    pioasmemit_definition = None
    program_definition = None
    for statement in module.body:
        if isinstance(statement, cst.FunctionDef) and statement.name.value == "asm_pio":
            asm_pio_definition = statement
        elif isinstance(statement, cst.ClassDef) and statement.name.value == "PIOASMEmit":
            pioasmemit_definition = statement
        elif isinstance(statement, cst.ClassDef) and statement.name.value == "_PIO_ASM_Program":
            program_definition = statement
    if asm_pio_definition is None:
        raise ValueError(f"Could not find function asm_pio in {source_file}")
    if pioasmemit_definition is None:
        raise ValueError(f"Could not find class PIOASMEmit in {source_file}")
    if program_definition is None:
        raise ValueError(f"Could not find class _PIO_ASM_Program in {source_file}")
    return asm_pio_definition, pioasmemit_definition, program_definition


def _is_pioasmemit_import(statement: cst.CSTNode) -> bool:
    if not isinstance(statement, cst.ImportFrom):
        return False
    module = statement.module
    if isinstance(module, cst.Attribute):
        return isinstance(module.value, cst.Name) and module.value.value == "rp2" and module.attr.value == "PIOASMEmit"
    return bool(statement.relative) and isinstance(module, cst.Name) and module.value == "PIOASMEmit"


def patch_rp2_init_pyi(rp2_init_file: Path, canonical_rp2_init_file: Optional[Path] = None) -> None:
    """
    Normalize generated rp2/__init__.pyi typing surface:
    - suppress legacy `rp2.PIOASMEmit` imports and `_PIO_ASM_Program` aliases
    - replace `asm_pio` with its canonical reference declaration
    - replace `PIOASMEmit` with its canonical reference declaration
    - replace `_PIO_ASM_Program` with its canonical opaque declaration
    """
    if not rp2_init_file.exists():
        return

    source = rp2_init_file.read_text(encoding="utf-8")
    module = cst.parse_module(source)
    canonical_rp2_init_file = canonical_rp2_init_file or (CONFIG.mpy_stubs_path / "reference" / "micropython" / "rp2" / "__init__.pyi")
    asm_pio_replacement, pioasmemit_replacement, program_replacement = _extract_rp2_definitions(canonical_rp2_init_file)

    class RP2InitTransformer(cst.CSTTransformer):
        def __init__(self):
            self.changed = False
            self.found_asm_pio = False
            self.found_pioasmemit = False
            self.found_program = False

        def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef):
            if updated_node.name.value == "asm_pio":
                self.changed = True
                self.found_asm_pio = True
                return asm_pio_replacement
            return updated_node

        def leave_SimpleStatementLine(self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine):
            if len(updated_node.body) == 1 and _is_pioasmemit_import(updated_node.body[0]):
                self.changed = True
                return cst.RemoveFromParent()
            return updated_node

        def leave_AnnAssign(self, original_node: cst.AnnAssign, updated_node: cst.AnnAssign):
            if (
                isinstance(updated_node.target, cst.Name)
                and updated_node.target.value == "_PIO_ASM_Program"
                and isinstance(updated_node.annotation.annotation, cst.Name)
                and updated_node.annotation.annotation.value == "TypeAlias"
            ):
                self.changed = True
                return cst.RemoveFromParent()
            return updated_node

        def leave_ClassDef(self, original_node: cst.ClassDef, updated_node: cst.ClassDef):
            if updated_node.name.value == "PIOASMEmit":
                self.changed = True
                self.found_pioasmemit = True
                return pioasmemit_replacement
            if updated_node.name.value == "_PIO_ASM_Program":
                self.changed = True
                self.found_program = True
                return program_replacement
            return updated_node

    transformer = RP2InitTransformer()
    updated_module = module.visit(transformer)

    if not transformer.found_asm_pio:
        log.warning(" - could not find function asm_pio in rp2/__init__.pyi")
    if not transformer.found_pioasmemit:
        updated_module = updated_module.with_changes(body=(*updated_module.body, pioasmemit_replacement))
        log.info(" - add class PIOASMEmit to rp2/__init__.pyi")
    if not transformer.found_program:
        updated_module = updated_module.with_changes(body=(*updated_module.body, program_replacement))
        log.info(" - add class _PIO_ASM_Program to rp2/__init__.pyi")

    updated = updated_module.code
    if updated != source:
        rp2_init_file.write_text(updated, encoding="utf-8")
        log.info(" - patched rp2/__init__.pyi typing surface")
