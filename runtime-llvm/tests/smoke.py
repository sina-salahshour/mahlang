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

    def test_unsupported_number_and_arguments_fall_back(self):
        for value in ('"text"', "1.25", "9223372036854775808", "1" + "0" * 100):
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


if __name__ == "__main__":
    unittest.main()
