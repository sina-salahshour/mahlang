"""Compatibility checks for the standalone LLVM runtime."""

import os
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mah.bytecode.encode import encode
from mah.bytecode.format import MAJOR, MINOR, TAG_DEC, TAG_FALSE, TAG_INT, TAG_NONE, TAG_STR, TAG_TRUE
from mah.bytecode.program import Const, DebugInfo, FunctionDecl, Instr, NativeRef, Program, TypeDecl
from mah.compiler.driver import compile_to_bytes


LLVM_VM = ROOT / "runtime-llvm/target/release/mah-llvm"
RUST_VM = ROOT / "runtime/target/release/mah-vm"
AOT_RUNNER = ROOT / "runtime-llvm/target/aot/release/mah-llvm"

OVERFLOW_LOOP = """
fn work(n, total, step) {
    let i = 0
    while i < n {
        i = i + 1
        total = total + step * i
    }
    return total
}
print(work(10, 0, 3))
print(work(10, 9223372036854775767, 3))
"""


class BackendSmokeTests(unittest.TestCase):
    def compare(self, bytecode, *, stats=None, no_fallback=False):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "case.mahc"
            path.write_bytes(bytecode)
            baseline = subprocess.run([RUST_VM, "run", path], capture_output=True, timeout=30)
            cmd = [LLVM_VM, "run"]
            if stats is not None:
                cmd.append("--stats")
            fallback = str(Path(work) / "missing") if no_fallback else str(RUST_VM)
            llvm = subprocess.run(
                [*cmd, path], capture_output=True, timeout=30,
                env={**os.environ, "MAH_VM_FALLBACK": fallback},
            )
            self.assertEqual(llvm.returncode, baseline.returncode, llvm.stderr)
            self.assertEqual(llvm.stdout, baseline.stdout)
            if isinstance(stats, re.Pattern):
                matched = stats.match(llvm.stderr)
                self.assertIsNotNone(matched, llvm.stderr)
                self.assertEqual(llvm.stderr[matched.end():], baseline.stderr)
            else:
                self.assertEqual(llvm.stderr, (stats or b"") + baseline.stderr)
            return llvm

    def compare_direct_runners(self, bytecode, expected, *, native=None, error=None):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            path = work / "case.mahc"
            path.write_bytes(bytecode)
            env = {**os.environ, "MAH_VM_FALLBACK": str(work / "missing")}
            commands = {
                "Python": [sys.executable, "-m", "mah", "runc", "--vm", "python", path],
                "Rust": [RUST_VM, "run", path],
                "JIT": [LLVM_VM, "run", *(["--stats"] if native else []), path],
            }
            if AOT_RUNNER.is_file():
                obj = work / "program.o"
                image = work / "program.so"
                launcher = work / "mah-llvm"
                shutil.copy2(AOT_RUNNER, launcher)
                subprocess.run([LLVM_VM, "emit-object", path, obj], check=True, capture_output=True, timeout=30)
                subprocess.run(["cc", "-shared", "-nostdlib", "-Wl,--no-undefined", "-o", image, obj],
                               check=True, capture_output=True, timeout=30)
                commands["AOT"] = [launcher, "run", *(["--stats"] if native else []), path]
            for backend, command in commands.items():
                with self.subTest(backend=backend):
                    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, timeout=30)
                    stderr = error or b""
                    if native and backend in {"JIT", "AOT"}:
                        functions, calls = native
                        stderr = f"LLVM {backend}: {functions} function(s) compiled, {calls} native call(s)\n".encode()
                    self.assertEqual(
                        (result.returncode, result.stdout, result.stderr),
                        (int(error is not None), expected, stderr),
                    )

    def test_named_conformance_fixtures_without_fallback(self):
        fixtures = ROOT / "tests/conformance/cases.json"
        cases = json.loads(fixtures.read_text(encoding="utf-8"))
        for case in cases:
            if not case.get("llvm_no_fallback"):
                continue
            with self.subTest(case=case["id"]):
                expected = case["expected"]
                error = expected["error"]
                self.compare_direct_runners(
                    compile_to_bytes(text=case["source"]),
                    expected["stdout"].encode(),
                    error=f"RuntimeError: {error}\n".encode() if error else None,
                )

    def test_display_limits_preserve_reference_errors(self):
        for source, message in (
            ("let v = []\nfor let i in 0..64 { v = [v] }\nprint(v)", "Display exceeds 64 nested values"),
            ("let v = [1]\nfor let i in 0..24 { v = [v, v] }\nprint(v)", "Display exceeds 1048576 UTF-8 bytes"),
        ):
            with self.subTest(message=message):
                result = self.compare(compile_to_bytes(text=source))
                self.assertEqual(result.returncode, 1)
                self.assertIn(message.encode(), result.stderr)

    def test_native_calls_with_current_debug_and_release_bytecode(self):
        source = """
fn choose(flag, n) {
    if !flag { n } else { -17 }
}
print(choose(false, 23), choose(true, 23), choose(none, -9223372036854775808))
"""
        for target in ("debug", "release"):
            with self.subTest(target=target):
                result = self.compare(
                    compile_to_bytes(text=source, target=target),
                    stats=b"LLVM JIT: 1 function(s) compiled, 3 native call(s)\n",
                    no_fallback=True,
                )
                self.assertEqual(result.stdout, b"23 -17 -9223372036854775808\n")

    def test_native_loop_continues_after_overflow(self):
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=OVERFLOW_LOOP, target=target),
                    b"165\n9223372036854775932\n",
                    native=(1, 2),
                )

    def test_driver_runs_bounded_top_level_loops_without_vm_fallback(self):
        source = """
let i = 0
while i < 4 {
    print(i)
    i = i + 1
}
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"0\n1\n2\n3\n")

    def test_driver_dispatches_scalar_binary_operations_without_vm_fallback(self):
        source = "print(7 / 2, 7 // 2, 7 % 2, 2 ** 3, 5 == 5, 1 < 2)\n"
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"3.5 3 1 8 true true\n")

    def test_nested_compiled_closure_preserves_decimal_arguments(self):
        source = """
fn outer(x) {
    fn inner(n) { n + 1 }
    inner(x)
}
print(outer(9223372036854775808))
"""
        self.compare_direct_runners(
            compile_to_bytes(text=source), b"9223372036854775809\n", native=(2, 2),
        )

    def test_compiled_closures_share_live_slots_before_and_after_return(self):
        source = """
fn build(start) {
    let state = start
    fn step(next) {
        let before = state
        state = next
        before
    }
    fn read() { return state }
    let first = step(2.5)
    [step, read, first, state]
}
let bundle = build(1.25)
let step = bundle[0]
let read = bundle[1]
print(bundle[2], bundle[3], step(9223372036854775808), read())
"""
        expected = b"1.25 2.5 2.5 9223372036854775808\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(3, 4),
                )

    def test_nested_compiled_calls_preserve_caller_roots_and_keyword_arguments(self):
        source = """
fn accumulate(n, total = 0.25) {
    if n <= 0 { return total }
    let bucket = [:]
    let i = 0
    while i < 64 {
        bucket = [i: [i]]
        i = i + 1
    }
    accumulate(n - 1, total: total + bucket[63][0] - 62.5)
}
fn build(label) {
    let keep = [label, 9223372036854775808]
    let result = accumulate(8)
    [keep, result]
}
print(build("rooted"))
"""
        expected = b"[[rooted, 9223372036854775808], 4.25]\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(2, 10),
                )

    def test_unsupported_nested_compiled_call_is_not_replayed(self):
        source = """
struct State { count }
fn callee(state) {
    state.count = state.count + 1
    if state.count == 1 { return "a".char_at(9) }
    42
}
fn caller(state) { callee(state) }
print("before")
print(caller(State { count: 0 }))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: using interpreter fallback\n",
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"before\n")
        self.assertIn(b"char_at index 9 is out of range", result.stderr)

    def test_enum_fields_and_variant_matching_stay_compiled(self):
        source = """
enum Shape { Circle { r }, Square { s }, Empty }
fn radius(shape) { shape.r }
fn circle(shape) {
    match shape {
        Shape.Circle { r } => { return true }
        _ => { return false }
    }
}
let c = Shape.Circle { r: 5 }
let e = Shape.Empty
print(radius(c), circle(c), circle(e))
"""
        self.compare_direct_runners(
            compile_to_bytes(text=source), b"5 true false\n", native=(2, 3),
        )

    def test_driver_dispatches_string_methods_without_vm_fallback(self):
        source = 'print("Mahlang".starts_with("Mah"), "Mahlang".len(), "compiler".contains("pil"))\n'
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"true 7 true\n")

    def test_decimal_arguments_stay_native_through_arithmetic(self):
        source = """
fn add(a, b) { a + b }
print(add(9223372036854775808, 1))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 1 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"9223372036854775809\n")

    def test_string_concatenation_helper_allocates_managed_result(self):
        source = """
fn cat(a, b) { a + b }
print(cat("hello, ", "world"))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 1 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"hello, world\n")

    def test_ordered_comparison_helpers_compare_managed_strings(self):
        source = """
fn less(a, b) { a < b }
print(less("a", "b"), less("b", "a"), less(2, 3))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 3 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"true false true\n")

    def test_logical_helpers_use_managed_truthiness(self):
        source = """
fn both(a, b) { a & b }
fn either(a, b) { a | b }
print(both("yes", "ok"), both("yes", none), either(none, "ok"), either(none, none))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 2 function(s) compiled, 4 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"true false true false\n")

    def test_equality_helpers_compare_managed_strings(self):
        source = """
fn equal(a, b) { a == b }
print(equal("same", "same"), equal("same", "other"), equal(3, 3), equal(4, 5))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 4 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"true false true false\n")

    def test_equality_preserves_scalar_values_and_managed_identity(self):
        program = Program(
            strings=["io.print", "nested", "key"],
            constants=[
                Const(TAG_TRUE, 0), Const(TAG_FALSE, 0), Const(TAG_NONE, 0),
                Const(TAG_INT, 1), Const(TAG_STR, 1), Const(TAG_STR, 2),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 31, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("loadk", (4, (0, 4))),
                Instr("loadk", (5, (0, 5))),
                Instr("eq", ((0, 0), (0, 0), (0, 7))),
                Instr("neq", ((0, 0), (0, 1), (0, 8))),
                Instr("eq", ((0, 2), (0, 2), (0, 9))),
                Instr("vector", (((0, 4),), (0, 10))),
                Instr("move", ((0, 10), (0, 11))),
                Instr("vector", (((0, 4),), (0, 12))),
                Instr("eq", ((0, 10), (0, 11), (0, 13))),
                Instr("neq", ((0, 10), (0, 12), (0, 14))),
                Instr("map", (((0, 5), (0, 3)), (0, 15))),
                Instr("move", ((0, 15), (0, 16))),
                Instr("map", (((0, 5), (0, 3)), (0, 17))),
                Instr("eq", ((0, 15), (0, 16), (0, 18))),
                Instr("neq", ((0, 15), (0, 17), (0, 19))),
                Instr("native", (0, ((0, 7),), None)),
                Instr("native", (0, ((0, 8),), None)),
                Instr("native", (0, ((0, 9),), None)),
                Instr("native", (0, ((0, 13),), None)),
                Instr("native", (0, ((0, 14),), None)),
                Instr("native", (0, ((0, 18),), None)),
                Instr("native", (0, ((0, 19),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"true\ntrue\ntrue\ntrue\ntrue\ntrue\ntrue\n")

    def test_collections_preserve_decimal_values_and_numeric_map_keys(self):
        program = Program(
            strings=[
                "io.print", "Index", "index", "IndexAssign", "index_assign",
                "1.5", "1.50", "2.75", "0.0",
            ],
            constants=[
                Const(TAG_DEC, 5), Const(TAG_DEC, 6), Const(TAG_DEC, 7), Const(TAG_DEC, 8),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 14, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("vector", (((0, 0),), (0, 4))),
                Instr("callmethod", ((0, 4), 4, ((0, 3), (0, 2)), 3)),
                Instr("callmethod", ((0, 4), 2, ((0, 3),), 1)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("map", (((0, 0), (0, 2)), (0, 6))),
                Instr("callmethod", ((0, 6), 4, ((0, 1), (0, 2)), 3)),
                Instr("callmethod", ((0, 6), 2, ((0, 0),), 1)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"2.75\n2.75\n")

    def test_vector_mutators_and_collection_lengths_run_without_fallback(self):
        program = Program(
            strings=["io.print", "len", "push", "push_start", "pop", "pop_start", "key"],
            constants=[Const(TAG_INT, 10), Const(TAG_INT, 20), Const(TAG_INT, 30), Const(TAG_STR, 6)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 36, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("vector", (((0, 0),), (0, 4))),
                Instr("callmethod", ((0, 4), 1, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 2, ((0, 1),), None)),
                Instr("callmethod", ((0, 4), 3, ((0, 2),), None)),
                Instr("callmethod", ((0, 4), 1, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 4, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 5, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 1, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 4, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 4, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("callmethod", ((0, 4), 1, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("map", (((0, 3), (0, 0)), (0, 6))),
                Instr("callmethod", ((0, 6), 1, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("native", (0, ((0, 5),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"1\n3\n20\n30\n1\n10\nnone\n0\n1\n")

    def test_map_helpers_deduplicate_and_preserve_order_without_fallback(self):
        program = Program(
            strings=[
                "io.print", "Index", "index", "len", "has", "remove", "keys", "values",
                "key", "missing",
            ],
            constants=[
                Const(TAG_STR, 8), Const(TAG_STR, 9), Const(TAG_INT, 10),
                Const(TAG_INT, 20), Const(TAG_INT, 0),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 38, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("loadk", (4, (0, 4))),
                Instr("map", (((0, 0), (0, 2), (0, 0), (0, 3)), (0, 5))),
                Instr("callmethod", ((0, 5), 3, (), None)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("callmethod", ((0, 5), 4, ((0, 0),), None)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("callmethod", ((0, 5), 4, ((0, 1),), None)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("callmethod", ((0, 5), 6, (), None)),
                Instr("retval", ((0, 6),)),
                Instr("callmethod", ((0, 6), 2, ((0, 4),), 1)),
                Instr("retval", ((0, 7),)),
                Instr("native", (0, ((0, 7),), None)),
                Instr("callmethod", ((0, 5), 7, (), None)),
                Instr("retval", ((0, 6),)),
                Instr("callmethod", ((0, 6), 2, ((0, 4),), 1)),
                Instr("retval", ((0, 7),)),
                Instr("native", (0, ((0, 7),), None)),
                Instr("callmethod", ((0, 5), 5, ((0, 1),), None)),
                Instr("retval", ((0, 7),)),
                Instr("native", (0, ((0, 7),), None)),
                Instr("callmethod", ((0, 5), 3, (), None)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("callmethod", ((0, 5), 5, ((0, 0),), None)),
                Instr("retval", ((0, 7),)),
                Instr("native", (0, ((0, 7),), None)),
                Instr("callmethod", ((0, 5), 3, (), None)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"1\ntrue\nfalse\nkey\n20\nnone\n1\n20\n0\n")

    def test_string_index_supports_unicode_and_decimal_indices(self):
        program = Program(
            strings=["io.print", "Index", "index", "a🌿é", "1.0", "-1", "9"],
            constants=[
                Const(TAG_STR, 3), Const(TAG_DEC, 4), Const(TAG_DEC, 5), Const(TAG_DEC, 6),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 14, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("callmethod", ((0, 0), 2, ((0, 1),), 1)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 0), 2, ((0, 2),), 1)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 0), 2, ((0, 3),), 1)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, "🌿\né\nnone\n".encode())

    def test_string_multiplication_runs_in_both_operand_orders(self):
        program = Program(
            strings=["io.print", "ha", "2.0", "0", "-2"],
            constants=[
                Const(TAG_STR, 1), Const(TAG_DEC, 2), Const(TAG_INT, 0), Const(TAG_DEC, 4),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 13, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("mul", ((0, 0), (0, 1), (0, 4))),
                Instr("native", (0, ((0, 4),), None)),
                Instr("mul", ((0, 1), (0, 0), (0, 4))),
                Instr("native", (0, ((0, 4),), None)),
                Instr("mul", ((0, 0), (0, 2), (0, 4))),
                Instr("native", (0, ((0, 4),), None)),
                Instr("mul", ((0, 0), (0, 3), (0, 4))),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"haha\nhaha\n\n\n")

    def test_string_repeat_case_and_trim_methods_run_without_fallback(self):
        program = Program(
            strings=[
                "io.print", "repeat", "to_upper", "to_lower", "trim", "trim_start",
                "trim_end", "hÉllo", "  trim  ", "ha", "2.0",
            ],
            constants=[
                Const(TAG_STR, 7), Const(TAG_STR, 8), Const(TAG_STR, 9), Const(TAG_DEC, 10),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 23, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("callmethod", ((0, 0), 2, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 0), 3, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 1), 4, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 1), 5, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 1), 6, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 2), 1, ((0, 3),), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, "HÉLLO\nhéllo\ntrim\ntrim  \n  trim\nhaha\n".encode())

    def test_string_char_at_reads_unicode_with_decimal_indices(self):
        program = Program(
            strings=["io.print", "char_at", "a🌿é", "1.0", "2.0"],
            constants=[Const(TAG_STR, 2), Const(TAG_DEC, 3), Const(TAG_DEC, 4)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 10, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("callmethod", ((0, 0), 1, ((0, 1),), None)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("callmethod", ((0, 0), 1, ((0, 2),), None)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, "🌿\né\n".encode())

    def test_collection_copy_is_shallow_and_preserves_identity(self):
        program = Program(
            strings=["io.print", "Index", "index", "IndexAssign", "index_assign", "copy", "key"],
            constants=[Const(TAG_INT, 10), Const(TAG_INT, 20), Const(TAG_INT, 0), Const(TAG_STR, 6)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 28, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("vector", (((0, 0),), (0, 4))),
                Instr("callmethod", ((0, 4), 5, (), None)),
                Instr("retval", ((0, 5),)),
                Instr("callmethod", ((0, 4), 4, ((0, 2), (0, 1)), 3)),
                Instr("callmethod", ((0, 5), 2, ((0, 2),), 1)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("callmethod", ((0, 4), 2, ((0, 2),), 1)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("neq", ((0, 4), (0, 5), (0, 7))),
                Instr("native", (0, ((0, 7),), None)),
                Instr("map", (((0, 3), (0, 0)), (0, 8))),
                Instr("callmethod", ((0, 8), 5, (), None)),
                Instr("retval", ((0, 9),)),
                Instr("callmethod", ((0, 8), 4, ((0, 3), (0, 1)), 3)),
                Instr("callmethod", ((0, 9), 2, ((0, 3),), 1)),
                Instr("retval", ((0, 10),)),
                Instr("native", (0, ((0, 10),), None)),
                Instr("callmethod", ((0, 8), 2, ((0, 3),), 1)),
                Instr("retval", ((0, 10),)),
                Instr("native", (0, ((0, 10),), None)),
                Instr("neq", ((0, 8), (0, 9), (0, 11))),
                Instr("native", (0, ((0, 11),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"10\n20\ntrue\n10\n20\ntrue\n")

    def test_string_replace_methods_run_without_fallback(self):
        program = Program(
            strings=["io.print", "replace", "replace_all", "banana", "an", "X"],
            constants=[Const(TAG_STR, 3), Const(TAG_STR, 4), Const(TAG_STR, 5)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 10, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("callmethod", ((0, 0), 1, ((0, 1), (0, 2)), None)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("callmethod", ((0, 0), 2, ((0, 1), (0, 2)), None)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"bXana\nbXXa\n")

    def test_string_parse_number_runs_without_fallback(self):
        program = Program(
            strings=["io.print", "parse_number", "  -12.50 ", "1e123456", "1e5", ".25"],
            constants=[
                Const(TAG_STR, 2), Const(TAG_STR, 3), Const(TAG_STR, 4), Const(TAG_STR, 5),
            ],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 17, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("loadk", (3, (0, 3))),
                Instr("callmethod", ((0, 0), 1, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 1), 1, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 2), 1, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("callmethod", ((0, 3), 1, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"-12.5\nnone\n100000\n0.25\n")

    def test_string_padding_methods_run_without_fallback(self):
        program = Program(
            strings=["io.print", "pad_start", "pad_end", "é", "5", "ab"],
            constants=[Const(TAG_STR, 3), Const(TAG_DEC, 4), Const(TAG_STR, 5)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 10, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("callmethod", ((0, 0), 1, ((0, 1), (0, 2)), None)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("callmethod", ((0, 0), 2, ((0, 1), (0, 2)), None)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, "ababé\néabab\n".encode())

    def test_string_index_of_returns_option_without_fallback(self):
        program = Program(
            strings=["io.print", "Option", "none", "some", "index_of", "a🌿b", "b", "value", "xyz"],
            constants=[Const(TAG_STR, 5), Const(TAG_STR, 6), Const(TAG_STR, 8)],
            types=[TypeDecl(1, 1, None, [(2, []), (3, [7])])],
            natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 8, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("callmethod", ((0, 0), 4, ((0, 1),), None)),
                Instr("retval", ((0, 2),)),
                Instr("matchenum", ((0, 2), 3, 1, (0, 3))),
                Instr("native", (0, ((0, 3),), None)),
                Instr("getfield", ((0, 2), 7, (0, 4))),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"true\n2\n")

    def test_string_split_allocates_managed_vector_without_fallback(self):
        program = Program(
            strings=["io.print", "split", "len", "a,b,c", ",", "1"],
            constants=[Const(TAG_STR, 3), Const(TAG_STR, 4), Const(TAG_DEC, 5)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 9, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("callmethod", ((0, 0), 1, ((0, 1), (0, 2)), None)),
                Instr("retval", ((0, 3),)),
                Instr("callmethod", ((0, 3), 2, (), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"2\n")

    def test_string_lines_allocates_managed_vector_without_fallback(self):
        program = Program(
            strings=["io.print", "lines", "len", "a\nb\n"],
            constants=[Const(TAG_STR, 3)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 7, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("callmethod", ((0, 0), 1, (), None)),
                Instr("retval", ((0, 1),)),
                Instr("callmethod", ((0, 1), 2, (), None)),
                Instr("retval", ((0, 2),)),
                Instr("native", (0, ((0, 2),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"2\n")

    def test_vector_join_formats_local_values_without_fallback(self):
        program = Program(
            strings=["io.print", "join", ","],
            constants=[Const(TAG_INT, 10), Const(TAG_INT, 20), Const(TAG_STR, 2)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 8, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("vector", (((0, 0), (0, 1)), (0, 3))),
                Instr("callmethod", ((0, 3), 1, ((0, 2),), None)),
                Instr("retval", ((0, 4),)),
                Instr("native", (0, ((0, 4),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(encode(program), no_fallback=True)
        self.assertEqual(result.stdout, b"10,20\n")

    def test_decimal_arithmetic_helpers_keep_control_in_native_code(self):
        source = """
fn divide(a, b) { a / b }
fn idiv(a, b) { a // b }
fn rem(a, b) { a % b }
fn power(a, b) { a ** b }
fn sequence(x) {
    let i = 0
    while i < 6 {
        x = x + 0.125
        i = i + 1
    }
    (x * 2) / 3
}
print(divide(7, 2), idiv(7, 2), rem(7, 2), power(7, 2), sequence(0.75))
"""
        for target in ("debug", "release"):
            with self.subTest(target=target):
                bytecode = compile_to_bytes(text=source, target=target)
                self.compare_direct_runners(bytecode, b"3.5 3 1 49 1\n", native=(5, 5))

    def test_optional_parameters_use_native_set_jumps(self):
        source = """
fn value(n = 4) { n }
print(value(), value(9))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 2 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"4 9\n")

    def test_numeric_negation_and_decimal_constants_stay_native(self):
        source = """
fn negate(value) { -value }
fn negate_minimum() { -(-9223372036854775807 - 1) }
print(negate(17), negate(-9), negate_minimum())
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 2 function(s) compiled, 3 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"-17 9 9223372036854775808\n")

    @unittest.skipUnless(AOT_RUNNER.is_file(), "build the AOT launcher with make llvm")
    def test_bundled_loop_continues_after_overflow(self):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            source = work / "loop.mh"
            source.write_text(OVERFLOW_LOOP + """
fn label() {
    fn value() {
        let text = "managed"
        if text.starts_with("man") { return text }
        return "unexpected"
    }
    return value()
}
print(label())
""")
            artifact = work / "loop"
            env = {**os.environ, "XDG_CACHE_HOME": str(work / "cache")}
            subprocess.run(
                [sys.executable, "-m", "mah", "build", "--self-contained-llvm", "--target", "release",
                 source, "-o", artifact],
                cwd=ROOT, env=env, check=True, timeout=30,
            )
            result = subprocess.run([artifact], env=env, check=True, capture_output=True, timeout=30)
            self.assertEqual(result.stdout, b"165\n9223372036854775932\nmanaged\n")
            cache, = (work / "cache/mah/llvm").iterdir()
            result = subprocess.run(
                [cache / "bin/mah-llvm", "run", "--stats", artifact],
                env={**env, "MAH_VM_FALLBACK": str(work / "missing")},
                check=True, capture_output=True, timeout=30,
            )
            self.assertEqual(result.stdout, b"165\n9223372036854775932\nmanaged\n")
            self.assertIn(b"4 native call(s)\n", result.stderr)
            self.assertEqual(result.stderr, b"LLVM AOT: 3 function(s) compiled, 4 native call(s)\n")

    @unittest.skipUnless(AOT_RUNNER.is_file(), "build the AOT launcher with make llvm")
    def test_bundle_skips_the_llvm_launcher_for_unsupported_programs(self):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            source = work / "args.mh"
            source.write_text('import process from "std:process"\nprint(process.args())\n')
            artifact = work / "args"
            env = {**os.environ, "XDG_CACHE_HOME": str(work / "cache")}
            subprocess.run(
                [sys.executable, "-m", "mah", "build", "--self-contained-llvm", "--target", "release",
                 source, "-o", artifact],
                cwd=ROOT, env=env, check=True, timeout=30,
            )
            result = subprocess.run(
                [artifact, "one", "two words"], env=env, check=True, capture_output=True, timeout=30
            )
            self.assertEqual(result.stdout, b"[one, two words]\n")
            cache, = (work / "cache/mah/llvm").iterdir()
            self.assertTrue((cache / "bin/fallback-only").is_file())
            self.assertFalse((cache / "bin/mah-llvm").exists())

    def test_guard_type_error_preserves_the_reference_diagnostic(self):
        source = """
fn work(a, b) { a - b }
print("before")
print(work(true, 1))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"",
            no_fallback=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"before\n")

    def test_match_range_opcode_runs_in_the_llvm_driver_without_prelude(self):
        program = Program(
            strings=["io.write", "3", "2", "4", "\n"],
            constants=[Const(TAG_INT, 3), Const(TAG_INT, 2), Const(TAG_INT, 4), Const(TAG_STR, 4)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 4, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("matchrange", ((0, 0), (0, 1), (0, 2), True, (0, 3))),
                Instr("native", (0, ((0, 3),), None)),
                Instr("loadk", (3, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(
            encode(program),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"true\n")

    def test_vector_and_map_values_are_managed_and_traceable(self):
        program = Program(
            strings=["io.write", "1", "\n"],
            constants=[Const(TAG_INT, 1), Const(TAG_STR, 2)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 4, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("vector", (((0, 0),), (0, 1))),
                Instr("not", ((0, 1), (0, 2))),
                Instr("native", (0, ((0, 2),), None)),
                Instr("map", (((0, 0), (0, 0)), (0, 3))),
                Instr("not", ((0, 3), (0, 2))),
                Instr("native", (0, ((0, 2),), None)),
                Instr("loadk", (1, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(
            encode(program),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"falsefalse\n")

    def test_vector_and_map_indexing_and_assignment(self):
        program = Program(
            strings=["io.write", "Index", "index", "IndexAssign", "index_assign", "key", "\n"],
            constants=[Const(TAG_INT, 10), Const(TAG_INT, 0), Const(TAG_STR, 5), Const(TAG_INT, 20), Const(TAG_INT, 30), Const(TAG_STR, 6)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 24, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("loadk", (1, (0, 1))),
                Instr("vector", (((0, 0),), (0, 2))),
                Instr("callmethod", ((0, 2), 2, ((0, 1),), 1)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("loadk", (3, (0, 0))),
                Instr("callmethod", ((0, 2), 4, ((0, 1), (0, 0)), 3)),
                Instr("callmethod", ((0, 2), 2, ((0, 1),), 1)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("loadk", (2, (0, 4))),
                Instr("map", (((0, 4), (0, 0)), (0, 5))),
                Instr("callmethod", ((0, 5), 2, ((0, 4),), 1)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("loadk", (4, (0, 0))),
                Instr("callmethod", ((0, 5), 4, ((0, 4), (0, 0)), 3)),
                Instr("callmethod", ((0, 5), 2, ((0, 4),), 1)),
                Instr("retval", ((0, 6),)),
                Instr("native", (0, ((0, 6),), None)),
                Instr("loadk", (5, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(
            encode(program),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"10202030\n")

    def test_vector_indexing_supports_negative_and_out_of_range_reads(self):
        program = Program(
            strings=["io.write", "Index", "index"],
            constants=[Const(TAG_INT, 7), Const(TAG_INT, -1), Const(TAG_INT, 2)],
            types=[], natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 11, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("vector", (((0, 0),), (0, 1))),
                Instr("loadk", (1, (0, 2))),
                Instr("callmethod", ((0, 1), 2, ((0, 2),), 1)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("loadk", (2, (0, 2))),
                Instr("callmethod", ((0, 1), 2, ((0, 2),), 1)),
                Instr("retval", ((0, 3),)),
                Instr("native", (0, ((0, 3),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(
            encode(program),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"7none")

    def test_match_type_uses_managed_enum_type_identity(self):
        program = Program(
            strings=["io.write", "Shape", "Circle", "\n"],
            constants=[Const(TAG_STR, 3)],
            types=[TypeDecl(1, 1, None, [(2, [])])],
            natives=[NativeRef(0, 1)],
            functions=[FunctionDecl(0, 2, 0)],
            code=[
                Instr("enum", (3, 0, (), (0, 0))),
                Instr("matchtype", ((0, 0), 3, (0, 1))),
                Instr("native", (0, ((0, 1),), None)),
                Instr("loadk", (0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt"),
            ],
            minor=4,
        )
        result = self.compare(
            encode(program),
            stats=b"LLVM JIT: 0 function(s) compiled, 0 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"true\n")

    def test_function_range_opcode_stays_compiled(self):
        program = Program(
            strings=["io.write", "x", "3", "2", "4", "\n"],
            constants=[Const(TAG_INT, 3), Const(TAG_INT, 2), Const(TAG_INT, 4), Const(TAG_STR, 5)],
            types=[], natives=[NativeRef(0, 1)],
            functions=[FunctionDecl(0, 3, 0, params=[]), FunctionDecl(8, 4, 1, params=[(1, False)])],
            code=[
                Instr("closure", (1, (0, 0))),
                Instr("loadk", (0, (0, 1))),
                Instr("call", ((0, 0), ((0, 1),))),
                Instr("retval", ((0, 1),)),
                Instr("native", (0, ((0, 1),), None)),
                Instr("loadk", (3, (0, 2))),
                Instr("native", (0, ((0, 2),), None)),
                Instr("halt"),
                Instr("loadk", (1, (0, 1))),
                Instr("loadk", (2, (0, 2))),
                Instr("matchrange", ((0, 0), (0, 1), (0, 2), True, (0, 3))),
                Instr("ret", ((0, 3),)),
            ],
            minor=4,
        )
        self.compare_direct_runners(encode(program), b"true\n", native=(1, 1))

    def test_range_patterns_stay_compiled(self):
        source = """
fn label(x) {
    match x {
        -3..=1.5 => { "within" }
        3.. => { "high" }
        ..-5 => { "low" }
        "a"..="m" => { "letter" }
        _ => { "other" }
    }
}
print(label(1.5), label(100000000000000000000), label(-6), label("c"), label("z"), label(true), label(2))
"""
        self.compare_direct_runners(
            compile_to_bytes(text=source),
            b"within high low letter other other other\n",
            native=(1, 7),
        )

    def test_type_and_builtin_enum_checks_stay_compiled(self):
        code = [Instr("closure", (1, (0, 0)))]
        for setup in [
            Instr("enum", (3, 0, (), (0, 1))),
            Instr("struct", (4, (), (0, 1))),
            Instr("loadk", (0, (0, 1))),
            Instr("loadk", (1, (0, 1))),
            Instr("enum", (0, 1, ((0, 1),), (0, 1))),
            Instr("enum", (2, 0, ((0, 1),), (0, 1))),
        ]:
            code.extend([
                setup,
                Instr("call", ((0, 0), ((0, 1),))),
                Instr("retval", ((0, 2),)),
                Instr("native", (0, ((0, 2),), None)),
            ])
        code.append(Instr("halt"))
        match_entry = len(code)
        code.extend(
            Instr("matchtype", ((0, 0), type_index, (0, dest)))
            for dest, type_index in enumerate((3, 4, 0, 1, 2), start=1)
        )
        code.extend([
            Instr("matchenum", ((0, 0), 1, 0, (0, 6))),
            Instr("matchenum", ((0, 0), 2, 0, (0, 7))),
            Instr("vector", (tuple((0, slot) for slot in range(1, 8)), (0, 0))),
            Instr("ret", ((0, 0),)),
        ])
        artifact = encode(Program(
            strings=["io.print", "Shape", "Circle", "Point", "1.25", "value"],
            constants=[Const(TAG_DEC, 4), Const(TAG_NONE)],
            types=[TypeDecl(1, 1, None, [(2, [])]), TypeDecl(0, 3, [])],
            natives=[NativeRef(0, 1)],
            functions=[FunctionDecl(0, 3, 0, params=[]),
                       FunctionDecl(match_entry, 8, 1, params=[(5, False)])],
            code=code, minor=4,
        ))
        expected = (
            b"[true, false, false, false, false, false, false]\n"
            b"[false, true, false, false, false, false, false]\n"
            b"[false, false, false, false, false, false, false]\n"
            b"[false, false, true, false, false, false, false]\n"
            b"[false, false, true, false, false, false, false]\n"
            b"[false, false, false, false, true, false, true]\n"
        )
        self.compare_direct_runners(artifact, expected, native=(1, 6))

    def test_unmatched_patterns_preserve_output_and_location_without_fallback(self):
        for source, position in [
            ('print("before")\nmatch 3 { 1 => { 0 } }\n', "#2:1"),
            ('fn check(x) { match x { 1 => { 0 } } }\nprint("before")\ncheck(3)\n', "#1:15"),
        ]:
            for target in ("debug", "release"):
                with self.subTest(position=position, target=target):
                    location = f" at position {position}" if target == "debug" else ""
                    self.compare_direct_runners(
                        compile_to_bytes(text=source, target=target),
                        b"before\n",
                        error=f"RuntimeError: No pattern in 'match' matched the value{location}\n".encode(),
                    )

    def test_bytecode_versions_run_without_fallback(self):
        program = Program(
            strings=["io.print"], constants=[Const(TAG_INT, 42)], types=[], natives=[NativeRef(0, 1)],
            functions=[FunctionDecl(0, 2, 0), FunctionDecl(5, 1, 0)],
            code=[
                Instr("closure", (1, (0, 0))),
                Instr("call", ((0, 0), ())),
                Instr("retval", ((0, 1),)),
                Instr("native", (0, ((0, 1),), None)),
                Instr("halt"),
                Instr("loadk", (0, (0, 0))),
                Instr("ret", ((0, 0),)),
            ],
        )
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            path = work / "case.mahc"
            obj = work / "program.o"
            image = work / "program.so"
            launcher = work / "mah-llvm"
            if AOT_RUNNER.is_file():
                shutil.copy2(AOT_RUNNER, launcher)
            env = {**os.environ, "MAH_VM_FALLBACK": str(work / "missing")}
            for minor in range(MINOR + 1):
                with self.subTest(version=f"{MAJOR}.{minor}"):
                    program.minor = minor
                    path.write_bytes(encode(program))
                    commands = {
                        "Python": [sys.executable, "-m", "mah", "runc", "--vm", "python", path],
                        "Rust": [RUST_VM, "run", path],
                        "JIT": [LLVM_VM, "run", "--stats", path],
                    }
                    if launcher.is_file():
                        subprocess.run(
                            [LLVM_VM, "emit-object", path, obj],
                            check=True, capture_output=True, timeout=30,
                        )
                        subprocess.run(
                            ["cc", "-shared", "-nostdlib", "-Wl,--no-undefined", "-o", image, obj],
                            check=True, capture_output=True, timeout=30,
                        )
                        commands["AOT"] = [launcher, "run", "--stats", path]
                    expected_stderr = {
                        "JIT": b"LLVM JIT: 1 function(s) compiled, 1 native call(s)\n",
                        "AOT": b"LLVM AOT: 1 function(s) compiled, 1 native call(s)\n",
                    }
                    for backend, command in commands.items():
                        with self.subTest(backend=backend):
                            result = subprocess.run(
                                command, cwd=ROOT, env=env, capture_output=True, timeout=30,
                            )
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(result.stdout, b"42\n")
                            self.assertEqual(result.stderr, expected_stderr.get(backend, b""))

    def test_managed_strings_cross_the_native_call_boundary(self):
        source = """
fn choose(flag, text) {
    if flag { return text }
    return "loaded in native code"
}
print(choose(true, "passed from the driver"))
print(choose(false, "discarded"))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 2 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"passed from the driver\nloaded in native code\n")

    def test_managed_truthiness_stays_compiled(self):
        source = """
fn flags(value) {
    let branch = if value { "yes" } else { "no" }
    [!value, branch]
}
print(flags(""), flags("x"), flags(1.25), flags(0.0))
print(flags([]), flags([:]), flags(some(false)), flags(none))
"""
        expected = (
            b"[true, no] [false, yes] [false, yes] [true, no]\n"
            b"[false, yes] [false, yes] [false, yes] [true, no]\n"
        )
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(1, 8),
                )

    def test_local_continuation_can_call_compiled_callees(self):
        source = """
fn outer(n, name) {
    let before = n + 4
    fn twice(x) { x * 2 }
    fn identity(text) { text }
    let result = twice(...[before])
    if identity(name) { return result + 1 }
    return result
}
print(outer(3, "Mah"), outer(3, ""))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=re.compile(
                rb"LLVM JIT: [1-9][0-9]* function\(s\) compiled, [1-9][0-9]* native call\(s\)\n"
                rb"LLVM: [1-9][0-9]* guard exit\(s\) resumed locally\n"
            ),
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"15 14\n")

    def test_captured_nested_call_runs_without_fallback(self):
        source = """
fn outer(x) {
    fn add(y) { x + y }
    return add(2)
}
print(outer(5))
"""
        self.compare_direct_runners(compile_to_bytes(text=source), b"7\n")

    def test_escaping_closures_share_captures_and_preserve_identity(self):
        source = """
fn counter(seed) {
    let total = seed
    fn increment(step = 1) { total = total + step; total }
    increment()
    increment
}
fn outer(initial) {
    fn middle(delta) {
        fn leaf() { initial = initial + delta; initial }
        leaf
    }
    middle
}
fn sum(n, acc = 0) {
    if n == 0 { return acc }
    sum(n - 1, acc: acc + n)
}
let first = counter(10)
let other = counter(100)
let alias = first
let middle = outer(2)
let add_three = middle(3)
let add_four = middle(4)
print(first(step: 2), alias(), other(), first == alias, first == other)
print(add_three(), add_four(), add_three(), sum(8))
"""
        expected = b"13 14 102 true false\n5 9 12 36\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(compile_to_bytes(text=source, target=target), expected)

    def test_collector_traces_escaping_closures_and_reclaims_frame_cycles(self):
        source = """
struct Record { text }
fn retain(record) {
    fn saved() { record.text }
    saved
}
fn churn(n) {
    let i = 0
    while i < n {
        let thrown_away = retain(Record { text: "gone" })
        i = i + 1
    }
    i
}
let saved = retain(Record { text: "still here" })
print(churn(160), saved())
"""
        bytecode = compile_to_bytes(text=source)
        self.compare_direct_runners(bytecode, b"160 still here\n")
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "case.mahc"
            path.write_bytes(bytecode)
            result = subprocess.run(
                [LLVM_VM, "run", "--profile", path],
                env={**os.environ, "MAH_VM_FALLBACK": str(Path(work) / "missing")},
                check=True, capture_output=True, timeout=30,
            )
            self.assertRegex(result.stderr, rb"LLVM GC: [1-9][0-9]* collection\(s\), [1-9][0-9]* object\(s\) reclaimed")

    def test_function_keywords_defaults_and_rest_match_all_runners(self):
        source = """
fn scale(value, factor = 2, offset = 0) { value * factor + offset }
fn relay(value) {
    fn nested(a, b = 2) { a * b }
    return nested(b: 3, a: value)
}
fn defaulted(n = 88) { n }
fn take(first = 9, ...extra, **unused) { extra }
fn keys(first = 9, ...unused, **named) { named }
print(scale(4), scale(offset: 1, value: 4, factor: 3), relay(5))
print(defaulted(n: none), defaulted())
let rest = take(...[0, "芽", "き"], **["ignored": 1])
print(rest[0], rest[1], take().len())
let named = keys(first: 3, **["c": "sea", "b": "bee"])
print(named["c"], named["b"], keys().len())
"""
        expected = "8 13 15\nnone 88\n芽 き 0\nsea bee 0\n".encode()
        for target in ("debug", "release"):
            with self.subTest(target=target):
                bytecode = compile_to_bytes(text=source, target=target)
                self.compare_direct_runners(bytecode, expected)

    def test_registered_trait_spread_and_callable_field_methods_match_all_runners(self):
        source = """
trait Multiplied { fn measure(self, amount) }
struct Gauge { base }
impl Gauge {
    fn measure(self, amount = 2) { self.base + amount }
}
impl Multiplied for Gauge {
    fn measure(self, amount) { self.base * amount }
}
trait Description { fn describe(self) }
fn identified(x) { x + 1 }
impl Description for identified {
    fn describe(self) { self(8) }
}
struct Handler { action }
fn nested(receiver, amount) { receiver.measure(amount: amount) }
let gauge = Gauge { base: 6 }
let handler = Handler { action: identified }
print(gauge.measure(), nested(gauge, 4), Multiplied.measure(gauge, amount: 3))
print(gauge.measure(...[], **["amount": 5]), handler.action(3), identified.describe())
"""
        expected = b"8 10 18\n11 4 9\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(compile_to_bytes(text=source, target=target), expected)

    def test_registered_printable_override_preserves_reference_dispatch(self):
        source = """
struct Badge { }
impl Printable for Badge {
    fn to_string(self) -> String { "overridden" }
}
print(Badge {})
"""
        result = self.compare(compile_to_bytes(text=source), stats=b"LLVM JIT: using interpreter fallback\n")
        self.assertEqual(result.stdout, b"overridden\n")

    def test_string_methods_stay_native_across_helpers(self):
        source = """
fn classify(text, prefix) {
    let n = text.len()
    if text.starts_with(prefix) {
        if text.contains("é") {
            if text.ends_with("!") { return n }
        }
    }
    return 0
}
print(classify("aé!", "a"), classify("aé!", "b"), classify("aé", "a"))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 1 function(s) compiled, 3 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"3 0 0\n")

    def test_string_method_type_error_preserves_diagnostics(self):
        source = """
fn starts(text, prefix) { text.starts_with(prefix) }
print(starts("Mah", 1))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: using interpreter fallback\n",
        )
        self.assertEqual(result.returncode, 1)

    def test_decimal_values_cross_native_entries_and_returns_without_guard_exits(self):
        huge = "1" + "0" * 100
        source = f"""
fn identity(x) {{ x }}
fn literal() {{ 0.125 }}
print(identity(1.25), identity(9223372036854775808), identity({huge}), literal())
"""
        expected = f"1.25 9223372036854775808 {huge} 0.125\n".encode()
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(compile_to_bytes(text=source, target=target), expected, native=(2, 4))

    def test_fallback_preserves_output_and_error_location(self):
        source = """
fn identity(n) { n }
print("once", identity(7))
fn read(text) { text.char_at(9) }
read("a")
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: using interpreter fallback\n",
        )
        self.assertEqual(result.stdout, b"once 7\n")
        self.assertIn(b"char_at index 9 is out of range for a String of length 1 at position #4", result.stderr)

    def test_malformed_file_reports_the_same_error_without_fallback(self):
        result = self.compare(b"invalid", no_fallback=True)
        self.assertEqual(result.returncode, 2)

    def test_section_validation_precedes_execution_without_fallback(self):
        program = Program(
            strings=["io.print"], constants=[Const(TAG_INT, 42)], types=[],
            natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 1, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt"),
            ],
        )
        bytecode = encode(program)
        skipped = self.compare(bytecode + b"\xfe\x01\xff", no_fallback=True)
        self.assertEqual((skipped.returncode, skipped.stdout), (0, b"42\n"))
        for extra, error in (
            (b"\x7f\x00", b"unknown required section 0x7f"),
            (b"\x06\x00", b"duplicate required section 0x06"),
            (b"\x07\x00", b"unknown required section 0x07"),
            (b"\x80\x02\x00\x00" * 2, b"duplicate DEBUG section"),
        ):
            with self.subTest(section=extra.hex()):
                result = self.compare(bytecode + extra, no_fallback=True)
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn(error, result.stderr)

    def test_cli_inspects_and_profiles_without_fallback(self):
        bytecode = encode(Program(
            strings=["io.print"], constants=[Const(TAG_INT, 42)], types=[],
            natives=[NativeRef(0, 1)], functions=[FunctionDecl(0, 1, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("halt"),
            ],
        ))
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "case.mahc"
            path.write_bytes(bytecode)
            env = {**os.environ, "MAH_VM_FALLBACK": str(Path(work) / "missing")}
            runners = [("JIT", LLVM_VM)]
            if AOT_RUNNER.is_file():
                runners.append(("AOT", AOT_RUNNER))
            for mode, runner in runners:
                with self.subTest(mode=mode):
                    def invoke(*args):
                        return subprocess.run(
                            [runner, *args], env=env, capture_output=True, timeout=30,
                        )

                    version = invoke("--version")
                    self.assertEqual((version.returncode, version.stderr), (0, b""))
                    self.assertRegex(version.stdout, rb"^mah-llvm \S+ \(LLVM [^,]+, [^)]+\)\n$")

                    coverage = invoke("coverage", path)
                    self.assertEqual((coverage.returncode, coverage.stderr), (0, b""))
                    self.assertIn(b"\tloadk\t1\n", coverage.stdout)
                    self.assertIn(b"native\tdriver\tio.print\t1\n", coverage.stdout)

                    for flag in ("--stats", "--profile"):
                        report = invoke("run", flag, path)
                        self.assertEqual((report.returncode, report.stdout), (0, b"42\n"))
                        self.assertIn(f"LLVM {mode}: 0 function(s) compiled".encode(), report.stderr)
                        self.assertEqual(b"LLVM profile: compile_ns=" in report.stderr, flag == "--profile")

                    usage = invoke("unknown-command")
                    self.assertEqual((usage.returncode, usage.stdout), (2, b""))
                    self.assertTrue(usage.stderr.startswith(b"usage: mah-llvm "))

    def test_profile_reports_unsupported_native_declaration(self):
        source = 'import process from "std:process"\nprint(process.args())\n'
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "case.mahc"
            path.write_bytes(compile_to_bytes(text=source))
            result = subprocess.run(
                [LLVM_VM, "run", "--profile", path, "input"],
                env={**os.environ, "MAH_VM_FALLBACK": str(RUST_VM)},
                check=True, capture_output=True, timeout=30,
            )
        self.assertEqual(result.stdout, b"[input]\n")
        self.assertIn(b'LLVM profile: unsupported native declaration "process.args"\n', result.stderr)

    def test_collector_traces_suspended_frames_and_reclaims_cycles(self):
        source = """
struct Node { text, child }
fn outer(n) {
    let tail = Node { text: "live", child: none }
    let head = Node { text: "", child: tail }
    fn churn(n) {
        let i = 0
        while i < n {
            let a = Node { text: "garbage", child: none }
            let b = Node { text: "", child: a }
            a.child = b
            i = i + 1
        }
        return i
    }
    let count = churn(n)
    if count > 0 { return head.child.text }
    return "bad count"
}
print(outer(1000))
"""
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "case.mahc"
            path.write_bytes(compile_to_bytes(text=source))
            baseline = subprocess.run([RUST_VM, "run", path], check=True, capture_output=True, timeout=30)
            result = subprocess.run(
                [LLVM_VM, "run", "--profile", path],
                env={**os.environ, "MAH_VM_FALLBACK": str(Path(work) / "missing")},
                check=True, capture_output=True, timeout=30,
            )
            if AOT_RUNNER.is_file():
                source_file = Path(work) / "cycles.mh"
                source_file.write_text(source)
                artifact = Path(work) / "cycles"
                env = {**os.environ, "XDG_CACHE_HOME": str(Path(work) / "cache")}
                subprocess.run(
                    [sys.executable, "-m", "mah", "build", "--self-contained-llvm", "--target", "release",
                     source_file, "-o", artifact],
                    cwd=ROOT, env=env, check=True, timeout=30,
                )
                bundled = subprocess.run([artifact], env=env, check=True, capture_output=True, timeout=30)
                self.assertEqual(bundled.stdout, baseline.stdout)
                cache, = (Path(work) / "cache/mah/llvm").iterdir()
                aot = subprocess.run(
                    [cache / "bin/mah-llvm", "run", "--profile", artifact],
                    env={**env, "MAH_VM_FALLBACK": str(Path(work) / "missing")},
                    check=True, capture_output=True, timeout=30,
                )
                self.assertEqual(aot.stdout, baseline.stdout)
                self.assertIn(b"LLVM GC:", aot.stderr)
        self.assertEqual(result.stdout, baseline.stdout)
        self.assertEqual(result.stdout, b"live\n")
        self.assertRegex(result.stderr, rb"LLVM GC: [1-9][0-9]* collection\(s\), [1-9][0-9]{2,} object\(s\) reclaimed")

    def test_struct_aliases_survive_calls(self):
        source = """
struct Node { value }
fn make(value) { Node { value: value } }
fn update(node, value) { node.value = value; return node.value }
let node = make("before")
let alias = node
print(update(node, "after"), alias.value)
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=b"LLVM JIT: 2 function(s) compiled, 2 native call(s)\n",
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"after after\n")

    def test_record_construction_stays_compiled_across_collection(self):
        source = """
struct Empty {}
struct Entry { label, amount, callback }
enum Result { Hit { entry }, Miss }
fn increment(x) { x + 1 }
fn build(amount, callback, present) {
    if !present { return none }
    let entry = Entry { label: "amount=" + amount, amount: amount, callback: callback }
    let saved = Result.Hit { entry: entry }
    let i = 0
    while i < 256 {
        let temporary = Result.Hit { entry: Entry { label: "temp", amount: i, callback: callback } }
        i = temporary.entry.amount + 1
    }
    some(saved)
}
fn empty() { Empty {} }
fn miss() { Result.Miss }
let result = build(9223372036854775808, increment, true)
let alias = result.value.entry
print(alias.label, alias.amount, alias.callback(4))
print(empty() == empty(), miss() == miss(), build(1, increment, false) == none)
"""
        expected = b"amount=9223372036854775808 9223372036854775808 5\nfalse false true\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(4, 7),
                )

    def test_record_field_access_and_matching_stay_compiled(self):
        source = """
struct Sample { amount }
fn update(sample, amount) {
    sample.amount = amount
    sample.amount
}
fn read_sample(value) {
    match value {
        Sample { amount } => { amount }
        _ => { -1 }
    }
}
fn unwrap(value) {
    match value {
        some(amount) => { amount }
        none => { 0 }
        _ => { -1 }
    }
}
let sample = Sample { amount: 0 }
let alias = sample
print(update(sample, 9223372036854775808), read_sample(alias), read_sample(1.25))
print(update(sample, 1.25), alias.amount, unwrap(some(1.25)), unwrap(none), unwrap(1.25))
"""
        expected = b"9223372036854775808 9223372036854775808 -1\n1.25 1.25 1.25 0 -1\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(3, 7),
                )

    def test_captured_values_stay_compiled_through_moves_returns_and_construction(self):
        source = """
struct Sample { amount }
let current = 1.25
let label = "live"
fn update(next) {
    let before = current
    current = next
    [before, Sample { amount: current }, some(current), ["label": label, "value": current]]
}
fn read() { return current }
print(update(9223372036854775808), read())
print(update(2.5), read())
"""
        expected = (
            b"[1.25, Sample { amount: 9223372036854775808 }, some(9223372036854775808), "
            b"[label: live, value: 9223372036854775808]] 9223372036854775808\n"
            b"[9223372036854775808, Sample { amount: 2.5 }, some(2.5), [label: live, value: 2.5]] 2.5\n"
        )
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(2, 4),
                )

    def test_arithmetic_indexing_and_matching_use_live_captured_values(self):
        source = """
struct Sample { amount }
let sample = Sample { amount: 0 }
let items = [0]
let key = -1
let amount = 1.25
let option = some(false)
fn apply(next) {
    let negated = -amount
    amount = next + amount
    sample.amount = amount
    items[key] = sample.amount
    let range = match amount { 2..=4 => { "within" } _ => { "outside" } }
    let flag = match option { some(value) => { value } none => { true } }
    let field = match sample { Sample { amount: value } => { value } _ => { 0 } }
    [negated, range, flag, field, items[key]]
}
print(apply(1.25), items)
print(apply(9223372036854775808), sample)
"""
        expected = (
            b"[-1.25, within, false, 2.5, 2.5] [2.5]\n"
            b"[-2.5, outside, false, 9223372036854775810.5, 9223372036854775810.5] "
            b"Sample { amount: 9223372036854775810.5 }\n"
        )
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(1, 2),
                )

    def test_collection_construction_stays_compiled_across_collection(self):
        source = """
fn build(key, alternate, value) {
    let shared = [value, 9223372036854775808]
    let map = [key: "discarded", true: "boolean", "tail": shared, 1: "whole", alternate: shared]
    let last = [:]
    let i = 0
    while i < 256 {
        last = [i: [i]]
        i = i + 1
    }
    [map, shared, [], [:], last, [], [:]]
}
let result = build(1.50, 1.5, "live")
let map = result[0]
let shared = result[1]
print(map.keys(), map[1.5] == shared, map["tail"] == shared, map[true])
shared[0] = "changed"
print(result[1], result[2], result[3], result[4])
print(result[2] == result[5], result[3] == result[6])
"""
        expected = (
            b"[1.5, true, tail, 1] true true boolean\n"
            b"[changed, 9223372036854775808] [] [:] [255: [255]]\n"
            b"false false\n"
        )
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(1, 1),
                )

    def test_collection_indexing_and_assignment_stay_compiled(self):
        source = """
fn update(items, labels, text, amount) {
    let old = items.index(-1)
    items[-1.0] = amount
    labels[1.50] = items[-1]
    [old, labels[1.5], text[-2], items[1.25], labels["missing"]]
}
let items = ["first", "last"]
let alias = items
let labels = [1.5: 0]
print(update(items, labels, "A🌿B", 9223372036854775808))
print(alias, labels)
"""
        expected = (
            b"[last, 9223372036854775808, " + "🌿".encode() + b", none, none]\n"
            b"[first, 9223372036854775808] [1.5: 9223372036854775808]\n"
        )
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(1, 1),
                )

    def test_compiled_index_call_preserves_registered_dispatch(self):
        source = """
struct Grid { base }
impl Index for Grid {
    fn index(self, key) { self.base + key }
}
fn lookup(grid, key) { grid[key] }
print(lookup(Grid { base: 4 }, 5))
"""
        self.compare_direct_runners(compile_to_bytes(text=source), b"9\n", native=(2, 2))

    def test_registered_callable_field_and_native_methods_stay_compiled(self):
        source = """
struct Gauge { base, callback }
impl Gauge {
    fn choose(self, offset = 3) { self.base + offset }
    fn len(self) { self.base }
}
fn double(value) { value * 2 }
fn run(gauge, values) {
    values.push(gauge.choose(offset: 1.25))
    [values.len(), gauge.callback(values[-1]), "hi".len(), gauge.len()]
}
let gauge = Gauge { base: 4, callback: double }
let values = []
print(run(gauge, values), values)
"""
        expected = b"[1, 10.5, 2, 4] [5.25]\n"
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(4, 4),
                )

    def test_collection_slices_stay_compiled_with_exact_bounds(self):
        source = """
fn slice(value, range) { value[range] }
fn ranges(items, text) {
    [items[..=9223372036854775807], items[-9223372036854775809..],
     items[4..1], items[1..3], items[..=-2], text[1..=2],
     text[-2..], text[..1000000000000000000000000000000]]
}
let items = [0, [1], 2, 3]
let selected = slice(items, 1..=2)
selected[0][0] = 9
selected[1] = 8
print(items, selected)
print(ranges(items, "a🌿éz"))
"""
        expected = (
            "[0, [9], 2, 3] [[9], 8]\n"
            "[[0, [9], 2, 3], [0, [9], 2, 3], [], [[9], 2], [0, [9], 2], 🌿é, éz, a🌿éz]\n"
        ).encode()
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), expected, native=(2, 2),
                )

    def test_collection_errors_preserve_output_and_location_without_fallback(self):
        prefix = 'print("before")\n'
        read = "fn read(items, key) { items[key] }\n" + prefix
        update = "fn update(items, key) { items[key] = 2 }\n" + prefix
        map_key = "Map keys must be a String, Number, or Bool, got Vector"
        out_of_range = "is out of range for a Vector of length 1 (use push to add items)"
        cases = [
            (prefix + "let key = []\nlet map = [key: 1]\n", map_key, "#3:11"),
            ("fn make(key) { [key: 1] }\n" + prefix + "make([])\n", map_key, "#1:16"),
            (read + 'read("🌿", false)\n', "String index must be a Number, got Bool", "#1:28"),
            (read + "read([1], false)\n", "Vector index must be a Number, got Bool", "#1:28"),
            (read + "read([:], [])\n", map_key, "#1:28"),
            (
                read + 'read("abc", 0.5..2)\n',
                "String slice bounds must be integer Numbers, got 0.5", "#1:28",
            ),
            (
                read + 'read([1], .."end")\n',
                "Vector slice bounds must be integer Numbers, got String", "#1:28",
            ),
            (update + "update([:], [])\n", map_key, "#1:30"),
            (update + "update([1], -2)\n", f"Vector index -2 {out_of_range}", "#1:30"),
            (update + "update([1], 0.5)\n", f"Vector index 0.5 {out_of_range}", "#1:30"),
            (
                update + "update([1], 0..1)\n",
                "Can't assign to a Vector slice (v[a..b] = ...); assign items one at a time",
                "#1:30",
            ),
        ]
        for source, message, position in cases:
            for target in ("debug", "release"):
                with self.subTest(message=message, position=position, target=target):
                    location = f" at position {position}" if target == "debug" else ""
                    self.compare_direct_runners(
                        compile_to_bytes(text=source, target=target),
                        b"before\n",
                        error=f"RuntimeError: {message}{location}\n".encode(),
                    )

    def test_field_errors_preserve_output_and_location_without_fallback(self):
        cases = [
            (
                'print("before")\nlet value = 1.25\nvalue.amount\n',
                "Tried to access field 'amount' on a non-struct value (Number)", "#3:7",
            ),
            (
                'struct Sample { amount }\nfn add(x) { x.missing = 5 }\n'
                'print("before")\nadd(Sample { amount: 0 })\n',
                "'Sample' has no field 'missing'", "#2:15",
            ),
            (
                'fn read(x) { x.amount }\nfn nested(x) { read(x) }\n'
                'print("before")\nnested(1.25)\n',
                "Tried to access field 'amount' on a non-struct value (Number)", "#1:16",
            ),
            (
                'fn write(x) { x.value = 2 }\nprint("before")\nwrite(none)\n',
                "'Option' has no field 'value'", "#1:17",
            ),
        ]
        for source, message, position in cases:
            for target in ("debug", "release"):
                with self.subTest(message=message, position=position, target=target):
                    location = f" at position {position}" if target == "debug" else ""
                    self.compare_direct_runners(
                        compile_to_bytes(text=source, target=target),
                        b"before\n",
                        error=f"RuntimeError: {message}{location}\n".encode(),
                    )

        imported = encode(Program(
            strings=["amount", "main.mh", "helper.mh"],
            constants=[Const(TAG_INT, 1)],
            types=[], natives=[], functions=[FunctionDecl(0, 2, 0)],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("getfield", ((0, 0), 0, (0, 1))),
                Instr("halt"),
            ],
            debug=DebugInfo(files=[1, 2], runs=[(0, 0, 1, 1), (1, 1, 4, 3)]),
        ))
        self.compare_direct_runners(
            imported, b"",
            error=b"RuntimeError: Tried to access field 'amount' on a non-struct value (Number) "
                  b"at position helper.mh#4:3\n",
        )

    def test_numeric_errors_preserve_output_and_location_without_fallback(self):
        cases = [
            ("x / y", "2, 0", "Division by zero"),
            ("x // y", "2, 0", "Division by zero"),
            ("x % y", "2.5, 0", "Division by zero"),
            ("x ** y", "0, -1", "Division by zero"),
            ("x ** y", "-1, 0.5", "Cannot raise a negative Number to a fractional power"),
            ("x ** y", "0, 0", "Undefined operation: 0 ** 0"),
            ("x ** y", "10, 1000000", "Numeric overflow"),
            ("x * y", '"text", 1.5', "Cannot apply '*' to String and Number"),
            ("x - y", "true, 2", "Cannot apply '-' to Bool and Number"),
            ("x < y", '2, "text"', "Cannot compare Number and String with '<'"),
            ("-x", '"text", 0', "Cannot negate String"),
        ]
        for expression, args, message in cases:
            source = f'fn calc(x, y) {{ {expression} }}\nprint("before")\ncalc({args})\n'
            for target in ("debug", "release"):
                with self.subTest(expression=expression, args=args, target=target):
                    column = 17 if expression == "-x" else 19
                    location = f" at position #1:{column}" if target == "debug" else ""
                    self.compare_direct_runners(
                        compile_to_bytes(text=source, target=target),
                        b"before\n",
                        error=f"RuntimeError: {message}{location}\n".encode(),
                    )

    def test_records_preserve_decimal_and_callable_fields_and_print_structurally(self):
        source = """
struct Sample { amount, callback }
enum Reading { Value { amount }, Empty }
fn increment(x) { x + 1 }
fn revise(sample, value) {
    sample.amount = value
    Reading.Value { amount: sample.amount }
}
fn labeled(value) { "reading=" + value }
let sample = Sample { amount: 1.25, callback: increment }
let alias = sample
print(sample)
let updated = revise(sample, 9223372036854775808)
print(updated, alias.callback(4))
print([alias, Reading.Empty], ["amount": alias.amount], [:])
print(labeled(updated))
"""
        expected = (
            b"Sample { amount: 1.25, callback: <fn increment> }\n"
            b"Reading.Value { amount: 9223372036854775808 } 5\n"
            b"[Sample { amount: 9223372036854775808, callback: <fn increment> }, Reading.Empty] "
            b"[amount: 9223372036854775808] [:]\n"
            b"reading=Reading.Value { amount: 9223372036854775808 }\n"
        )
        self.compare_direct_runners(compile_to_bytes(text=source), expected)

    def test_runtime_error_values_stay_compiled(self):
        source = """
fn make_error() { RuntimeError.DivisionByZero { message: "division" } }
fn describe(value) {
    match value {
        RuntimeError.DivisionByZero { message } => { message }
        RuntimeError.Internal { message } => { message }
        _ => { "other" }
    }
}
let error = make_error()
let alias = error
let duplicate = make_error()
print(error == alias, error == duplicate)
error.message = "updated"
print(error, alias.message, describe(error), describe(duplicate))
print(describe(RuntimeError.Internal { message: "internal" }), describe(none))
"""
        expected = (
            b"true false\n"
            b"RuntimeError.DivisionByZero { message: updated } updated updated division\n"
            b"internal other\n"
        )
        self.compare_direct_runners(compile_to_bytes(text=source), expected, native=(2, 6))

    def test_explicit_throws_are_caught_in_same_frame(self):
        source = """
struct Rejected { code }
impl Error for Rejected { fn message(self) { "rejected" } }
fn handle(err, should_throw) {
    try {
        try {
            if should_throw { throw err }
            "ok"
        } catch {
            RuntimeError.Internal { message } => { message }
        }
    } catch {
        caught: RuntimeError => {
            if caught == err { caught.message } else { "wrong value" }
        }
    }
}
let internal = RuntimeError.Internal { message: "inner" }
let division = RuntimeError.DivisionByZero { message: "outer" }
let result = try { throw internal } catch {
    RuntimeError.Internal { message } => { message }
}
let rejected = try { throw Rejected { code: 23 } } catch {
    caught: Rejected => { caught.code }
}
print(result, handle(internal, true), handle(division, true), handle(internal, false))
print(rejected)
"""
        for target in ("debug", "release"):
            with self.subTest(target=target):
                self.compare_direct_runners(
                    compile_to_bytes(text=source, target=target), b"inner inner outer ok\n23\n"
                )

    def test_unsupported_exception_paths_replay_with_fallback(self):
        cases = {
            "runtime fault": """
fn divide(value) {
    try { 1 / value } catch {
        RuntimeError.DivisionByZero { message } => { message }
    }
}
print("before")
print(divide(0))
""",
            "invalid throw": """
print("before")
print(try { throw 5 } catch { e: RuntimeError => { e.message } })
""",
            "cross-frame throw": """
fn fail() { throw RuntimeError.Internal { message: "across frames" } }
print("before")
print(try { fail() } catch { e: RuntimeError => { e.message } })
""",
            "active defer": """
print("before")
print(try {
    defer { print("deferred") }
    throw RuntimeError.Internal { message: "caught" }
} catch { e: RuntimeError => { e.message } })
""",
        }
        for path, source in cases.items():
            with self.subTest(path=path):
                self.compare(
                    compile_to_bytes(text=source),
                    stats=b"LLVM JIT: using interpreter fallback\n",
                )

    def test_try_success_stays_compiled(self):
        source = """
fn add(value) {
    try { value + 5 } catch { _ => { -1 } }
}
print(add(4))
"""
        self.compare_direct_runners(compile_to_bytes(text=source), b"9\n", native=(1, 1))

    def test_native_type_name_uses_display_names_and_distinguishes_none(self):
        code = [Instr("closure", (1, (0, 0)))]
        for setup in [
            Instr("loadk", (0, (0, 1))),
            Instr("enum", (0, 1, ((0, 1),), (0, 1))),
            Instr("loadk", (1, (0, 1))),
            Instr("loadk", (2, (0, 1))),
            Instr("loadk", (3, (0, 1))),
            Instr("loadk", (4, (0, 1))),
            Instr("loadk", (5, (0, 1))),
            Instr("vector", ((), (0, 1))),
            Instr("map", ((), (0, 1))),
            Instr("move", ((0, 0), (0, 1))),
            Instr("struct", (3, (), (0, 1))),
            Instr("enum", (4, 0, (), (0, 1))),
            Instr("enum", (2, 8, ((0, 1),), (0, 1))),
        ]:
            code.extend([
                setup,
                Instr("call", ((0, 0), ((0, 1),))),
                Instr("retval", ((0, 2),)),
                Instr("native", (0, ((0, 2),), None)),
            ])
        code.append(Instr("halt"))
        type_name_entry = len(code)
        code.extend([
            Instr("native", (1, ((0, 0),), (0, 0))),
            Instr("ret", ((0, 0),)),
        ])
        artifact = encode(Program(
            minor=7,
            strings=["io.print", "value.type_name", "1.25", "", "__mah_m12_Point",
                     "__mah_m2_Shape", "Empty", "value"],
            constants=[Const(TAG_NONE), Const(TAG_FALSE), Const(TAG_STR, 3),
                       Const(TAG_INT, 1), Const(TAG_DEC, 2), Const(TAG_INT, 2**63)],
            types=[TypeDecl(0, 4, []), TypeDecl(1, 5, variants=[(6, [])])],
            natives=[NativeRef(0, 1), NativeRef(1, 1)],
            functions=[FunctionDecl(0, 3, 0, params=[]),
                       FunctionDecl(type_name_entry, 1, 1, params=[(7, False)])],
            code=code,
        ))
        expected = (
            b"None\nOption\nBool\nString\nNumber\nNumber\nNumber\n"
            b"Vector\nMap\nFunction\nPoint\nShape\nRuntimeError\n"
        )
        self.compare_direct_runners(artifact, expected, native=(1, 13))

    def test_native_type_name_writes_explicit_and_return_slots(self):
        artifact = encode(Program(
            minor=7,
            strings=["io.print", "value.type_name"],
            constants=[Const(TAG_FALSE)],
            types=[],
            natives=[NativeRef(0, 1), NativeRef(1, 1)],
            functions=[FunctionDecl(0, 3, 0, params=[]), FunctionDecl(9, 1, 0, params=[])],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("native", (1, ((0, 0),), None)),
                Instr("retval", ((0, 1),)),
                Instr("native", (0, ((0, 1),), None)),
                Instr("closure", (1, (0, 2))),
                Instr("call", ((0, 2), ())),
                Instr("retval", ((0, 1),)),
                Instr("native", (0, ((0, 1),), None)),
                Instr("halt"),
                Instr("native", (1, ((1, 0),), (1, 0))),
                Instr("native", (1, ((1, 0),), None)),
                Instr("retval", ((0, 0),)),
                Instr("ret", ((0, 0),)),
            ],
        ))
        self.compare_direct_runners(artifact, b"Bool\nString\n", native=(1, 1))

    def test_native_string_chars_preserves_code_points_across_collection(self):
        samples = ["aé🌿e\u0301\u200d🌿", "".join(chr(0x4E00 + i) for i in range(160))]
        code = [
            Instr("loadk", (0, (0, 0))),
            Instr("native", (1, ((0, 0),), (0, 1))),
            Instr("native", (1, ((0, 0),), (0, 2))),
            Instr("eq", ((0, 1), (0, 2), (0, 2))),
            Instr("native", (0, ((0, 1),), None)),
            Instr("native", (0, ((0, 2),), None)),
            Instr("closure", (1, (0, 2))),
        ]
        for index in range(1, len(samples) + 1):
            code.extend([
                Instr("loadk", (index, (0, 0))),
                Instr("call", ((0, 2), ((0, 0),))),
                Instr("retval", ((0, 1),)),
                Instr("native", (0, ((0, 1),), None)),
            ])
        code.append(Instr("halt"))
        entry = len(code)
        code.extend([
            Instr("native", (1, ((0, 0),), None)),
            Instr("retval", ((0, 0),)),
            Instr("ret", ((0, 0),)),
        ])
        artifact = encode(Program(
            minor=7,
            strings=["io.print", "string.chars", "text", "", *samples],
            constants=[Const(TAG_STR, index) for index in range(3, 4 + len(samples))],
            types=[],
            natives=[NativeRef(0, 1), NativeRef(1, 1)],
            functions=[FunctionDecl(0, 3, 0, params=[]),
                       FunctionDecl(entry, 1, 1, params=[(2, False)])],
            code=code,
        ))
        expected = "[]\nfalse\n" + "".join(f"[{', '.join(sample)}]\n" for sample in samples)
        self.compare_direct_runners(artifact, expected.encode(), native=(1, len(samples)))

    def test_native_string_chars_reports_type_errors_with_source_location(self):
        artifact = encode(Program(
            minor=7,
            strings=["io.print", "string.chars", "before", "main.mh", "value"],
            constants=[Const(TAG_STR, 2), Const(TAG_NONE)],
            types=[],
            natives=[NativeRef(0, 1), NativeRef(1, 1)],
            functions=[FunctionDecl(0, 2, 0, params=[]),
                       FunctionDecl(6, 1, 1, params=[(4, False)])],
            code=[
                Instr("loadk", (0, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
                Instr("loadk", (1, (0, 0))),
                Instr("closure", (1, (0, 1))),
                Instr("call", ((0, 1), ((0, 0),))),
                Instr("halt"),
                Instr("native", (1, ((0, 0),), (0, 0))),
                Instr("ret", ((0, 0),)),
            ],
            debug=DebugInfo(files=[3], runs=[(0, 0, 1, 1), (6, 0, 5, 3)]),
        ))
        self.compare_direct_runners(
            artifact, b"before\n",
            error=b"RuntimeError: chars: expected a String, got Option at position #5:3\n",
        )

    def test_csv_parses_unicode_without_fallback(self):
        source = """
import csv from "std:csv"
print(csv.parse("key,value\\naccent,é🌿\\n"))
"""
        self.compare_direct_runners(
            compile_to_bytes(text=source, target="release"),
            "[[key, value], [accent, é🌿]]\n".encode(),
        )

    def test_native_string_code_point_stays_compiled(self):
        samples = ["\0", "A", "é", "\u0301", "🌿", "\U0010ffff"]
        code = [
            Instr("loadk", (0, (0, 0))),
            Instr("native", (1, ((0, 0),), (0, 0))),
            Instr("native", (0, ((0, 0),), None)),
            Instr("closure", (1, (0, 1))),
        ]
        for index in range(len(samples)):
            code.extend([
                Instr("loadk", (index, (0, 0))),
                Instr("call", ((0, 1), ((0, 0),))),
                Instr("retval", ((0, 0),)),
                Instr("native", (0, ((0, 0),), None)),
            ])
        code.append(Instr("halt"))
        entry = len(code)
        code.extend([
            Instr("native", (1, ((0, 0),), None)),
            Instr("retval", ((0, 0),)),
            Instr("ret", ((0, 0),)),
        ])
        artifact = encode(Program(
            minor=7,
            strings=["io.print", "string.code_point", "text", *samples],
            constants=[Const(TAG_STR, index) for index in range(3, 3 + len(samples))],
            types=[],
            natives=[NativeRef(0, 1), NativeRef(1, 1)],
            functions=[FunctionDecl(0, 2, 0, params=[]),
                       FunctionDecl(entry, 1, 1, params=[(2, False)])],
            code=code,
        ))
        self.compare_direct_runners(
            artifact, b"0\n0\n65\n233\n769\n127807\n1114111\n", native=(1, len(samples))
        )

    def test_native_string_code_point_reports_type_and_length_errors(self):
        cases = [
            (Const(TAG_FALSE), "expected a String, got Bool"),
            (Const(TAG_STR, 5), "expected one character, got 0"),
            (Const(TAG_STR, 6), "expected one character, got 3"),
        ]
        for value, message in cases:
            with self.subTest(message=message):
                artifact = encode(Program(
                    minor=7,
                    strings=["io.print", "string.code_point", "before", "main.mh", "value", "", "e\u0301🌿"],
                    constants=[Const(TAG_STR, 2), value],
                    types=[],
                    natives=[NativeRef(0, 1), NativeRef(1, 1)],
                    functions=[FunctionDecl(0, 2, 0, params=[]),
                               FunctionDecl(6, 1, 1, params=[(4, False)])],
                    code=[
                        Instr("loadk", (0, (0, 0))),
                        Instr("native", (0, ((0, 0),), None)),
                        Instr("loadk", (1, (0, 0))),
                        Instr("closure", (1, (0, 1))),
                        Instr("call", ((0, 1), ((0, 0),))),
                        Instr("halt"),
                        Instr("native", (1, ((0, 0),), (0, 0))),
                        Instr("ret", ((0, 0),)),
                    ],
                    debug=DebugInfo(files=[3], runs=[(0, 0, 1, 1), (6, 0, 5, 3)]),
                ))
                self.compare_direct_runners(
                    artifact, b"before\n",
                    error=f"RuntimeError: code_point: {message} at position #5:3\n".encode(),
                )

    def test_url_parses_unicode_in_jit_without_fallback(self):
        source = """
import url from "std:url"
let parsed = url.parse("https://example.com/é🌿")
print(parsed.host, parsed.path)
"""
        result = self.compare(compile_to_bytes(text=source, target="release"), no_fallback=True)
        self.assertEqual(
            (result.returncode, result.stdout), (0, "example.com /é🌿\n".encode())
        )

    def test_type_hook_lookup_preserves_registered_data_across_collection(self):
        code = [
            Instr("struct", (3, (), (0, 0))),
            Instr("native", (1, ((0, 0),), (0, 1))),
            Instr("native", (0, ((0, 1),), None)),
            Instr("closure", (1, (0, 2))),
            Instr("closure", (2, (0, 3))),
            Instr("loadk", (0, (0, 4))),
            Instr("vector", (((0, 4),), (0, 4))),
            Instr("call", ((0, 2), ((0, 4),))),
            Instr("native", (0, ((0, 5),), None)),
            # Replace the only frame root for the data, then trigger collection.
            Instr("loadk", (1, (0, 4))),
            Instr("native", (3, ((0, 4),), (0, 4))),
        ]
        for setup in [
            Instr("struct", (3, (), (0, 0))),
            Instr("struct", (4, (), (0, 0))),
            Instr("enum", (5, 0, (), (0, 0))),
            Instr("loadtype", (1, 0, (0, 0))),
        ]:
            code.extend([
                setup,
                Instr("call", ((0, 3), ((0, 0),))),
                Instr("retval", ((0, 1),)),
                Instr("native", (0, ((0, 1),), None)),
            ])
        code.extend([
            Instr("loadk", (2, (0, 4))),
            Instr("call", ((0, 2), ((0, 4),))),
            Instr("struct", (3, (), (0, 0))),
            Instr("native", (1, ((0, 0),), None)),
            Instr("retval", ((0, 1),)),
            Instr("native", (0, ((0, 1),), None)),
            Instr("halt"),
        ])
        install_entry = len(code)
        code.extend([
            Instr("loadtype", (0, 3, (1, 5))),
            Instr("native", (2, ((1, 5), (0, 0)), (0, 0))),
            Instr("ret", ((0, 0),)),
        ])
        lookup_entry = len(code)
        code.extend([
            Instr("native", (1, ((0, 0),), None)),
            Instr("retval", ((0, 0),)),
            Instr("ret", ((0, 0),)),
        ])
        artifact = encode(Program(
            minor=16,
            strings=["io.print", "hooks.of", "hooks.set_type", "string.chars",
                     "__mah_m1_Item", "__mah_m2_Item", "Entry", "value", "registered",
                     "".join(chr(0x4E00 + i) for i in range(160)), "1.25"],
            constants=[Const(TAG_STR, 8), Const(TAG_STR, 9), Const(TAG_DEC, 10)],
            types=[TypeDecl(0, 4, []), TypeDecl(0, 5, []), TypeDecl(1, 4, variants=[(6, [])])],
            natives=[NativeRef(0, 1), NativeRef(1, 1), NativeRef(2, 2), NativeRef(3, 1)],
            functions=[FunctionDecl(0, 6, 0, params=[]),
                       FunctionDecl(install_entry, 1, 1, params=[(7, False)]),
                       FunctionDecl(lookup_entry, 1, 1, params=[(7, False)])],
            code=code,
        ))
        self.compare_direct_runners(
            artifact, b"none\nItem\n[registered]\nnone\nnone\nnone\n1.25\n", native=(2, 6)
        )

    def test_type_constants_compare_and_print_by_kind_and_index(self):
        primitive_names = ["Number", "String", "Bool", "Function", "Vector", "Map", "None", "Type", "Bytes"]
        code = [
            Instr("loadtype", (0, 0, (0, 0))),
            Instr("loadtype", (0, 0, (0, 1))),
            Instr("loadtype", (1, 0, (0, 2))),
            Instr("eq", ((0, 0), (0, 1), (0, 1))),
            Instr("eq", ((0, 0), (0, 2), (0, 2))),
            Instr("not", ((0, 0), (0, 0))),
            Instr("vector", (((0, 0), (0, 1), (0, 2)), (0, 0))),
            Instr("native", (0, ((0, 0),), None)),
        ]
        for index in range(len(primitive_names)):
            code.extend([
                Instr("loadtype", (1, index, (0, 0))),
                Instr("native", (0, ((0, 0),), None)),
            ])
        code.append(Instr("halt"))
        artifact = encode(Program(
            minor=17,
            strings=["io.print"],
            constants=[],
            types=[],
            natives=[NativeRef(0, 1)],
            functions=[FunctionDecl(0, 3, 0, params=[])],
            code=code,
        ))
        self.compare_direct_runners(
            artifact, ("[false, true, false]\n" + "\n".join(primitive_names) + "\n").encode()
        )

    def test_type_hook_registration_rejects_non_struct_types(self):
        cases = [
            (Instr("loadk", (0, (0, 0))), "expected a Type, got Bool"),
            (Instr("loadtype", (1, 0, (0, 0))), "Number isn't a struct"),
            (Instr("loadtype", (0, 3, (0, 0))), "Choice isn't a struct"),
        ]
        for setup, message in cases:
            with self.subTest(message=message):
                artifact = encode(Program(
                    minor=16,
                    strings=["hooks.set_type", "__mah_m2_Choice", "Entry"],
                    constants=[Const(TAG_FALSE), Const(TAG_NONE)],
                    types=[TypeDecl(1, 1, variants=[(2, [])])],
                    natives=[NativeRef(0, 2)],
                    functions=[FunctionDecl(0, 2, 0, params=[])],
                    code=[
                        setup,
                        Instr("loadk", (1, (0, 1))),
                        Instr("native", (0, ((0, 0), (0, 1)), None)),
                        Instr("halt"),
                    ],
                ))
                self.compare_direct_runners(
                    artifact, b"", error=f"RuntimeError: hooks.set_type: {message}\n".encode()
                )

    def test_implicit_option_construction_matching_and_formatting_match_all_runners(self):
        source = """
fn unwrap_or_zero(argument) {
    match argument {
        some(number) => { number }
        none => { 0 }
    }
}
let match_index = "a🌿b".index_of("🌿")
let missing = "a🌿b".index_of("absent")
print(match_index, missing, some(1.25), unwrap_or_zero(match_index), unwrap_or_zero(missing))
"""
        self.compare_direct_runners(compile_to_bytes(text=source), b"some(1) none some(1.25) 1 0\n")


if __name__ == "__main__":
    unittest.main()
