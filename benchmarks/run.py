"""Opt-in Mah compiler and VM benchmarks. Run from a checkout after make vm."""

import argparse
import cProfile
import hashlib
import os
from pathlib import Path
import platform
import pstats
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mah.bytecode.decode import decode
from mah.bytecode.format import SHEBANG
from mah.compiler.driver import compile_to_bytes


N = 100_000
SUM = N * (N - 1) // 2


def string_workload(character, count):
    return (f'let value = "{character}".repeat({count})', """let total = 0
for let c in value { total = total + c.len() }
total""", count)


def thread_workload(size):
    setup = f"""import thread from "std:thread"
let padding = "x".repeat({size}).to_bytes()
fn increment(n) {{ n + 1 }}
let pool = thread.spawn()"""
    body = """let total = 0
let i = 0
while i < 80 {
    total = total + pool.run(increment, i).await
    i = i + 1
}
pool.join()
total + padding.len()"""
    return setup, body, 3240 + size


WORKLOADS = {
    "while": ("", f"""let i = 0
let total = 0
while i < {N} {{ total = total + i; i = i + 1 }}
total""", SUM),
    "constant-loop": ("", f"""let i = 0
let total = 0
while i < {N} {{
    if false {{ print("unreachable") }}
    total = total + (2 + 3) * 4
    i = i + 1
}}
total""", 20 * N),
    "ssa-loop": ("", f"""let scale = 2
let bias = 3
let i = 0
let total = 0
while i < {N} {{
    if scale > 0 {{ total = total + (scale + bias) * 4 }}
    i = i + 1
}}
total""", 20 * N),
    "range": ("", f"""let total = 0
for let i in 0..{N} {{ total = total + i }}
total""", SUM),
    "range-dynamic": (f"fn upper() {{ {N} }}", """let total = 0
for let i in 0..upper() { total = total + i }
total""", SUM),
    "modulo": ("", f"""let i = 0
let total = 0
while i < {N} {{ total = total + (i % 7); i = i + 1 }}
total""", sum(i % 7 for i in range(N))),
    "integer-division": ("", f"""let i = 0
let total = 0
while i < {N} {{ total = total + (i // 7); i = i + 1 }}
total""", sum(i // 7 for i in range(N))),
    "positional": ("fn bump(x) { x + 1 }", f"""let i = 0
while i < {N} {{ i = bump(i) }}
i""", N),
    "keyword": ("fn bump(x, by = 1) { x + by }", f"""let i = 0
while i < {N} {{ i = bump(i, by: 1) }}
i""", N),
    "multi-keyword": ("fn bump(x, by = 1) { x + by }", f"""let i = 0
while i < {N} {{ i = bump(by: 1, x: i) }}
i""", N),
    "method": ("""struct Counter { step }
impl Counter { fn bump(self, x) { x + self.step } }
let counter = Counter { step: 1 }""", f"""let i = 0
while i < {N} {{ i = counter.bump(i) }}
i""", N),
    "thread-jobs-small": thread_workload(1),
    "thread-jobs-large": thread_workload(1_048_576),
    "vector": ("""let values = []
for let i in 0..20000 { values.push(i) }""", """let total = 0
for let i in values { total = total + i }
total""", 199_990_000),
    "custom-iterator": ("""struct Counter { current }
impl Iterable for Counter {
    fn iter(self) { self }
}
impl Iterator for Counter {
    fn next(self) {
        if self.current == 20000 { return none }
        let value = self.current
        self.current = value + 1
        some(value)
    }
}""", """let total = 0
for let i in (Counter { current: 0 }) { total = total + i }
total""", 199_990_000),
    "ascii-4k": string_workload("a", 4_000),
    "ascii": string_workload("a", 16_000),
    "ascii-64k": string_workload("a", 64_000),
    "unicode-4k": string_workload("é", 4_000),
    "unicode": string_workload("é", 16_000),
    "unicode-64k": string_workload("é", 64_000),
    "json": (r'''import json from "std:json"
let document = "{\"items\":[1,2,3],\"ok\":true}"''', """let total = 0
for let i in 0..2000 {
    let value = json.parse(document)
    total = total + value["items"][2]
}
total""", 6000),
    "async": ("fn bump(i) { i + 1 }", """let total = 0
for let i in 0..5000 {
    let job = detach bump(i)
    total = total + job.await
}
total""", 12_502_500),
}


def samples(run, runs):
    run()
    return [run() for _ in range(runs)]


def timing(values):
    return f"{statistics.median(values):9.2f} [{min(values):.2f}, {max(values):.2f}]"


def checked(command, expected):
    start = time.perf_counter()
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60)
    elapsed = (time.perf_counter() - start) * 1000
    lines = result.stdout.splitlines()
    if result.returncode or result.stderr or not lines or lines[-1] != str(expected):
        raise RuntimeError(f"{command}: expected {expected!r}, got {result!r}")
    return elapsed, lines


def measure_startup(command):
    elapsed, lines = checked(command, 1)
    if lines != ["1"]:
        raise RuntimeError(f"Unexpected startup output from {command}: {lines!r}")
    return elapsed


def measure_workload(command, expected):
    _, lines = checked(command, expected)
    if len(lines) != 2:
        raise RuntimeError(f"Expected duration and checksum from {command}: {lines!r}")
    return float(lines[0]) * 1000


def benchmark_compiler(source, runs, out, optimize, optimize_ssa):
    text = source.read_text(encoding="utf-8")
    for profile in ("debug", "release"):
        options = dict(optimize=optimize, optimize_ssa=optimize_ssa)
        expected = compile_to_bytes(path=str(source), text=text, target=profile, **options)
        build = [sys.executable, "-m", "mah", "build", "--target", profile, "-o", str(out), str(source)]
        if not optimize:
            build.append("--no-optimize")
        if not optimize_ssa:
            build.append("--no-ssa")

        def compile_once():
            start = time.perf_counter()
            compiled = compile_to_bytes(path=str(source), text=text, target=profile, **options)
            elapsed = (time.perf_counter() - start) * 1000
            if compiled != expected:
                raise RuntimeError("Compiler produced different bytecode for the same input")
            return elapsed

        def build_once():
            start = time.perf_counter()
            subprocess.run(build, cwd=ROOT, capture_output=True, check=True, timeout=60)
            elapsed = (time.perf_counter() - start) * 1000
            if out.read_bytes() != SHEBANG + expected:
                raise RuntimeError("CLI and compiler produced different bytecode")
            return elapsed

        print(f"compile/{source.stem}/{profile:7} {timing(samples(compile_once, runs))} ms ({len(expected)} B)")
        print(f"cli-build/{source.stem}/{profile:5} {timing(samples(build_once, runs))} ms")


def benchmark_vms(vm, out, cases, runs, optimize, optimize_ssa):
    commands = {
        "Python": [sys.executable, "-m", "mah", "runc", "--vm", "python", str(out)],
        "Rust": [str(vm), "run", str(out)],
    }
    options = dict(optimize=optimize, optimize_ssa=optimize_ssa)
    out.write_bytes(compile_to_bytes(text="print(1)", **options))
    for name, command in commands.items():
        elapsed = samples(lambda: measure_startup(command), runs)
        print(f"startup/{name:6} {timing(elapsed)} ms")

    for case in cases:
        setup, body, expected = WORKLOADS[case]
        source = f'''import time from "std:time"
{setup}
fn work() {{
{body}
}}
let start = time.monotonic()
let answer = work()
let duration = time.monotonic() - start
print(duration)
print(answer)
'''
        data = compile_to_bytes(text=source, **options)
        out.write_bytes(data)
        program = decode(data)
        work = next(fn for fn in program.functions if fn.name is not None and program.strings[fn.name] == "work")
        for name, command in commands.items():
            elapsed = samples(lambda: measure_workload(command, expected), runs)
            print(f"execute/{case:16}/{name:6} {timing(elapsed)} ms (work frame {work.slot_count} slots)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--case", action="append", choices=["compile", *WORKLOADS], help="repeat to select cases")
    parser.add_argument("--profile", action="store_true", help="profile the HTTP example's debug build")
    parser.add_argument("--no-optimize", action="store_true", help="benchmark baseline compilation and bytecode")
    parser.add_argument("--no-ssa", action="store_true", help="benchmark the control-flow optimizer alone")
    parser.add_argument("--rust-vm", type=Path, default=ROOT / "runtime/target/release/mah-vm")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")

    cases = args.case or ["compile", *WORKLOADS]
    vm = args.rust_vm.resolve()
    if any(case != "compile" for case in cases) and not os.access(vm, os.X_OK):
        parser.error(f"{vm} is unavailable. Run make vm or pass --rust-vm.")

    git_status = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True)
    revision = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    tree = " (working tree changes)" if git_status else ""
    print(f"Mah {revision}{tree} | Python {platform.python_version()} | {platform.platform()}")
    if any(case != "compile" for case in cases):
        version = subprocess.check_output([vm, "--version"], text=True).strip()
        print(f"{version} | binary SHA-256 {hashlib.sha256(vm.read_bytes()).hexdigest()}")
    mode = "baseline" if args.no_optimize else "P6" if args.no_ssa else "optimized"
    print(f"{args.runs} runs after one warm-up ({mode}). Times are median [min, max].", flush=True)

    with tempfile.TemporaryDirectory(prefix="mah-bench-") as directory:
        out = Path(directory) / "work.mahc"
        if "compile" in cases:
            for name in ("http_server.mh", "data_formats.mh"):
                benchmark_compiler(ROOT / "examples" / name, args.runs, out, not args.no_optimize, not args.no_ssa)
        execution = [case for case in cases if case != "compile"]
        if execution:
            benchmark_vms(vm, out, execution, args.runs, not args.no_optimize, not args.no_ssa)
    if args.profile:
        with cProfile.Profile() as profile:
            compile_to_bytes(
                path=str(ROOT / "examples/http_server.mh"), optimize=not args.no_optimize, optimize_ssa=not args.no_ssa
            )
        pstats.Stats(profile).sort_stats("cumulative").print_stats(18)


if __name__ == "__main__":
    main()
