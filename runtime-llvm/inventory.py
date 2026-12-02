"""Report and check the checked-in LLVM coverage inventory."""

import argparse
import csv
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

CATALOG = Path(__file__).with_name("inventory.tsv")


def load_catalog():
    with CATALOG.open(encoding="utf-8", newline="") as file:
        entries = list(csv.DictReader(file, delimiter="\t"))
    rows = []
    for entry in entries:
        category, _ = entry["id"].split(".", 1)
        since = int(entry["since_minor"])
        reference = {
            "version": ["mah/bytecode/decode.py", "runtime/src/decode.rs"],
            "opcode": ["mah/code_interpreter.py", "runtime/src/vm/exec.rs"],
            "native": ["mah/natives.py::NATIVES", "runtime/src/vm/link.rs::native_by_name"],
            "section": ["mah/bytecode/decode.py::_read_sections", "runtime/src/decode.rs::read_sections"],
        }[category]
        if category == "native":
            name = entry["id"].removeprefix("native.")
            if name in NATIVES:
                implementation = NATIVES[name][1]
                reference.append(f"{implementation.__module__}.{implementation.__qualname__}")
        rows.append({
            "id": entry["id"],
            "supported_versions": {"major": MAJOR, "first_minor": since,
                                   "last_minor": since if category == "version" else MINOR},
            "encoding": int(entry["encoding"], 16) if entry["encoding"] else None,
            "operand_shape": entry["operands"].split(),
            "reference": reference,
            "llvm": entry["llvm"] or None,
            "parity_fixture": (
                f"runtime-llvm/tests/smoke.py::BackendSmokeTests.{entry['fixture']}"
                if entry["fixture"] else None
            ),
            "dynamic_coverage": entry["dynamic_coverage"] or None,
            "status": entry["status"],
            "reason": entry["reason"] or None,
            "owner": "runtime-llvm",
        })
    return rows


def check_catalog(rows):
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
    for row in rows:
        identity = row["id"]
        declared = expected.pop(identity, None)
        if declared is None:
            raise ValueError(f"{identity}: duplicate or absent from the format tables")
        shape = (row["supported_versions"]["first_minor"], row["encoding"],
                 tuple(row["operand_shape"]))
        if shape != declared:
            raise ValueError(f"{identity}: declared format is {declared}, catalog has {shape}")
        if row["status"] not in {"missing", "partial", "complete"}:
            raise ValueError(f"{identity}: invalid status {row['status']!r}")
        if row["status"] == "partial" and not row["reason"]:
            raise ValueError(f"{identity}: partial coverage requires a reason")
        if row["status"] == "complete" and not (
            row["llvm"] and row["parity_fixture"] and row["dynamic_coverage"]
        ):
            raise ValueError(f"{identity}: complete coverage requires implementation and parity evidence")
        if bool(row["parity_fixture"]) != bool(row["dynamic_coverage"]):
            raise ValueError(f"{identity}: a named fixture and its coverage must be recorded together")
    if expected:
        raise ValueError(f"unclassified format entries: {', '.join(sorted(expected))}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the versioned JSON report")
    args = parser.parse_args()
    try:
        rows = load_catalog()
        check_catalog(rows)
    except ValueError as error:
        parser.exit(1, f"LLVM inventory: {error}\n")
    if args.json:
        print(json.dumps({"schema_version": 1, "rows": rows}, indent=2))
    else:
        print("LLVM runtime inventory")
        for category in ("version", "opcode", "native", "section"):
            statuses = [row["status"] for row in rows if row["id"].startswith(f"{category}.")]
            print(f"{category}: {len(statuses)} rows (" + ", ".join(
                f"{statuses.count(status)} {status}" for status in ("complete", "partial", "missing")
            ) + ")")
        print("Scope: MAHC headers, opcode encodings, sections, and native declarations.")


if __name__ == "__main__":
    main()
