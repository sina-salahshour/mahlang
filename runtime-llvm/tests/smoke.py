"""Compatibility checks for the standalone LLVM runtime."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mah.bytecode.encode import encode
from mah.bytecode.format import TAG_INT
from mah.bytecode.program import Const, FunctionDecl, Instr, NativeRef, Program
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
            self.assertEqual(llvm.stderr, (stats or b"") + baseline.stderr)
            return llvm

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

    def test_native_loop_resumes_at_overflow_after_completed_updates(self):
        stats = (
            b"LLVM JIT: 1 function(s) compiled, 2 native call(s)\n"
            b"LLVM: 1 guard exit(s) resumed locally\n"
        )
        for target in ("debug", "release"):
            with self.subTest(target=target):
                result = self.compare(
                    compile_to_bytes(text=OVERFLOW_LOOP, target=target), stats=stats, no_fallback=True
                )
                self.assertEqual(result.stdout, b"165\n9223372036854775932\n")

    @unittest.skipUnless(AOT_RUNNER.is_file(), "build the AOT launcher with make llvm")
    def test_bundled_loop_resumes_locally(self):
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
            self.assertIn(b"2 guard exit(s) resumed locally\n", result.stderr)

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
            stats=b"LLVM JIT: using interpreter fallback\n",
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"before\n")

    def test_bytecode_1_0_runs_natively(self):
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
            minor=0,
        )
        result = self.compare(
            encode(program), stats=b"LLVM JIT: 1 function(s) compiled, 1 native call(s)\n", no_fallback=True,
        )
        self.assertEqual(result.stdout, b"42\n")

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

    def test_managed_truthiness_resumes_locally(self):
        source = """
fn choose(text) {
    if text { return 1 }
    return 0
}
print(choose(""), choose("x"))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=(b"LLVM JIT: 1 function(s) compiled, 2 native call(s)\n"
                   b"LLVM: 2 guard exit(s) resumed locally\n"),
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"0 1\n")

    def test_local_continuation_can_call_compiled_callees(self):
        source = """
fn outer(n, name) {
    let before = n + 4
    fn twice(x) { x * 2 }
    fn identity(text) { text }
    let result = twice(before)
    if identity(name) { return result + 1 }
    return result
}
print(outer(3, "Mah"), outer(3, ""))
"""
        result = self.compare(
            compile_to_bytes(text=source),
            stats=(b"LLVM JIT: 3 function(s) compiled, 6 native call(s)\n"
                   b"LLVM: 2 guard exit(s) resumed locally\n"),
            no_fallback=True,
        )
        self.assertEqual(result.stdout, b"15 14\n")

    def test_captured_nested_call_preserves_fallback(self):
        source = """
fn outer(x) {
    fn add(y) { x + y }
    return add(2)
}
print(outer(5))
"""
        result = self.compare(
            compile_to_bytes(text=source), stats=b"LLVM JIT: using interpreter fallback\n"
        )
        self.assertEqual(result.stdout, b"7\n")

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

    def test_unsupported_numbers_fall_back(self):
        for value in ("1.25", "9223372036854775808", "1" + "0" * 100):
            with self.subTest(value=value):
                self.compare(
                    compile_to_bytes(text=f'fn identity(x) {{ x }}\nprint("once")\nprint(identity({value}))'),
                    stats=b"LLVM JIT: using interpreter fallback\n",
                )

    def test_fallback_preserves_output_and_error_location(self):
        result = self.compare(
            compile_to_bytes(text='fn identity(n) { n }\nprint("once", identity(7))\nfn divide(n) { 1 / n }\ndivide(0)\n'),
            stats=b"LLVM JIT: using interpreter fallback\n",
        )
        self.assertEqual(result.stdout, b"once 7\n")
        self.assertIn(b"Division by zero at position #3", result.stderr)

    def test_malformed_file_reports_the_same_error_without_fallback(self):
        result = self.compare(b"invalid", no_fallback=True)
        self.assertEqual(result.returncode, 2)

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


if __name__ == "__main__":
    unittest.main()
