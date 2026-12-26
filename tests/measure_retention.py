"""Run with `python3 -m tests.measure_retention` after `make vm` on Linux."""

import gc
from pathlib import Path
import subprocess
import tempfile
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
        with subprocess.Popen([find_vm(), "run", artifact.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as vm:
            if vm.stdout.readline() != b"ready\n":
                raise RuntimeError("VM failed to reach the measurement point")
            status = Path(f"/proc/{vm.pid}/status").read_text()
            vm.communicate(b"\n")
            if vm.returncode:
                raise RuntimeError(f"VM exited with status {vm.returncode}")
    return next(int(line.split()[1]) for line in status.splitlines() if line.startswith("VmRSS:"))


if __name__ == "__main__":
    for name, (header, body) in WORKLOADS.items():
        for count in (1000, 20000):
            source = f"{header}\nfn request(i) {{\n{body}\n}}\nfor let i in 0..{count} {{ request(i) }}\n"
            current, peak, retained = python_memory(source)
            print(f"{name} {count}: Python bytes current={current} peak={peak} retained={retained}; "
                  f"Rust RSS={rust_memory(source)} KiB", flush=True)
