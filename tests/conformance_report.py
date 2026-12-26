"""Run each named fixture once per available backend and report exact outcomes."""

from collections import Counter
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

from tests.support import compile_bytes
from tests.test_conformance import CASES


ROOT = CASES.parents[2]
RUST = ROOT / "runtime/target/release/mah-vm"
LLVM = ROOT / "runtime-llvm/target/release/mah-llvm"


def run_case(case, path, counts):
    expected = case["expected"]
    try:
        data = compile_bytes(text=case["source"])
    except Exception as error:
        actual = (1, type(error).__name__, str(error))
        wanted = (expected["status"], expected.get("diagnostic_category"), expected.get("diagnostic"))
        record(counts, "compiler", case, actual, wanted if case["stage"] == "compile_error" else "compiled")
        return
    if case["stage"] == "compile_error":
        record(counts, "compiler", case, "compiled", expected)
        return

    path.write_bytes(data)
    commands = {
        "python": [sys.executable, "-m", "mah", "runc", "--vm", "python", path],
        "rust": [RUST, "run", path],
        "llvm": [LLVM, "run", path],
    }
    stderr = f"RuntimeError: {expected['error']}\n" if expected["error"] else ""
    wanted = (expected["status"], expected["stdout"], stderr)
    for backend, command in commands.items():
        if backend == "llvm" and not case.get("llvm_no_fallback"):
            counts[backend]["skip"] += 1
            continue
        if not Path(command[0]).is_file():
            print(f"{case['id']}: {backend} unverified (binary unavailable)")
            counts[backend]["skip"] += 1
            continue
        try:
            result = subprocess.run(command, capture_output=True, timeout=30, cwd=ROOT,
                                    env={**os.environ, "MAH_VM_FALLBACK": str(path.parent / "missing")})
            actual = (result.returncode, result.stdout.decode(), result.stderr.decode())
        except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
            actual = str(error)
        record(counts, backend, case, actual, wanted)


def record(counts, backend, case, actual, wanted):
    if actual == wanted:
        counts[backend]["pass"] += 1
    else:
        counts[backend]["fail"] += 1
        print(f"{case['id']}: {backend} expected {wanted!r}, got {actual!r}")


def main():
    counts = {name: Counter() for name in ("compiler", "python", "rust", "llvm")}
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, cwd=ROOT).strip()
    print(f"Compiler and runtime source revision: {revision}; {platform.platform()}")
    with tempfile.TemporaryDirectory() as work:
        for case in json.loads(CASES.read_text(encoding="utf-8")):
            run_case(case, Path(work) / "case.mahc", counts)
    for backend, result in counts.items():
        print(f"{backend}: {result['pass']} passed, {result['fail']} failed, {result['skip']} skipped")
    return int(any(result["fail"] for result in counts.values()))


if __name__ == "__main__":
    sys.exit(main())
