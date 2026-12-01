"""Compare Rust, LLVM JIT and LLVM AOT on identical release bytecode."""

import argparse
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mah.bytecode.bundle import split

RUST = ROOT / "runtime/target/release/mah-vm"
JIT = ROOT / "runtime-llvm/target/release/mah-llvm"
CLI = [sys.executable, "-m", "mah"]

WORKLOADS = {
    "startup": "print(42)\n",
    "scalar": """
fn work(n, step) {
    let i = 0
    let total = 0
    while i < n {
        i = i + 1
        total = total + i * step
    }
    return total
}
print(work(1000000, 3))
""",
    "managed": """
fn get_label(flag, name) {
    if flag { return name }
    return "anonymous"
}
fn truth(name) {
    if name { return 1 }
    return 0
}
print(get_label(true, "Mah"), get_label(false, "Mah"))
print(truth(""), truth("Mah"))
""",
    "strings": """
fn count_tag(text, tag, n) {
    let i = 0
    let total = 0
    while i < n {
        if text.starts_with(tag) {
            if text.ends_with("!") { total = total + text.len() }
        }
        i = i + 1
    }
    return total
}
print(count_tag("Mah: café!", "Mah:", 10000))
""",
    "structs": ROOT / "examples/structs.mh",
}


def run(command, env):
    start = time.perf_counter_ns()
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, timeout=60)
    ms = (time.perf_counter_ns() - start) / 1e6
    if result.returncode:
        raise RuntimeError(f"{command[0]} exited {result.returncode}: {result.stderr.decode(errors='replace')}")
    return result, ms


def measure(name, source, runs, directory):
    directory.mkdir()
    if isinstance(source, str):
        path = directory / "program.mh"
        path.write_text(source)
    else:
        path = source
    bytecode = directory / "program.mahc"
    bundle = directory / "program"
    cache = directory / "cache"
    env = dict(os.environ, MAH_LLVM=str(JIT), MAH_VM=str(RUST), MAH_VM_FALLBACK=str(RUST),
               XDG_CACHE_HOME=str(cache))
    run([*CLI, "build", "--target", "release", path, "-o", bytecode], env)
    _, build_ms = run([*CLI, "build", "--target", "release", "--self-contained-llvm", path, "-o", bundle], env)
    _, bundled_bytecode = split(bundle.read_bytes())
    # The plain CLI artifact has a shebang. The bundle contains raw MAHC.
    raw = directory / "raw.mahc"
    raw.write_bytes(bytecode.read_bytes().split(b"\n", 1)[1])
    assert raw.read_bytes() == bundled_bytecode, name
    expected, _ = run([RUST, "run", bytecode], env)
    cold, cold_ms = run([bundle], env)
    assert (cold.stdout, cold.stderr) == (expected.stdout, expected.stderr), name

    commands = ([RUST, "run", bytecode], [JIT, "run", bytecode], [bundle])
    samples = [[], [], []]
    profiles = []
    for sample in range(runs):
        order = range(len(commands)) if sample % 2 == 0 else reversed(range(len(commands)))
        for index in order:
            result, elapsed = run(commands[index], env)
            assert (result.stdout, result.stderr) == (expected.stdout, expected.stderr), (name, index)
            samples[index].append(elapsed)
        profile, _ = run([JIT, "run", "--profile", bytecode], env)
        profiles.append(profile.stderr)
        assert profile.stdout == expected.stdout, name
    extracted, = (cache / "mah" / "llvm").iterdir()
    image = extracted / "bin" / "program.so"
    if image.is_file():
        aot_env = dict(env, MAH_VM_FALLBACK=str(extracted / "bin" / "mah-vm"))
        aot_profile, _ = run([extracted / "bin" / "mah-llvm", "run", "--stats", bundle], aot_env)
        assert aot_profile.stdout == expected.stdout, name
        aot_summary = aot_profile.stderr.decode().splitlines()[0]
        image_size = image.stat().st_size
    else:
        assert (extracted / "bin" / "fallback-only").is_file(), name
        aot_summary = "LLVM AOT: launches bundled Rust VM directly"
        image_size = 0

    object_times = [run([JIT, "emit-object", raw, directory / "program.o"], env)[1] for _ in range(runs)]
    rust_ms, jit_ms, aot_ms = (statistics.median(values) for values in samples)
    print(f"{name:8} {rust_ms:8.2f} {jit_ms:8.2f} {aot_ms:8.2f} {cold_ms:8.2f} {build_ms:9.2f} "
          f"{statistics.median(object_times):8.2f} {image_size:9d} {bundle.stat().st_size:9d}")
    jit_summary = profiles[0].decode().splitlines()[0]
    print(f"         {jit_summary} | {aot_summary}")
    if "interpreter fallback" in jit_summary:
        detail = profiles[0].decode().splitlines()[1]
        print(f"         {detail}")
    stats = [re.search(rb"compile_ns=(\d+) additional_anon_exec_bytes=(\d+|unavailable)", p) for p in profiles]
    if all(stats) and stats[0][2] != b"unavailable":
        compile_ms = statistics.median(int(p[1]) for p in stats) / 1e6
        print(f"         JIT compile {compile_ms:.2f} ms, anonymous executable mapping growth "
              f"{stats[0][2].decode()} bytes (first profiled run)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--case", choices=WORKLOADS)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    cases = [args.case] if args.case else WORKLOADS
    print("workload  Rust ms   JIT ms   AOT ms  cold ms  build ms   obj ms   image B  bundle B")
    with tempfile.TemporaryDirectory(prefix="mah-llvm-bench-") as work:
        for name in cases:
            measure(name, WORKLOADS[name], args.runs, Path(work) / name)


if __name__ == "__main__":
    main()
