"""Report and check the checked-in LLVM coverage inventory."""

import argparse
import ast
import csv
from functools import cache
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mah.bytecode import format as bytecode_format
from mah.bytecode.format import (
    MAJOR, MINOR, NATIVE_ARITIES, NATIVE_SINCE_MINOR, OPCODES, OPCODE_SINCE_MINOR,
)
from mah.natives import NATIVES

import inventory_methods
import inventory_services
import inventory_surfaces
import inventory_wire

CATALOG = Path(__file__).with_name("inventory.tsv")
EXTENSIONS = (inventory_surfaces, inventory_wire, inventory_services, inventory_methods)
FIELDS = "id since_minor encoding operands status llvm fixture dynamic_coverage reason".split()
SMOKE_FILE = "runtime-llvm/tests/smoke.py"
STATUSES = ("complete", "partial", "missing")
BASE_REFERENCES = {
    "version": ["mah/bytecode/decode.py", "runtime/src/decode.rs"],
    "opcode": ["mah/code_interpreter.py", "runtime/src/vm/exec.rs"],
    "native": ["mah/natives.py::NATIVES", "runtime/src/vm/link.rs::native_by_name"],
    "section": ["mah/bytecode/decode.py::_read_sections", "runtime/src/decode.rs::read_sections"],
}
NATIVE_TEST_MODULES = {
    "bytes": "test_bytes",
    "hooks": "test_hooks",
    "io": "test_input",
    "promise": "test_async",
    "reflect": "test_reflection",
    "socket": "test_socket",
    "string": "test_string_methods",
    "thread": "test_threads",
    "time": "test_async",
    "value": "test_reflection",
}


def base_expected_rows():
    runtime_arities = {name: arity for name, (arity, _) in NATIVES.items()}
    if runtime_arities != NATIVE_ARITIES:
        mismatches = {
            name for name in runtime_arities.keys() | NATIVE_ARITIES.keys()
            if runtime_arities.get(name) != NATIVE_ARITIES.get(name)
        }
        raise ValueError(f"native format and Python registry differ: {', '.join(sorted(mismatches))}")
    if NATIVE_SINCE_MINOR.keys() - NATIVE_ARITIES.keys():
        raise ValueError("the format has version gates for undeclared natives")
    expected = {
        f"version.{MAJOR}.{minor}": (minor, None, ("MAHC", "u16", "u16"))
        for minor in range(MINOR + 1)
    }
    expected.update({
        f"opcode.{name}": (OPCODE_SINCE_MINOR.get(name, 0), encoding, operands)
        for name, (encoding, operands) in OPCODES.items()
    })
    expected.update({
        f"native.{name}": (NATIVE_SINCE_MINOR.get(name, 0), None, (f"arity={arity}",))
        for name, arity in NATIVE_ARITIES.items()
    })
    required_sections = (
        (0, bytecode_format.REQUIRED_SECTIONS),
        (1, bytecode_format.REQUIRED_SECTIONS_V1),
        (4, bytecode_format.REQUIRED_SECTIONS_V4),
    )
    for symbol, encoding in vars(bytecode_format).items():
        if not symbol.startswith("SEC_"):
            continue
        name = symbol.removeprefix("SEC_").lower()
        if encoding >= 0x80:
            section = (0, encoding, ("optional",))
        else:
            since = next((minor for minor, ids in required_sections if encoding in ids), None)
            if since is None:
                raise ValueError(f"{symbol} is absent from the required section lists")
            section = (since, encoding, ("required",))
        expected[f"section.{name}"] = section
    return expected


def base_references(identity):
    category, name = identity.split(".", 1)
    references = BASE_REFERENCES[category].copy()
    if category == "native":
        references.extend(inventory_services.native_references(name))
    return references


def base_reference_fixtures(identity):
    category, name = identity.split(".", 1)
    if category == "native":
        if name.startswith(("io.stream_", "io.print_flush")):
            return ("tests.test_io",)
        return (f'tests.{NATIVE_TEST_MODULES.get(name.split(".")[0], "test_stdlib")}',)
    if identity == "section.tests":
        return ("tests.test_mah_test.BytecodeTests",)
    return ("tests.test_bytecode",)


@cache
def source_ast(path):
    return ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)


@cache
def check_fixture(selector):
    """Resolve a unittest module, class, or test method without importing the tests."""
    if "::" in selector:
        path, target = selector.split("::", 1)
        names = target.split(".")
    else:
        parts = selector.split(".")
        if len(parts) < 2 or parts[0] != "tests":
            raise ValueError(f"invalid reference fixture {selector!r}")
        path = "/".join(parts[:2]) + ".py"
        names = parts[2:]
    try:
        node = source_ast(path)
        for name in names:
            node = next(element for element in node.body
                        if isinstance(element, (ast.ClassDef, ast.FunctionDef)) and element.name == name)
    except (OSError, StopIteration) as error:
        raise ValueError(f"unknown fixture {selector!r}") from error
    if isinstance(node, ast.FunctionDef) and not node.name.startswith("test_"):
        raise ValueError(f"fixture is not a unittest method: {selector!r}")


def catalog_sources():
    yield CATALOG, base_expected_rows(), base_references, base_reference_fixtures, None
    for module in EXTENSIONS:
        yield (Path(module.__file__).with_suffix(".tsv"), module.expected_rows(),
               module.references, module.reference_fixtures, module)


def load_catalog():
    rows = []
    identifiers = set()
    for path, declarations, references, reference_fixtures, module in catalog_sources():
        declared = declarations.copy()
        last_minors = getattr(module, "LAST_MINORS", {})
        decoder_fixtures = getattr(module, "decoder_fixtures", None)
        if last_minors.keys() - declarations.keys():
            raise ValueError(f"{path.name}: version ranges refer to unknown rows")
        with path.open(encoding="utf-8", newline="") as file:
            table = csv.DictReader(file, delimiter="\t")
            if table.fieldnames != FIELDS:
                raise ValueError(f"{path.name}: unexpected inventory column names")
            for entry in table:
                identity = entry["id"]
                if None in entry or any(value is None for value in entry.values()):
                    raise ValueError(f"{path.name}:{table.line_num}: invalid column count")
                if identity in identifiers:
                    raise ValueError(f"duplicate inventory ID: {identity}")
                identifiers.add(identity)
                expectation = declared.pop(identity, None)
                if expectation is None:
                    raise ValueError(f"{identity}: absent from the declarations for {path.name}")
                row = parse_entry(entry, references(identity), reference_fixtures(identity),
                                  last_minors.get(identity),
                                  decoder_fixtures(identity) if decoder_fixtures else ())
                actual = (row["supported_versions"]["first_minor"], row["encoding"], row["operand_shape"])
                since, encoding, operands = expectation
                expected = (since, encoding, list(operands))
                if actual != expected:
                    raise ValueError(f"{identity}: declared shape is {expected}, catalog has {actual}")
                rows.append(row)
        if declared:
            raise ValueError(f"unclassified entries in {path.name}: {', '.join(sorted(declared))}")
    return rows


def parse_entry(entry, references, reference_fixtures, last_minor, decoder_fixtures):
    identity = entry["id"]
    category, _ = identity.split(".", 1)
    since = int(entry["since_minor"])
    if last_minor is None:
        last_minor = since if category == "version" else MINOR
    llvm_fixture = f"{SMOKE_FILE}::BackendSmokeTests.{entry['fixture']}" if entry["fixture"] else None
    status = entry["status"]
    if not 0 <= since <= last_minor <= MINOR:
        raise ValueError(f"{identity}: invalid minor range {since}..{last_minor}")
    if status not in STATUSES:
        raise ValueError(f"{identity}: invalid status {status!r}")
    if status != "complete" and not entry["reason"]:
        raise ValueError(f"{identity}: incomplete coverage requires a reason")
    if status == "complete" and not (entry["llvm"] and llvm_fixture and entry["dynamic_coverage"]):
        raise ValueError(f"{identity}: complete coverage requires a direct implementation and parity evidence")
    if bool(llvm_fixture) != bool(entry["dynamic_coverage"]):
        raise ValueError(f"{identity}: a named LLVM fixture and its evidence must be recorded together")
    if not references or not reference_fixtures:
        raise ValueError(f"{identity}: missing reference implementation or parity fixture")
    for fixture in (*reference_fixtures, *decoder_fixtures):
        check_fixture(fixture)
    if llvm_fixture:
        check_fixture(llvm_fixture)
    return {
        "id": identity,
        "supported_versions": {"major": MAJOR, "first_minor": since, "last_minor": last_minor},
        "encoding": int(entry["encoding"], 16) if entry["encoding"] else None,
        "operand_shape": entry["operands"].split(),
        "reference": references,
        "llvm": entry["llvm"] or None,
        "parity_fixture": llvm_fixture or reference_fixtures[0],
        "reference_fixtures": list(reference_fixtures),
        "decoder_fixtures": list(decoder_fixtures),
        "llvm_fixture": llvm_fixture,
        "dynamic_coverage": entry["dynamic_coverage"] or None,
        "status": status,
        "reason": entry["reason"] or None,
        "owner": "runtime-llvm",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the versioned JSON report")
    args = parser.parse_args()
    try:
        rows = load_catalog()
    except (OSError, ValueError) as error:
        parser.exit(1, f"LLVM inventory: {error}\n")
    if args.json:
        print(json.dumps({"schema_version": 2, "rows": rows}, indent=2))
    else:
        print("LLVM runtime inventory")
        categories = {}
        for row in rows:
            category = row["id"].partition(".")[0]
            categories.setdefault(category, []).append(row["status"])
        for category, statuses in categories.items():
            summary = ", ".join(f"{statuses.count(status)} {status}" for status in STATUSES)
            print(f"{category}: {len(statuses)} rows ({summary})")
        summary = sum(row["llvm_fixture"] is not None for row in rows)
        print(f"{len(rows)} rows; {summary} with recorded LLVM fixture evidence.")


if __name__ == "__main__":
    main()
