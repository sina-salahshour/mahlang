"""Run with `python3 -m tests.measure_retention` after `make vm` on Linux."""

import gc
from pathlib import Path
import subprocess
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
    for let i in 0..20000 { request(i) }
    alive()
}
let worker = thread.spawn(workers: 2)
let left = worker.run(work, 3)
let right = worker.run(work, 8)
let sum = left.await + right.await
worker.join()
if sum != 11 { print("bad capture") }
'''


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


def rust_memory(source):
    # Hold the VM at a known point after the loop, before teardown.
    data = compile_bytes(text=source + 'print("ready")\ninput()\n')
    with tempfile.NamedTemporaryFile(suffix=".mahc") as artifact:
        artifact.write(data)
        artifact.flush()
        start = perf_counter()
        with subprocess.Popen([find_vm(), "run", artifact.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as vm:
            if vm.stdout.readline() != b"ready\n":
                raise RuntimeError("VM failed to reach the measurement point")
            elapsed = perf_counter() - start
            status = Path(f"/proc/{vm.pid}/status").read_text()
            vm.communicate(b"\n")
            if vm.returncode:
                raise RuntimeError(f"VM exited with status {vm.returncode}")
    memory = {line.split()[0]: int(line.split()[1]) for line in status.splitlines()
              if line.startswith(("VmRSS:", "VmHWM:"))}
    return f"RSS={memory['VmRSS:']} KiB peak={memory['VmHWM:']} KiB elapsed={elapsed:.4f}s"


if __name__ == "__main__":
    for _ in range(3):
        print(f"two workers, 40000 requests: Rust {rust_memory(CONCURRENT)}", flush=True)
    for name, (header, body) in WORKLOADS.items():
        for count in (1000, 20000):
            source = f"{header}\nfn request(i) {{\n{body}\n}}\nfor let i in 0..{count} {{ request(i) }}\n"
            current, peak, retained = python_memory(source)
            print(f"{name} {count}: Python bytes current={current} peak={peak} retained={retained}; "
                  f"Rust {rust_memory(source)}", flush=True)
