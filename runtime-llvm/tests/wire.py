"""Cross-decoder fixtures for the catalog's MAHC wire formats."""

from collections import Counter
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mah.bytecode.decode import decode
from mah.bytecode.encode import encode
from mah.bytecode.format import (
    MINOR, OPCODES, OPCODE_SINCE_MINOR, TAG_DEC, TAG_FALSE, TAG_INT, TAG_NONE,
    TAG_STR, TAG_TRUE, MahcFormatError, builtin_types_for,
)
from mah.bytecode.program import (
    Const, DebugInfo, FnMeta, FunctionDecl, Instr, Meta, NativeRef, ParamMeta,
    Program, TestEntry, TypeDecl, TypeMeta, TypeRef,
)

LLVM_VM = ROOT / "runtime-llvm/target/release/mah-llvm"
BINOPS = {
    "add", "sub", "mul", "div", "idiv", "mod", "pow", "eq", "neq", "lt",
    "le", "gt", "ge", "and", "or",
}


def opcode_fixture(minor):
    """Build wire data for inspection only. The initial halt skips all operands."""
    local = (0, 130)
    parent = (1, 3)
    struct = len(builtin_types_for(minor))
    enum = struct + 1
    operands = {
        "A": local, "A?": None, "A*": (local, parent),
        "K": 5, "L": 0, "S": 2, "S?": 3, "S*": (6,),
        "F": 1, "T": struct, "N": 0, "X": 0, "B": True,
    }
    # Cross-field checks need indexed values or counts specific to an opcode.
    shapes = {
        "move": (parent, local),
        "enum": (enum, 0, (local,), local),
        "matchenum": (local, enum, 0, local),
        "struct": (struct, (local, parent), local),
        "matchrange": (local, parent, None, False, local),
        "loadtype": (1, 8 if minor >= 17 else 7, local),
        "decorate": (4, enum, 0, (local, parent)),
        "paramhooks": (1, 0, local),
        "sharedget": (1, 2, 1, local),
        "sharedset": (1, 2, parent),
        "native": (0, (local,), local),
    }
    code = [Instr(name, shapes[name] if name in shapes else tuple(operands[kind] for kind in kinds))
            for name, (_, kinds) in OPCODES.items() if OPCODE_SINCE_MINOR.get(name, 0) <= minor]
    code += [
        Instr("callmethod", (local, 2, (), None)),
        Instr("native", (0, (local,), None)),
    ]
    if minor >= 2:
        code.extend([
            Instr("matchrange", (local, None, parent, True, local)),
            Instr("matchrange", (local, parent, local, True, local)),
        ])
    if minor >= 14:
        code.append(Instr("loadtype", (0, enum, parent)))
    if minor >= 15:
        code.extend(Instr("decorate", (kind, a, b, ())) for kind, a, b in (
            (0, 1, 0), (1, 1, 0), (2, enum, 0), (3, struct, 0),
        ))
    if minor >= 21:
        code.append(Instr("sharedget", (1, 2, 0, local)))
    if minor >= 16:
        params = [(6, False), (7, False), (8, False)]
        rest = 3
    else:
        params = [(6, True)] if minor >= 1 else None
        rest = 0
    return Program(
        strings=["io.print", "wire.mh", "Record", "Trait", "Choice", "variant",
                 "field", "args", "kw", "-12.50", "🌿"],
        constants=[Const(TAG_NONE, None), Const(TAG_FALSE, None), Const(TAG_TRUE, None),
                   Const(TAG_INT, -10**25), Const(TAG_DEC, 9), Const(TAG_STR, 10)],
        types=[TypeDecl(0, 2, fields=[6, 7]), TypeDecl(1, 4, variants=[(5, [6])])],
        natives=[NativeRef(0, 1)],
        functions=[FunctionDecl(0, 131, 0),
                   FunctionDecl(0, 131, 3 if minor >= 16 else 1, 5, params, rest)],
        code=code,
        debug=DebugInfo([1], [(0, 0, 1, 3), (2, 0, 0, 0), (4, 0, 9, 1)]),
        minor=minor,
        handlers=[(1, 4, 4, 2), (1, 5, 5, 3)] if minor >= 4 else [],
        tests=[TestEntry(5, 130, 0)],
        meta=Meta(
            functions=[FnMeta(), FnMeta(
                True, 10, [6],
                [ParamMeta(TypeRef(3, name=6), 10, 2, 4),
                 *([ParamMeta(TypeRef(4)), ParamMeta(TypeRef(5))] if minor >= 16 else [])],
                TypeRef(2, args=[TypeRef(1, kind=0, index=enum, args=[TypeRef(0)])],
                        ret=TypeRef(1, kind=1, index=8 if minor >= 17 else 7), throws=[]),
                [TypeRef(6, name=3, args=[TypeRef(5)])],
            )],
            types=[TypeMeta(10, [6], [(TypeRef(0), None), (TypeRef(4), 10)]),
                   TypeMeta(None, [], [(10, [TypeRef(5)])])],
        ),
    )


class WireDecoderTests(unittest.TestCase):
    def coverage(self, bytecode):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "wire.mahc"
            path.write_bytes(bytecode)
            env = {**os.environ, "MAH_VM_FALLBACK": str(Path(work) / "missing")}
            return subprocess.run([LLVM_VM, "coverage", path], capture_output=True,
                                  env=env, text=True, timeout=30)

    def test_every_opcode_decodes_at_its_supported_version(self):
        for minor in range(MINOR + 1):
            with self.subTest(minor=minor):
                program = opcode_fixture(minor)
                bytecode = encode(program)
                decoded = decode(bytecode)
                for field in ("strings", "constants", "types", "natives", "code", "debug",
                              "minor", "handlers", "tests", "meta"):
                    self.assertEqual(getattr(decoded, field), getattr(program, field), field)
                # The encoder materializes unnamed parameter lists in 1.1+.
                self.assertEqual(decoded.functions[1], program.functions[1])
                result = self.coverage(bytecode)
                self.assertEqual(result.returncode, 0, result.stderr)
                counts = Counter("binop" if instr.op in BINOPS else instr.op for instr in program.code)
                instructions = result.stdout.split("\n\n", 1)[0].splitlines()[1:]
                reported = {name: int(count) for _, name, count in (line.split("\t") for line in instructions)}
                self.assertEqual({name: count for name, count in reported.items() if count}, counts)

    def test_operand_validation_errors_match_before_execution(self):
        invalid = (
            (0, Instr("jmp", (1000,)), "jump target 1000 out of range"),
            (0, Instr("loadk", (6, (0, 0))), "constant index 6 out of range"),
            (0, Instr("closure", (2, (0, 0))), "function index 2 out of range"),
            (0, Instr("native", (0, (), None)), "native declares arity 1"),
            (1, Instr("callkw", ((0, 0), (), (6,))), "1 keyword name(s) but only 0 arg(s)"),
            (1, Instr("callkw", ((0, 0), ((0, 0), (0, 0)), (6, 6))), "given more than once"),
            (2, Instr("matchrange", ((0, 0), None, None, True, (0, 1))), "at least one of lo/hi must be present"),
            (3, Instr("map", (((0, 0),), (0, 1))), "needs an even number of addresses"),
            (14, Instr("loadtype", (1, 8, (0, 0))), "primitive type code 8 out of range"),
            (15, Instr("decorate", (5, 0, 0, ())), "unknown kind 5"),
            (16, Instr("paramhooks", (1, 3, (0, 0))), "parameter index 3 out of range"),
        )
        for minor, instr, message in invalid:
            with self.subTest(minor=minor, opcode=instr.op, message=message):
                program = opcode_fixture(minor)
                program.code.append(instr)
                bytecode = encode(program)
                with self.assertRaises(MahcFormatError) as baseline:
                    decode(bytecode)
                self.assertIn(message, str(baseline.exception))
                result = self.coverage(bytecode)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn(str(baseline.exception), result.stderr)

    def test_every_version_gated_opcode_is_rejected_below_its_minimum(self):
        for opcode, since in OPCODE_SINCE_MINOR.items():
            with self.subTest(opcode=opcode, since=since):
                gated = next(instr for instr in opcode_fixture(since).code if instr.op == opcode)
                program = opcode_fixture(since - 1)
                program.code.append(gated)
                bytecode = encode(program)
                with self.assertRaisesRegex(MahcFormatError, f"requires minor version >= {since}") as baseline:
                    decode(bytecode)
                result = self.coverage(bytecode)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn(str(baseline.exception), result.stderr)


if __name__ == "__main__":
    unittest.main()
