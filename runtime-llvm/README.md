# Mah LLVM runtime

`mah-llvm` is a standalone executable for existing `.mahc` artifacts.
P9.1 targets Linux x86-64 and links dynamically to `libLLVM.so.23.1`.
The build uses a small binding to the LLVM 23.1 C API. LLVM 23.1.5 was
used for verification.

From the repository root:

```sh
make vm llvm
MAH_VM_FALLBACK="$PWD/runtime/target/release/mah-vm" \
  runtime-llvm/target/release/mah-llvm run --stats program.mahc
runtime-llvm/target/release/mah-llvm coverage program.mahc
python3 runtime-llvm/tests/smoke.py
python3 runtime-llvm/tests/wire.py
make check-llvm-inventory
python3 runtime-llvm/inventory.py --json
```

`coverage` lists every decoded instruction, including those absent from the
artifact, with an occurrence count and its current status. It also lists
native declarations present in the artifact. The instruction match is
exhaustive, so adding a bytecode instruction requires assigning it a coverage
status before this runtime builds. This structural report does not claim
semantic or workload coverage.

## Coverage inventory

The checked-in `inventory*.tsv` tables cover the MAHC wire format,
built-ins, methods, dispatch, natives, standard-library services, errors,
and CLI modes. Run `python3 runtime-llvm/inventory.py` for status totals or
pass `--json` for schema version 2 with per-row owners, version ranges,
implementation paths, and fixtures.

`reference_fixtures` contains Python unittest selectors for the relevant
reference cases or suites. Run these with `python3 -m unittest SELECTOR`
or prefix that command with `MAH_TEST_VM=rust` to select the Rust VM for
VM-backed tests. `decoder_fixtures` names structural tests.
`llvm_fixture` and `dynamic_coverage` describe the LLVM evidence and
its scope. Rows with partial or missing coverage record the gap.

`make check-llvm-inventory` runs the declaration and fixture checks used
in CI. The smoke suite executes scalar calls on every supported MAHC
minor against both references with JIT and AOT. The wire suite compares
decoded opcode counts and malformed-input diagnostics without executing
the inspected programs.

## Execution

The executable shares the decoder and decimal code with the existing
runtime crate. LLVM verifies and compiles eligible functions through
ORC LLJIT. The native instruction set covers scalar constants, moves,
logical negation, jumps, returns, checked integer arithmetic, and numeric
comparisons. A guard exit can resume the same function in a decimal
continuation. Its frame slots
hold signed 64-bit integers, Bools, and `none`. The top-level driver
supports a small set of instructions for invoking these functions and
writing their results.

The driver buffers output until it reaches a supported program exit.
For unsupported inputs or JIT compilation failures it discards that
buffer and starts the external interpreter with the original artifact
and program arguments. `MAH_VM_FALLBACK` selects that executable and
defaults to `mah-vm` on `PATH`. The `test` subcommand also delegates
to the existing VM. Use `--stats` before the file name to see native
call counts or fallback. Use `--profile` for compile timing or the
site where execution delegated.

The native ABI carries managed strings, Decimals, and aggregates as
runtime-owned handles. ABI version 6 adds a helper for field access,
mutation, and struct and enum pattern checks in compiled functions.
ABI version 7 adds allocation of structs and enums from frame-local slots.
ABI version 8 adds vector and map construction through the same helper.
ABI version 9 adds built-in indexing and assignment to compiled functions.
ABI version 10 adds compiled range and type pattern checks.
ABI version 11 adds managed truth tests in compiled branches and logical negation.
ABI version 12 adds captured operands for moves, returns, and aggregate construction.
ABI version 13 extends capture access to arithmetic, fields, patterns, and built-in indexing.
ABI version 14 adds nested function calls from compiled code.
ABI version 15 adds nested method and callable-field dispatch.
ABI version 16 adds closure creation and shared lexical frames in compiled functions.
Allocation helpers and enabled loop polls expose frame roots and the
current bytecode PC. A nonmoving mark-and-sweep collector traces the active
and suspended frames and follows struct fields. Use `--profile` to see
collection and reclaim counts. The standalone runtime still delegates
unsupported programs to its fallback.
[Performance roadmap](../docs/PERFORMANCE_ROADMAP.md#p9-llvm-backend)

For distribution, `make llvm` also builds a launcher without LLVM linkage.
`mah build --self-contained-llvm` uses LLVM to emit an object for eligible
functions, links it with `cc`, and packages the native code, launcher, bytecode,
and Rust fallback. The launcher checks that the code was generated for the
bundle's bytecode before entering it.
If the build can rule out native execution, the bundle starts its embedded
Rust fallback directly.
