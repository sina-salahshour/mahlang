"""Run with `python3 -m tests.measure_retention` after `make vm` on Linux."""

import argparse
import gc
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter
import tracemalloc

from mah.code_interpreter import run_bytes
from mah.runtime_values import Closure, Frame, MapValue, PromiseInstance, Task, VectorValue
from mah.rust_vm import find_vm
from tests.support import compile_bytes


WORKLOADS = {
    "control": ("", "let a = [i]"),
    "mutual": ("", 'let a = []\nlet b = ["v": a]\na.push(b)'),
    "closure": ("fn factory(n) { fn() { n } }", 'let read = factory(i)\nif read() != i { print("bad") }'),
    "detach": ("fn work(n) { n }", "let p = detach work(i)\nlet result = p.await"),
    "shared": ('import thread from "std:thread"\nlet cell = thread.ref(0)', "atomic { cell.set(i) }"),
}

REQUESTS_PER_WORKER = 20_000
CONCURRENT = '''import thread from "std:thread"
fn factory(n) {
    let v = [n]
    let m = ["v": v]
    v.push(m)
    fn() { v[1]["v"][0] }
}
fn request(i) {
    let v = []
    let m = ["v": v]
    v.push(m)
}
fn work(n) {
    let alive = factory(n)
    for let i in 0..REQUESTS { request(i) }
    alive()
}
let worker = thread.spawn(workers: 2)
let left = worker.run(work, 3)
let right = worker.run(work, 8)
let sum = left.await + right.await
worker.join()
if sum != 11 { print("bad capture") }
'''.replace("REQUESTS", str(REQUESTS_PER_WORKER))


def live_objects():
    types = (VectorValue, MapValue, PromiseInstance, Task, Frame, Closure)
    objects = gc.get_objects()
    return {t.__name__: sum(type(obj) is t for obj in objects) for t in types}


def python_memory(source):
    data = compile_bytes(text=source)
    gc.collect()
    before = live_objects()
    tracemalloc.start()
    try:
        run_bytes(data)
        gc.collect()
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    retained = {name: count - before[name] for name, count in live_objects().items()}
    return current, peak, retained


def rust_memory(source, *, check_cycles=False):
    # Hold the VM at a known point after the loop, before teardown.
    data = compile_bytes(text=source + 'print("ready")\ninput()\n')
    with tempfile.NamedTemporaryFile(suffix=".mahc") as artifact:
        artifact.write(data)
        artifact.flush()
        start = perf_counter()
        env = {**os.environ, "MAH_CYCLE_STATS": "1"} if check_cycles else None
        with subprocess.Popen([find_vm(), "run", artifact.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE if check_cycles else None, env=env) as vm:
            if vm.stdout.readline() != b"ready\n":
                raise RuntimeError("VM failed to reach the measurement point")
            elapsed = perf_counter() - start
            status = Path(f"/proc/{vm.pid}/status").read_text()
            _, stderr = vm.communicate(b"\n")
            if vm.returncode:
                raise RuntimeError(f"VM exited with status {vm.returncode}")
            if check_cycles:
                check_worker_reclamation(stderr.decode())
    memory = {line.split()[0]: int(line.split()[1]) for line in status.splitlines()
              if line.startswith(("VmRSS:", "VmHWM:"))}
    return f"RSS={memory['VmRSS:']} KiB peak={memory['VmHWM:']} KiB elapsed={elapsed:.4f}s"


def check_worker_reclamation(stats):
    # Each request leaves a two-object cycle. Allow one unfinished batch
    # per worker, including the final request in progress at the last pass.
    workers = [dict(field.split("=") for field in line.split())
               for line in stats.splitlines() if line.startswith("passes=")]
    workers = [worker for worker in workers if int(worker["passes"]) > 0]
    if len(workers) != 2:
        sys.exit(f"Expected two collecting workers; use the cycle-prototype VM. Got: {stats!r}")
    for worker in workers:
        unreclaimed = 2 * REQUESTS_PER_WORKER - int(worker["reclaimed"])
        if not 0 <= unreclaimed <= 1024:
            sys.exit(f"Worker left {unreclaimed} objects outside the collection interval")
    print(stats, file=sys.stderr, end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-cycles", action="store_true", help="verify concurrent reclamation on the prototype")
    args = parser.parse_args()
    for _ in range(3):
        result = rust_memory(CONCURRENT, check_cycles=args.check_cycles)
        print(f"two workers, {2 * REQUESTS_PER_WORKER} requests: Rust {result}", flush=True)
    if args.check_cycles:
        sys.exit(0)
    for name, (header, body) in WORKLOADS.items():
        for count in (1000, 20000):
            source = f"{header}\nfn request(i) {{\n{body}\n}}\nfor let i in 0..{count} {{ request(i) }}\n"
            current, peak, retained = python_memory(source)
            print(f"{name} {count}: Python bytes current={current} peak={peak} retained={retained}; "
                  f"Rust {rust_memory(source)}", flush=True)
