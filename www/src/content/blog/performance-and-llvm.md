---
title: "Making Mah faster, from bytecode to LLVM"
date: 2026-12-02
description: "How Mah cut interpreter overhead, shipped LLVM code in a small standalone bundle, and added a collector for managed strings and structs."
tags: [performance, llvm, runtime]
---

Mah's compiler emits one bytecode format for its Python, Rust, and LLVM
runtimes. That gives us a practical way to measure changes: build a
program once, execute the same instructions through each runtime, and
check the output and errors before comparing time.

## Less work for the interpreter

The bytecode optimizer now builds a control-flow graph and promotes
eligible locals and temporaries into single static assignment form
(SSA). This exposes constant branches and unused writes, while slot
reuse lets temporary values share frame space. The compiler also drops
unused pool entries and jumps that became fallthrough. Across 38
example programs, the latter two passes removed 2,148 bytes from the
combined release artifacts and 5,273 bytes from the combined debug
artifacts. Existing decoders read the same format.

Some wins came from the runtime. In one paired batch of 160 scalar
thread jobs with a 1 MiB unused global, selective snapshots cut median
time from 83 ms to 2 ms and peak RSS from 170 MiB to 28 MiB. The Rust VM
copies the referenced slots for eligible jobs. Dynamic dispatch and
other unsupported cases still use the full snapshot. The
[performance roadmap](https://github.com/sina-salahshour/mahlang/blob/main/docs/PERFORMANCE_ROADMAP.md)
has the fixtures and measurement notes.

## Where LLVM helps

The standalone LLVM backend compiles eligible functions from the same
`.mahc` file. It checks integer operand types and overflow. A recoverable
guard exit resumes at the original bytecode instruction with the frame
updates already made. For example, a loop that exceeds a signed 64-bit
integer can finish with Mah decimal arithmetic.

A new run of the benchmark harness measured these median wall times on
an Intel Core i7-13620H. Each column used the same release bytecode and
nine alternating process runs. Warm AOT uses an existing extraction
cache. The cold column is one first launch per workload and includes
unpacking.

| Workload | Rust VM | LLVM JIT | Warm LLVM AOT | Cold LLVM AOT |
|---|---:|---:|---:|---:|
| Startup and print | 2.22 ms | 10.59 ms | 7.72 ms | 41.51 ms |
| Million-iteration scalar loop | 320.76 ms | 17.79 ms | 8.18 ms | 35.76 ms |
| Mixed strings and scalars | 2.28 ms | 20.14 ms | 6.82 ms | 34.59 ms |
| Repeated String methods | 15.76 ms | 24.69 ms | 6.89 ms | 43.05 ms |
| Structs example with fallback | 2.46 ms | 20.57 ms | 10.64 ms | 37.27 ms |

LLVM AOT helped the scalar loop and the repeated String method workload
once the cache was populated. JIT compilation and process startup made
LLVM slower on the smaller workloads. The Structs example now progresses
to printing a whole struct before it delegates. These are kernel and
example timings. They do not measure throughput for a Mahtab server.

## Shipping the generated code

The first LLVM bundle shipped the machine's shared LLVM library and its
dependencies, producing a 73.6 MiB executable for a tiny program. The
current build uses LLVM ahead of time. It packs the generated code with
a small launcher and the Rust fallback. The scalar bundle above was
2.01 MiB, and the destination needs no LLVM installation. If the build
can rule out native execution, it can package and launch the fallback
directly.

The standalone runtime has a nonmoving tracing mark-and-sweep
collector for strings and structs. It follows references from active
and suspended frames and through struct fields. A stress test verified
that it preserved live aliases and reclaimed unreachable cycles in both
JIT and AOT execution. Unsupported programs still use the Rust VM.

Try it from the Mah checkout on Linux x86-64 with LLVM 23.1:

```sh
make vm llvm
python3 benchmarks/llvm.py
```

See [Runtimes and executable bundles](/docs/runtimes) for how to use
LLVM in a project and inspect fallback.

## A Mah application to try

[Mahtab](https://github.com/sina-salahshour/mahtab) is a backend framework
written in Mah. It brings decorator-based controllers, typed request
binding, middleware, and OpenAPI to `std:http`.

[Night Shelf](https://github.com/sina-salahshour/demo-mahtab) shows that
stack in a server-rendered catalog with a JSON API. Its lock file pins
Mahtab, so you can install the recorded revision with `mah install --frozen`
and start it with `mah run`. The [Mahtab guide](/docs/mahtab) shows the
steps.
