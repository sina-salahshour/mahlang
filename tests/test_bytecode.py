"""Tests for the `.mahc` bytecode format and the VM that runs it --
docs/MAHC_FORMAT.md (normative) and its M14 implementation. See
docs/TESTING.md for the testing policy this file is part of.

Covers: LEB128 encoding primitives, round-trip/determinism of `encode`/
`decode` over every example program, loader validation (`MahcFormatError`
for every malformed-file case docs/MAHC_FORMAT.md #3/#4 calls out), build
targets (`debug` vs `release`) and runtime error locations, the VM's
independence from the compiler/LSP packages, the `mah build`/`runc`/`run`/
`dis` CLI subcommands, and the handful of semantics docs/MAHC_FORMAT.md #5/
#6 pins down precisely (Decimal-only Numbers, strict `eq`/`lt`/`gt` typing,
`input()`'s end-of-input error, function value printing).
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mah.bytecode.decode import decode
from mah.bytecode.disasm import disassemble
from mah.bytecode.encode import encode
from mah.bytecode.format import MINOR, SEC_HANDLERS, SEC_PARAMS, SHEBANG, MahcFormatError
from mah.bytecode.leb128 import read_varint, read_varuint, write_varint, write_varuint
from mah.bytecode.program import Const, FunctionDecl, Instr, NativeRef, Program, TypeDecl
from mah.cli.main import main as cli_main
from mah.code_interpreter import run_bytes
from mah.compiler.driver import compile_to_bytes
from mah.runtime_values import MahRuntimeError
from tests.support import EXAMPLES_DIR, _run, _run_capturing, compile_bytes, compile_program, example_path, run_file, run_source

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_EXAMPLE_FILES = sorted(f for f in os.listdir(EXAMPLES_DIR) if f.endswith(".mh"))


# ---------------------------------------------------------------------------
# 1. Encoding primitives
# ---------------------------------------------------------------------------

class Leb128Tests(unittest.TestCase):
    def test_varuint_round_trips(self):
        for n in (0, 1, 127, 128, 300, 2**35, 2**70):
            data = write_varuint(n)
            value, pos = read_varuint(data, 0)
            self.assertEqual(value, n)
            self.assertEqual(pos, len(data))

    def test_varint_round_trips(self):
        for n in (0, -1, 1, -64, 64, -(2**70), 2**70):
            data = write_varint(n)
            value, pos = read_varint(data, 0)
            self.assertEqual(value, n)
            self.assertEqual(pos, len(data))

    def test_known_bytes(self):
        self.assertEqual(write_varuint(300), b"\xac\x02")
        self.assertEqual(write_varint(-1), b"\x01")


# ---------------------------------------------------------------------------
# 2-5. Round trip / determinism, every examples/*.mh
# ---------------------------------------------------------------------------

class RoundTripTests(unittest.TestCase):
    def test_decode_encode_round_trip_every_example(self):
        for name in _EXAMPLE_FILES:
            with self.subTest(example=name):
                program = compile_program(path=example_path(name))
                self.assertEqual(decode(encode(program)), program)
                data = encode(program)
                self.assertEqual(encode(decode(data)), data)

    def test_compiling_twice_is_deterministic(self):
        for name in _EXAMPLE_FILES:
            with self.subTest(example=name):
                a = compile_bytes(path=example_path(name))
                b = compile_bytes(path=example_path(name))
                self.assertEqual(a, b)

    def test_bytes_start_with_magic_and_version(self):
        for name in _EXAMPLE_FILES:
            with self.subTest(example=name):
                data = compile_bytes(path=example_path(name))
                # M25: the reference encoder now writes minor version 4
                # (typed, catchable errors; 3 was M19's Vectors/Maps) --
                # see docs/MAHC_FORMAT.md #7. M27: or 5, the lowest minor
                # the program needs, when it uses a 1.5 native (std:math);
                # M29: 1.6 when it calls a String method; M30: 1.7 with
                # std:json/std:csv; M31: 1.8 with std:random; M32: 1.9 with std:regex.
                # M33: 1.10 with the async `input`.
                minor = {
                    "std_math.mh": 5,
                    "string_methods.mh": 6,
                    # M41a: std:json now reads declared types through
                    # std:reflect, whose natives are 1.14; M41c: std:reflect
                    # itself uses the 1.16 `hooks.*` natives.
                    "data_formats.mh": 16,
                    "random_collections.mh": 8,
                    "regex_log.mh": 9,
                    "binary_to_decimal.mh": 10,
                    "decimal_to_binary.mh": 10,
                    "new_decimal_to_binary.mh": 10,
                    # M34: 1.11 with std:time/std:async.
                    "timers.mh": 11,
                    # M35: 1.12 with std:fs; M37: 17, since std:fs also
                    # declares the binary `fs.*` natives.
                    "files.mh": 17,
                    # M36: 1.13 with std:process.
                    "process.mh": 13,
                    # M41a: 1.14 with std:reflect / std:json's decode.
                    # M41c: 16, std:reflect's `hooks.*` natives.
                    "reflection.mh": 16,
                    # M41b: decorators; M41c: 16 (the hidden std:reflect import).
                    "decorators.mh": 16,
                    # M41c: rest parameters, function impls and hooks.
                    "hooks.mh": 16,
                    # M37: Bytes (`to_bytes`, `Bytes`, and std:fs's 1.17 natives).
                    "bytes.mh": 17,
                    # M38: 1.18 with std:socket; M39: 19, std:socket declares start_tls;
                    # M42: 20, and the TLS server natives.
                    "sockets.mh": 20,
                    # M39: 1.19 with std:http (socket.start_tls); M42: 1.20.
                    "http_client.mh": 20,
                    # M42: std:http's server; 1.20 since std:socket declares
                    # the server-TLS natives (M42 part B).
                    "http_server.mh": 20,
                    # std:thread includes the 1.22 shared cell natives.
                    "threads.mh": 22,
                    "standard_io.mh": 23,
                }.get(name, 4)
                self.assertEqual(data[:8], b"MAHC\x01\x00" + bytes([minor, 0]))

    def test_decoded_bytes_run_the_same_as_the_source(self):
        for name, stdin in (("traits.mh", ""), ("enums.mh", "")):
            with self.subTest(example=name):
                data = compile_bytes(path=example_path(name))
                out = io.StringIO()
                old_stdin = sys.stdin
                sys.stdin = io.StringIO(stdin)
                try:
                    with contextlib.redirect_stdout(out):
                        run_bytes(data)
                finally:
                    sys.stdin = old_stdin
                self.assertEqual(out.getvalue(), run_file(example_path(name), stdin=stdin))


# ---------------------------------------------------------------------------
# 6-16. Loader validation
# ---------------------------------------------------------------------------

def _minimal_program(code, *, natives=None, functions=None, strings=None, constants=None) -> Program:
    return Program(
        strings=strings if strings is not None else [],
        constants=constants if constants is not None else [],
        types=[],
        natives=natives if natives is not None else [],
        functions=functions if functions is not None else [FunctionDecl(0, 1, 0, None)],
        code=code,
        debug=None,
    )


class SharedOpcodeTests(unittest.TestCase):
    """M44/M45 (1.21): the shared-variable and transaction opcodes and
    std:thread's natives."""

    def test_ref_compiles_to_natives_and_transaction_opcodes(self):
        from mah.bytecode.disasm import disassemble

        data = compile_bytes(text=(
            'import thread from "std:thread"\nlet x = thread.ref(0)\n'
            'atomic { if x.get() == 0 { x.set(1) } else { retry } }'
        ))
        self.assertEqual(data[6], 22)
        program = decode(data)
        text = disassemble(program)
        for op in ("thread.ref_new", "thread.ref_get", "thread.ref_set", "atomicbegin", "atomicend", "atomicabort", "retry"):
            self.assertIn(op, text)
        self.assertFalse(any(instr.op in ("sharedget", "sharedset") for instr in program.code))

    def test_legacy_shared_bytecode_still_runs(self):
        program = _minimal_program(
            [
                Instr("loadk", (0, (0, 0))),
                Instr("sharedset", (0, 0, (0, 0))),
                Instr("sharedget", (0, 0, 0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt", ()),
            ],
            strings=["cell", "io.print"],
            constants=[Const(3, 42)],
            natives=[NativeRef(1, 1)],
        )
        program.minor = 21
        self.assertEqual(_run(encode(program), ""), "42\n")

    def test_shared_opcodes_need_minor_21(self):
        legacy = _minimal_program([Instr("sharedget", (0, 0, 0, (0, 0))), Instr("halt", ())], strings=["x"])
        legacy.minor = 21
        data = bytearray(encode(legacy))
        program = decode(bytes(data))
        first = next(
            i for i, instr in enumerate(program.code) if instr.op.startswith(("shared", "atomic"))
        )
        name = program.code[first].op
        data[6] = 20
        with self.assertRaises(MahcFormatError) as cm:
            decode(bytes(data))
        self.assertIn(
            f"opcode '{name}' at instruction {first} requires minor version >= 21, but this file's minor version is 20",
            str(cm.exception),
        )

    def test_the_removed_lock_opcodes_are_unassigned(self):
        # M45: 0x72/0x73 (M44's unreleased sharedlock/sharedunlock) are unknown
        program = _minimal_program([Instr("atomicbegin", ()), Instr("halt", ())])
        program.minor = 21
        data = bytearray(encode(program))
        self.assertEqual(decode(bytes(data)).code[0].op, "atomicbegin")
        at = data.index(bytes([2, 0x74, 0x00]))  # CODE: count 2, atomicbegin, halt
        data[at + 1] = 0x72
        with self.assertRaises(MahcFormatError) as cm:
            decode(bytes(data))
        self.assertIn("unknown opcode 0x72 at instruction 0", str(cm.exception))

    def test_ref_natives_require_minor_22(self):
        program = _minimal_program(
            [Instr("native", (0, ((0, 0),), (0, 0))), Instr("halt", ())],
            strings=["thread.ref_new"],
            natives=[NativeRef(0, 1)],
        )
        program.minor = 21
        with self.assertRaisesRegex(MahcFormatError, "requires minor version >= 22"):
            decode(encode(program))


class LoaderValidationTests(unittest.TestCase):
    def test_bad_magic(self):
        data = compile_bytes(text="print(1)")
        bad = b"XXXX" + data[4:]
        with self.assertRaises(MahcFormatError) as cm:
            decode(bad)
        self.assertIn("magic", str(cm.exception))

    def test_unsupported_major_version(self):
        data = bytearray(compile_bytes(text="print(1)"))
        data[4] = 2
        with self.assertRaises(MahcFormatError) as cm:
            decode(bytes(data))
        self.assertIn("major", str(cm.exception))

    def test_unsupported_minor_version(self):
        data = bytearray(compile_bytes(text="print(1)"))
        data[6] = MINOR + 1
        with self.assertRaises(MahcFormatError) as cm:
            decode(bytes(data))
        self.assertIn("minor", str(cm.exception))
        self.assertNotIn("natives", str(cm.exception))

    def test_a_newer_file_names_the_natives_this_vm_lacks(self):
        # M27 (docs/MAHC_FORMAT.md #3): a newer file is still refused, but
        # the message says which natives it needs -- here a pretend future
        # `math.zzz`, spelled over `math.tan` (same length) in STRINGS.
        data = compile_bytes(text='import math from "std:math"\nprint(math.tan(1))')
        self.assertIn(b"math.tan", data)
        data = bytearray(data.replace(b"math.tan", b"math.zzz"))
        data[6] = MINOR + 1
        with self.assertRaises(MahcFormatError) as cm:
            decode(bytes(data))
        message = str(cm.exception)
        self.assertIn(f"unsupported minor version {MINOR + 1}", message)
        self.assertIn("natives this VM doesn't have ('math.zzz')", message)

    def test_minor_is_the_lowest_the_program_needs(self):
        # M27: 1.4 unless a 1.5 native is used, so a program that doesn't
        # need the newer natives still runs on a 1.4 VM.
        self.assertEqual(decode(compile_bytes(text="print(sin(1))")).minor, 4)
        self.assertEqual(decode(compile_bytes(text='import math from "std:math"\nprint(math.log(1))')).minor, 5)
        # M29: a call of a 1.6 native method (by name) makes it 1.6 -- but the
        # prelude's own calls don't, only the program's.
        self.assertEqual(decode(compile_bytes(text='print(" a ".trim())')).minor, 6)
        self.assertEqual(decode(compile_bytes(text='print("5".to_number())')).minor, 6)
        self.assertEqual(decode(compile_bytes(text="for let i in 1..3 { print(i) }")).minor, 4)

    def test_leading_shebang_line_is_skipped(self):
        data = compile_bytes(text="print(1)")
        self.assertEqual(decode(SHEBANG + data), decode(data))
        self.assertEqual(decode(b"#!/some/other mah\n" + data), decode(data))

    def test_shebang_without_newline(self):
        with self.assertRaises(MahcFormatError) as cm:
            decode(b"#!/usr/bin/env mah")
        self.assertIn("shebang", str(cm.exception))

    def test_truncated_file(self):
        data = compile_bytes(text="print(1)")
        with self.assertRaises(MahcFormatError) as cm:
            decode(data[:-1])
        self.assertIn("truncated", str(cm.exception))

    def test_unknown_required_section_after_code(self):
        # M25: 0x08 is now HANDLERS (a known required section in 1.4), so
        # the first genuinely unknown required id is 0x09; re-adding 0x08
        # is a duplicate instead -- both must be rejected, with the right
        # reason.
        data = compile_bytes(text="print(1)", target="release")
        with self.assertRaises(MahcFormatError) as cm:
            decode(data + bytes([0x09]) + write_varuint(0))
        self.assertIn("unknown required section 0x09", str(cm.exception))
        with self.assertRaises(MahcFormatError) as cm:
            decode(data + bytes([0x08]) + write_varuint(0))
        self.assertIn("duplicate required section 0x08", str(cm.exception))

    def test_unknown_opcode(self):
        program = _minimal_program([Instr("halt", ())])
        data = bytearray(encode(program))
        self.assertEqual(data[-1], 0x00)  # the halt opcode byte, last byte of the file
        data[-1] = 0xFF
        with self.assertRaises(MahcFormatError) as cm:
            decode(bytes(data))
        self.assertIn("opcode", str(cm.exception))

    def test_jump_target_out_of_range(self):
        program = _minimal_program([Instr("jmp", (5,)), Instr("halt", ())])
        with self.assertRaises(MahcFormatError) as cm:
            decode(encode(program))
        self.assertIn("jump target", str(cm.exception))

    def test_string_index_out_of_range(self):
        program = _minimal_program(
            [Instr("getfield", ((0, 0), 5, (0, 0))), Instr("halt", ())],
            strings=[],
        )
        with self.assertRaises(MahcFormatError) as cm:
            decode(encode(program))
        self.assertIn("string index", str(cm.exception))

    def test_native_arg_count_mismatch(self):
        program = _minimal_program(
            [Instr("native", (0, (), None)), Instr("halt", ())],
            strings=["io.print"],
            natives=[NativeRef(0, 1)],
        )
        with self.assertRaises(MahcFormatError) as cm:
            decode(encode(program))
        self.assertIn("native", str(cm.exception))

    def test_unsupported_native_rejected_before_any_output(self):
        program = _minimal_program(
            [
                Instr("loadk", (0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),   # io.print(slot0)
                Instr("native", (1, ((0, 0),), (0, 0))), # net.connect(slot0)
                Instr("halt", ()),
            ],
            strings=["hello", "io.print", "net.connect"],
            constants=[Const(5, 0)],
            natives=[NativeRef(1, 1), NativeRef(2, 1)],
        )
        data = encode(program)
        decode(data)  # structurally valid -- the file itself is fine
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(MahcFormatError) as cm:
                run_bytes(data)
        self.assertIn("net.connect", str(cm.exception))
        self.assertEqual(out.getvalue(), "")

    def test_unknown_optional_section_is_skipped(self):
        data = compile_bytes(text='print("hi")')
        bad = data + bytes([0x90]) + write_varuint(3) + b"xyz"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            run_bytes(bad)
        self.assertEqual(out.getvalue(), "hi\n")


# ---------------------------------------------------------------------------
# 17-21. Build targets and runtime error locations
# ---------------------------------------------------------------------------

class BuildTargetTests(unittest.TestCase):
    def test_release_has_no_debug_and_is_smaller(self):
        debug = compile_bytes(path=example_path("traits.mh"), target="debug")
        release = compile_bytes(path=example_path("traits.mh"), target="release")
        self.assertIsNone(decode(release).debug)
        self.assertIsNotNone(decode(debug).debug)
        self.assertLess(len(release), len(debug))

    def test_debug_runtime_error_has_entry_file_location(self):
        src = "let a = 1\nstruct S { }\nS {}.nope()\n"
        data = compile_bytes(text=src, target="debug")
        with self.assertRaises(MahRuntimeError) as cm:
            run_bytes(data)
        self.assertIn("'S' has no method 'nope' at position #3:6", str(cm.exception))

    def test_release_runtime_error_has_no_location(self):
        src = "let a = 1\nstruct S { }\nS {}.nope()\n"
        data = compile_bytes(text=src, target="release")
        with self.assertRaises(MahRuntimeError) as cm:
            run_bytes(data)
        self.assertEqual(str(cm.exception), "'S' has no method 'nope'")

    def test_error_inside_an_imported_file_is_located_by_that_file(self):
        with tempfile.TemporaryDirectory() as td:
            lib_path = os.path.join(td, "lib.mh")
            main_path = os.path.join(td, "main.mh")
            with open(lib_path, "w") as f:
                f.write("export fn boom() {\n    let s = 1\n    s.nope()\n}\n")
            with open(main_path, "w") as f:
                f.write('import "lib.mh"\nboom()\n')
            with self.assertRaises(MahRuntimeError) as cm:
                run_file(main_path)
            self.assertIn("at position lib.mh#3:", str(cm.exception))

    def test_error_inside_a_nested_task_is_located_exactly_once(self):
        src = (
            "struct Bad { }\n"
            "impl Printable for Bad { fn to_string(self) { 1 / 0 } }\n"
            "print(Bad {})\n"
        )
        with self.assertRaises(MahRuntimeError) as cm:
            run_source(src)
        message = str(cm.exception)
        self.assertIn("Division by zero", message)
        self.assertEqual(message.count("at position"), 1)


class OptimizerTests(unittest.TestCase):
    def test_pool_compaction_keeps_defaults_but_drops_unreachable_literals(self):
        source = """
fn choose(label = "keep this default") {
    if false { print("drop this unreachable string") }
    return label
}
print(choose())
"""
        for target in ("debug", "release"):
            with self.subTest(target=target):
                baseline = compile_to_bytes(text=source, target=target, optimize=False)
                optimized = compile_to_bytes(text=source, target=target)
                program = decode(optimized)
                self.assertIn("drop this unreachable string", decode(baseline).strings)
                self.assertNotIn("drop this unreachable string", program.strings)
                choose = next(fn for fn in program.meta.functions if fn.params)
                param = choose.params[0]
                self.assertEqual(program.strings[program.constants[param.const].value], "keep this default")
                self.assertEqual(_run(optimized, ""), _run(baseline, ""))

    def test_constant_branch_and_dead_temps_with_both_debug_targets(self):
        source = """
fn work(n) {
    let total = 0
    while n > 0 {
        if false { print("unreachable") }
        total = total + (2 + 3) * 4
        n = n - 1
    }
    return total
    print("after return")
}
print(work(3))
"""
        for target in ("debug", "release"):
            with self.subTest(target=target):
                baseline = compile_to_bytes(text=source, target=target, optimize=False)
                optimized = compile_to_bytes(text=source, target=target)
                before, after = decode(baseline), decode(optimized)
                self.assertEqual(_run(baseline, ""), _run(optimized, ""))
                self.assertEqual(_run(optimized, ""), "60\n")
                self.assertEqual(after.debug is not None, target == "debug")
                self.assertLess(len(after.code), len(before.code))

                def work(program):
                    return next(fn for fn in program.functions if fn.name is not None and program.strings[fn.name] == "work")

                self.assertLess(work(after).slot_count, work(before).slot_count)

    def test_exception_location_after_defer_and_await(self):
        source = """
fn boom() {
    defer { print("cleanup") }
    if false { return 7 }
    if true { 1 / 0 }
    99
}
fn outer() {
    let p = detach boom()
    p.await
}
outer()
"""
        baseline = compile_to_bytes(text=source, optimize=False)
        optimized = compile_to_bytes(text=source)
        before, before_error = _run_capturing(baseline, "")
        after, after_error = _run_capturing(optimized, "")
        self.assertEqual(before, "cleanup\n")
        self.assertEqual(after, before)
        self.assertIsNotNone(after_error)
        self.assertEqual(str(after_error), str(before_error))
        self.assertIn("Division by zero", str(after_error))

    def test_ssa_meets_equal_values_at_branch_and_loop_joins(self):
        source = """
fn work(flag: Bool, value: Number) -> Number {
    let scale = 2
    let bias = 3
    if flag { scale = 4 } else { scale = 4 }
    let i = 0
    while i < 3 {
        if scale > 0 { value = value + (scale + bias) * 2 }
        i = i + 1
    }
    value
}
print(work(true, 1), work(false, 2))
"""
        for check in ("loose", "strict"):
            with self.subTest(check=check):
                p6 = compile_to_bytes(text=source, check=check, optimize_ssa=False)
                p7 = compile_to_bytes(text=source, check=check)
                self.assertEqual(_run(p6, ""), "43 44\n")
                self.assertEqual(_run(p7, ""), "43 44\n")
                self.assertLess(len(decode(p7).code), len(decode(p6).code))

    def test_ssa_keeps_nested_captures_and_dynamic_operations(self):
        source = """
fn work(flag, value) {
    let size = 2
    fn outer() {
        fn bump() { size = size + 1 }
        bump()
    }
    outer()
    let factor = 4
    if flag { factor = 5 }
    value + (size + factor)
}
print(work(true, 1), work(false, "x"))
"""
        p6 = compile_to_bytes(text=source, optimize_ssa=False)
        p7 = compile_to_bytes(text=source)
        self.assertEqual(_run(p6, ""), "9 x7\n")
        self.assertEqual(_run(p7, ""), "9 x7\n")

    def test_ssa_keeps_the_error_on_the_selected_path(self):
        source = """
fn quotient(flag) {
    let divisor = 0
    if flag { divisor = 2 }
    let numerator = 2 + 6
    numerator / divisor
}
print(quotient(true))
quotient(false)
"""
        p6 = compile_to_bytes(text=source, optimize_ssa=False)
        p7 = compile_to_bytes(text=source)
        before, before_error = _run_capturing(p6, "")
        after, after_error = _run_capturing(p7, "")
        self.assertEqual(before, "4\n")
        self.assertEqual(after, before)
        self.assertEqual(str(after_error), str(before_error))
        self.assertIn("Division by zero", str(after_error))


# ---------------------------------------------------------------------------
# 22. VM independence
# ---------------------------------------------------------------------------

class VmIndependenceTests(unittest.TestCase):
    def test_code_interpreter_never_imports_the_compiler_or_lsp(self):
        script = (
            "import mah.code_interpreter, sys\n"
            "bad = [m for m in sys.modules if m.startswith(('mah.compiler', 'mah.lsp')) "
            "or m == 'mah.preprocessor']\n"
            "assert not bad, bad\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=_REPO_ROOT, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)


# ---------------------------------------------------------------------------
# 23-29. CLI
# ---------------------------------------------------------------------------

class CliTests(unittest.TestCase):
    def _run_main(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli_main(argv)
        return rc, out.getvalue()

    def test_build_creates_default_output_next_to_source(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")')
            rc, _ = self._run_main(["build", src])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(td, "prog.mahc")))

    def test_build_with_custom_out(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")')
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir)
            custom = os.path.join(out_dir, "custom.mahc")
            rc, _ = self._run_main(["build", src, "-o", custom])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(custom))

    def test_runc_output_matches_run(self):
        for name in ("traits.mh", "async_demo.mh"):
            with self.subTest(example=name):
                with tempfile.TemporaryDirectory() as td:
                    src = os.path.join(td, name)
                    with open(example_path(name)) as f:
                        content = f.read()
                    with open(src, "w") as f:
                        f.write(content)
                    mahc = os.path.join(td, name[:-3] + ".mahc")
                    self._run_main(["build", src])
                    _rc, runc_out = self._run_main(["runc", mahc])
                    _rc, run_out = self._run_main(["run", src])
                    self.assertEqual(runc_out, run_out)

    def test_bare_mahc_argument_runs_it(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")')
            self._run_main(["build", src])
            mahc = os.path.join(td, "prog.mahc")
            rc, out = self._run_main([mahc])
            self.assertEqual(rc, 0)
            self.assertEqual(out, "hi\n")

    def test_dis_output_contains_expected_opcodes(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "traits.mh")
            with open(example_path("traits.mh")) as f:
                content = f.read()
            with open(src, "w") as f:
                f.write(content)
            self._run_main(["build", src])
            mahc = os.path.join(td, "traits.mahc")
            _rc, out = self._run_main(["dis", mahc])
            self.assertIn("callmethod", out)
            # M16: `print(...)` now compiles to `io.write` (once per piece:
            # each argument, `sep`, and `end`), not `io.print` -- see
            # docs/MAHC_FORMAT.md #4.4/codegen.py's `_gen_print`.
            self.assertIn("io.write", out)

    def test_runc_on_garbage_file_exits_2(self):
        with tempfile.TemporaryDirectory() as td:
            garbage = os.path.join(td, "bad.mahc")
            with open(garbage, "wb") as f:
                f.write(b"not a mahc file")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = cli_main(["runc", garbage])
            self.assertEqual(rc, 2)
            self.assertIn("invalid .mahc file", err.getvalue())

    def test_build_release_has_no_debug_section(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")')
            out_path = os.path.join(td, "prog.mahc")
            rc, _ = self._run_main(["build", src, "-o", out_path, "--target", "release"])
            self.assertEqual(rc, 0)
            with open(out_path, "rb") as f:
                data = f.read()
            self.assertIsNone(decode(data).debug)

    def test_build_output_is_an_executable_script(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")')
            self._run_main(["build", src])
            mahc = os.path.join(td, "prog.mahc")
            with open(mahc, "rb") as f:
                data = f.read()
            self.assertTrue(data.startswith(SHEBANG))
            self.assertEqual(data[len(SHEBANG):], compile_bytes(path=src))
            if os.name == "posix":
                self.assertTrue(os.access(mahc, os.X_OK))

    @unittest.skipUnless(os.name == "posix", "shebang execution is POSIX-only")
    def test_built_file_runs_directly(self):
        with tempfile.TemporaryDirectory() as td:
            # a stand-in `mah` on PATH, so this doesn't depend on an install
            bin_dir = os.path.join(td, "bin")
            os.makedirs(bin_dir)
            launcher = os.path.join(bin_dir, "mah")
            with open(launcher, "w") as f:
                f.write(f'#!/bin/sh\nPYTHONPATH="{_REPO_ROOT}" exec "{sys.executable}" -m mah "$@"\n')
            os.chmod(launcher, 0o755)
            src = os.path.join(td, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")')
            # no `.mahc` extension: the shebang names `runc` explicitly
            out_path = os.path.join(td, "prog")
            self._run_main(["build", src, "-o", out_path])
            env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""))
            result = subprocess.run([out_path], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(result.stdout, "hi\n")


# ---------------------------------------------------------------------------
# 30-35. Semantics fixed by the spec
# ---------------------------------------------------------------------------

class SemanticsTests(unittest.TestCase):
    def test_equality_is_strictly_typed(self):
        self.assertEqual(run_source("print(true == 1)"), "false\n")
        self.assertEqual(run_source("print(1 == 1.0)"), "true\n")
        self.assertEqual(run_source('print("a" < "b")'), "true\n")
        self.assertEqual(run_source("print(none == none)"), "true\n")
        self.assertEqual(run_source("print(some(1) == some(1))"), "false\n")

    def test_type_errors_raise_clean_messages(self):
        with self.assertRaises(MahRuntimeError) as cm:
            run_source("print(1 + true)")
        self.assertIn("Cannot apply '+' to Number and Bool", str(cm.exception))

        with self.assertRaises(MahRuntimeError) as cm:
            run_source("print(1 / 0)")
        self.assertIn("Division by zero", str(cm.exception))

        with self.assertRaises(MahRuntimeError) as cm:
            run_source('print(1 < "a")')
        self.assertIn("Cannot compare Number and String", str(cm.exception))

    def test_arithmetic_and_string_repeat(self):
        self.assertEqual(run_source("print(1.25 * 2)"), "2.5\n")
        self.assertEqual(run_source("print(0.1 + 0.2)"), "0.3\n")
        self.assertEqual(run_source("print(10 / 4)"), "2.5\n")
        self.assertEqual(run_source("print(7 // 2)"), "3\n")
        self.assertEqual(run_source("print(-7 // 2)"), "-3\n")
        self.assertEqual(run_source("print(-7 % 3)"), "-1\n")
        self.assertEqual(run_source('print("ab" * 3)'), "ababab\n")
        self.assertEqual(run_source('print(3 * "x")'), "xxx\n")
        self.assertEqual(run_source("print(sin(0))"), "0\n")
        self.assertEqual(run_source("print(2 ** 10)"), "1024\n")

    def test_struct_field_declaration_order_wins_over_literal_order(self):
        src = "struct P { x, y }\nprint(P { y: 2, x: 1 })"
        self.assertEqual(run_source(src), "P { x: 1, y: 2 }\n")

    def test_input_native(self):
        # M33: `input()` is now `io.read_line` (a String, and EndOfInput at
        # the end -- tests/test_input.py); pre-1.10 files keep `io.input`.
        self.assertEqual(run_source("let a = input()\nprint(a.to_number() + 1)", stdin="41\n"), "42\n")
        with self.assertRaises(MahRuntimeError) as cm:
            run_source("let a = input()\nprint(a + 1)", stdin="")
        self.assertIn("Uncaught EndOfInput: end of input", str(cm.exception))

    def test_function_printing(self):
        self.assertEqual(run_source("print(fn(x) { x })"), "<fn>\n")
        with tempfile.TemporaryDirectory() as td:
            lib_path = os.path.join(td, "lib.mh")
            main_path = os.path.join(td, "main.mh")
            with open(lib_path, "w") as f:
                f.write("export fn square(n) {\n    return n ** 2\n}\n")
            with open(main_path, "w") as f:
                f.write('import "lib.mh"\nprint(square)\n')
            self.assertEqual(run_file(main_path), "<fn square>\n")


class CliRuntimeErrorTests(unittest.TestCase):
    """Added during verification: a runtime error from `run`/`runc` is
    printed as `RuntimeError: <message>` on stderr with exit code 1, not as
    a Python traceback line naming `mah.runtime_values.MahRuntimeError`."""

    def test_runc_and_run_report_runtime_errors_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "prog.mh")
            with open(src, "w") as f:
                f.write('print("hi")\nlet s = 1\ns.nope()\n')
            self.assertEqual(cli_main(["build", src]), 0)
            for argv in (["runc", os.path.join(tmp, "prog.mahc")], ["run", src]):
                with self.subTest(argv=argv[0]):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        code = cli_main(argv)
                    self.assertEqual(code, 1)
                    self.assertEqual(out.getvalue(), "hi\n")
                    self.assertEqual(
                        err.getvalue(), "RuntimeError: 'Number' has no method 'nope' at position #3:3\n"
                    )


def _strip_section(data: bytes, section_id: int) -> bytes:
    """Remove one section (by id) from an already-encoded `.mahc` file,
    keeping everything else byte-for-byte -- used to build a "well-formed
    except this required section is missing" file out of a real compiled
    one, rather than hand-assembling the whole thing."""
    header, body = data[:8], data[8:]
    out = bytearray(header)
    pos = 0
    while pos < len(body):
        sec_id = body[pos]
        length, next_pos = read_varuint(body, pos + 1)
        end = next_pos + length
        if sec_id != section_id:
            out += body[pos:end]
        pos = end
    return bytes(out)


class ParamsAndKwargsBytecodeTests(unittest.TestCase):
    """M16: default parameter values + keyword-argument calls -- the
    PARAMS section (docs/MAHC_FORMAT.md #4.5a), `jmpset`, the `*kw`
    opcodes/operand kind `S*`, and minor-version gating (#7)."""

    def test_header_is_minor_1_and_params_section_has_names_and_defaults(self):
        data = compile_bytes(text="fn f(a, b = 1) { a }")
        # M17: the reference encoder always writes the CURRENT minor
        # version (now 4, since M25), regardless of which features a given
        # program actually uses -- this test's own name predates that bump
        # but still exercises exactly what it says (PARAMS names/defaults).
        self.assertEqual(data[:8], b"MAHC\x01\x00\x04\x00")
        program = decode(data)
        fn = next(
            f for f in program.functions if f.name is not None and program.strings[f.name] == "f"
        )
        resolved = [(program.strings[name_idx], has_default) for name_idx, has_default in fn.params]
        self.assertEqual(resolved, [("a", False), ("b", True)])

    def test_disasm_of_defaults_and_kwargs_contains_jmpset_and_callkw(self):
        program = compile_program(
            text=(
                "fn area(w, h = 1, scale = 1) { w * h * scale }\n"
                "print(area(2))\n"
                "print(area(2, scale: 3))\n"
            )
        )
        text = disassemble(program)
        self.assertIn("jmpset", text)
        self.assertIn("callkw", text)

    def test_hand_built_minor_0_program_without_params_runs(self):
        program = _minimal_program(
            [
                Instr("loadk", (0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt", ()),
            ],
            strings=["hi", "io.print"],
            constants=[Const(5, 0)],
            natives=[NativeRef(1, 1)],
        )
        self.assertIsNone(program.functions[0].params)
        data = encode(program)
        self.assertEqual(data[:8], b"MAHC\x01\x00\x00\x00")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            run_bytes(data)
        self.assertEqual(out.getvalue(), "hi\n")

    def test_minor_0_program_with_callkw_is_rejected(self):
        program = _minimal_program([Instr("callkw", ((0, 0), (), ())), Instr("halt", ())])
        with self.assertRaises(MahcFormatError) as cm:
            decode(encode(program))
        self.assertIn("callkw", str(cm.exception))

    def test_minor_0_program_with_io_write_native_is_rejected(self):
        program = _minimal_program(
            [Instr("native", (0, ((0, 0),), None)), Instr("halt", ())],
            strings=["hi", "io.write"],
            constants=[Const(5, 0)],
            natives=[NativeRef(1, 1)],
        )
        with self.assertRaises(MahcFormatError) as cm:
            decode(encode(program))
        self.assertIn("io.write", str(cm.exception))

    def test_minor_1_file_missing_params_section_is_rejected(self):
        data = compile_bytes(text="print(1)")
        stripped = _strip_section(data, SEC_PARAMS)
        with self.assertRaises(MahcFormatError) as cm:
            decode(stripped)
        self.assertIn("0x07", str(cm.exception))

    def test_round_trip_still_holds_for_every_example(self):
        # M16: every example is now compiled/round-tripped at minor 1
        # (PARAMS section, possibly `jmpset`/`callkw` if it uses defaults
        # or keyword arguments) -- RoundTripTests above already exercises
        # this on every `make test` run; this just names the requirement
        # explicitly for this milestone.
        for name in _EXAMPLE_FILES:
            with self.subTest(example=name):
                program = compile_program(path=example_path(name))
                self.assertEqual(decode(encode(program)), program)


class M25HandlersAndOpcodeTests(unittest.TestCase):
    """M25: typed, catchable errors -- the 1.4 bump, the HANDLERS section
    (docs/MAHC_FORMAT.md #4.8), the new opcodes (#4.6), and built-in type
    numbering (#4.1/#4.3)."""

    def _program(
        self, code, *, handlers=None, minor=4, types=None, functions=None,
        strings=None, natives=None, constants=None,
    ):
        fns = functions if functions is not None else [FunctionDecl(0, 1, 0, None, params=[])]
        return Program(
            strings=strings if strings is not None else [],
            constants=constants if constants is not None else [],
            types=types if types is not None else [],
            natives=natives if natives is not None else [],
            functions=fns,
            code=code,
            debug=None,
            minor=minor,
            handlers=handlers if handlers is not None else [],
        )

    def test_current_encoder_writes_minor_4_with_an_empty_handlers_section(self):
        program = compile_program(text="print(1)")
        self.assertEqual(program.minor, 4)
        self.assertEqual(program.handlers, [])
        self.assertEqual(decode(encode(program)), program)

    def test_a_try_gives_a_nonempty_handlers_section_that_round_trips(self):
        program = compile_program(text='print(try { 1 / 0 } catch { _ => { -1 } })')
        self.assertTrue(program.handlers)
        for start, end, handler, _slot in program.handlers:
            self.assertLess(start, end)
            self.assertLessEqual(end, len(program.code))
            self.assertLess(handler, len(program.code))
        self.assertEqual(decode(encode(program)), program)

    def test_handlers_round_trip_through_encode_decode_directly(self):
        program = self._program(
            [
                Instr("loadk", (0, (0, 0))),
                Instr("throw", ((0, 0),)),
                Instr("loadk", (0, (0, 1))),
                Instr("halt", ()),
            ],
            handlers=[(0, 2, 2, 1)],
            constants=[Const(3, 1)],
        )
        self.assertEqual(decode(encode(program)), program)

    def test_new_opcodes_rejected_below_minor_4(self):
        for op, args in (
            ("throw", ((0, 0),)),
            ("matchtype", ((0, 0), 0, (0, 1))),
            ("deferdepth", ((0, 0),)),
            ("deferabove", ((0, 0), (0, 1))),
        ):
            with self.subTest(op=op):
                program = self._program([Instr(op, args), Instr("halt", ())], minor=3)
                with self.assertRaisesRegex(MahcFormatError, r"requires minor version >= 4"):
                    decode(encode(program))

    def test_handlers_section_in_a_minor_3_file_is_rejected(self):
        # A minor < 4 file's HANDLERS section is simply an unknown required
        # section (0x08 isn't in that minor's required list at all) --
        # existing generic section-order validation already covers this.
        program = self._program([Instr("halt", ())], minor=3)
        data = encode(program)
        with self.assertRaises(MahcFormatError) as cm:
            decode(data + bytes([SEC_HANDLERS]) + write_varuint(0))
        self.assertIn("0x08", str(cm.exception))

    def test_minor_4_file_missing_handlers_section_is_rejected(self):
        data = compile_bytes(text="print(1)")
        stripped = _strip_section(data, SEC_HANDLERS)
        with self.assertRaises(MahcFormatError) as cm:
            decode(stripped)
        self.assertIn("0x08", str(cm.exception))

    def test_handler_range_start_must_be_less_than_end(self):
        program = self._program([Instr("halt", ())], handlers=[(0, 0, 0, 0)])
        with self.assertRaisesRegex(MahcFormatError, "HANDLERS"):
            decode(encode(program))

    def test_handler_range_end_must_not_exceed_code_length(self):
        program = self._program([Instr("halt", ())], handlers=[(0, 5, 0, 0)])
        with self.assertRaisesRegex(MahcFormatError, "HANDLERS"):
            decode(encode(program))

    def test_handler_target_must_be_in_range(self):
        program = self._program(
            [Instr("loadk", (0, (0, 0))), Instr("halt", ())],
            handlers=[(0, 1, 5, 0)],
            constants=[Const(3, 1)],
        )
        with self.assertRaisesRegex(MahcFormatError, "HANDLERS"):
            decode(encode(program))

    def test_disasm_shows_the_handler_table(self):
        program = compile_program(text='print(try { 1 / 0 } catch { _ => { -1 } })')
        text = disassemble(program)
        self.assertIn("HANDLERS:", text)
        start, end, handler, slot = program.handlers[0]
        self.assertIn(f"[{start}, {end}) -> {handler} slot={slot}", text)

    def test_disasm_says_none_when_no_handlers(self):
        program = compile_program(text="print(1)")
        text = disassemble(program)
        self.assertIn("HANDLERS:", text)
        self.assertIn("(none)", text)

    def test_user_type_is_numbered_from_3_in_a_minor_4_file(self):
        program = compile_program(text="struct P { x }\nlet p = P { x: 1 }\nprint(p)")
        self.assertEqual(program.minor, 4)
        self.assertEqual(len(program.types), 1)
        # `struct` instructions reference type index 3 (0=Option,
        # 1=Promise, 2=RuntimeError, 3=the first user type).
        struct_instrs = [i for i in program.code if i.op == "struct"]
        self.assertTrue(struct_instrs)
        self.assertEqual(struct_instrs[0].args[0], 3)

    def test_hand_built_minor_3_file_with_user_type_2_still_runs(self):
        # docs/MAHC_FORMAT.md #7: "new built-in types at the next free type
        # indices" -- a minor < 4 file's own user types are still numbered
        # from 2 and must keep working.
        program = self._program(
            [
                Instr("struct", (2, ((0, 0),), (0, 1))),
                Instr("native", (0, ((0, 1),), None)),
                Instr("halt", ()),
            ],
            minor=3,
            types=[TypeDecl(0, 0, [1], None)],
            strings=["P", "x", "io.print"],
            natives=[NativeRef(2, 1)],
            functions=[FunctionDecl(0, 2, 0, None, params=[])],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            run_bytes(encode(program))
        self.assertEqual(out.getvalue(), "P { x: none }\n")


if __name__ == "__main__":
    unittest.main()
