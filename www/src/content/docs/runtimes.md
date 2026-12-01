---
title: Runtimes and executable bundles
order: 20
section: Tooling
---

Mah compiles source into `.mahc` bytecode. The Python and Rust VMs execute
the same files. The standalone LLVM runtime compiles eligible functions
and delegates unsupported programs to the Rust VM. Python is the default.

| Runtime | Choose it for |
|---|---|
| `python` | Running from a checkout with Python installed, or comparing behavior with the reference VM. |
| `rust` | Running general Mah programs on the native interpreter. |
| `llvm` | Trying native execution on scalar loops and supported String workloads. |

## Build and select a runtime

Build the runtimes from the Mah checkout. LLVM currently targets Linux
x86-64 and requires LLVM 23.1. Building LLVM bundles also uses `cc`.

```sh
make vm llvm
make install-mah
mah run --vm rust prog.mh
mah run --vm llvm prog.mh
mah runc --vm llvm prog.mahc
```

`make install-all` builds both native runtimes and installs the CLI and
Neovim integration. When running from the checkout, `python3 -m mah`
works in place of the installed command.

For the project default, set:

```toml
[run]
vm = "llvm"
```

This applies to project-mode `mah run`, as well as `mah test`. Use
`--vm` for one run or when running a compiled file. The LLVM test
command currently delegates to the Rust VM.

## Ship a standalone executable

Configure the output per target in [Projects](/docs/projects#self-contained-executables),
or use a build flag for a single source file:

```sh
mah build --target release --self-contained prog.mh -o prog-rust
mah build --target release --self-contained-llvm prog.mh -o prog-llvm
./prog-llvm
mah dis ./prog-llvm
```

A Rust bundle carries the Rust VM. An LLVM bundle can carry code compiled
ahead of time (AOT), a launcher, and the Rust fallback. If the build can
rule out native execution, it packages and starts the fallback directly.
LLVM is needed on the build machine. The executable runs on a compatible
Linux x86-64 system with glibc and standard shell utilities, without an
LLVM installation. Its first launch extracts the payload to a cache.

## Inspect native execution

```sh
mah build --target release prog.mh -o prog.mahc
MAH_VM_FALLBACK="$PWD/runtime/target/release/mah-vm" \
  runtime-llvm/target/release/mah-llvm run --profile prog.mahc
```

Use `--stats` for native call and guard exit counts. `--profile` also
reports compilation timing, heap collections, or the site where
execution delegated. Direct invocations of `mah-llvm` look for
`mah-vm` on your `PATH` unless `MAH_VM_FALLBACK` points to a copy.

Compiled integer operations check for overflow. A recoverable guard
exit resumes the original bytecode instruction with the values already
written to the frame, so decimal arithmetic can continue without
repeating earlier loop iterations. The standalone runtime manages
strings and structs with a tracing mark-and-sweep collector. This
covers the LLVM heap, while fallback programs use the reference VM's
existing runtime.

Read the [performance report](/blog/performance-and-llvm) for measured
tradeoffs between startup, native execution, and fallback.
