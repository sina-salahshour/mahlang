# P13: LLVM runtime completeness

| Overall progress sheet | Estimate |
|---|---:|
| **P13 complete** | **10%** |
| Current phase | P13.1 inventory and P13.2 semantics, both in progress |
| Completed phase gates | 0 of 5 |
| Reference VM fallback allowed at release | No |
| Last reviewed | 2026-12-02 |

The percentage is a planning estimate, not an opcode count or a claim that
the LLVM runtime is production-complete. It uses phase weights of 15% for
P13.1, 45% for P13.2, 25% for P13.3, 10% for P13.4, and 5% for P13.5.
Current phase estimates are 25%, 10%, 5%, 0%, and 0%, respectively; the
weighted result is 9.5%, rounded to 10%. Replace these estimates with
inventory-derived measurements once P13.1's machine-readable catalog is
complete. No phase currently passes its exit gate.

## Objective and invariants

Make `runtime-llvm/` execute every valid program supported by Mahlang without
delegating execution, tests, or unsupported runtime operations to the Rust
VM. Keep Python and Rust as independent behavioral references. This is a
semantic-coverage milestone: every supported artifact version, operand
shape, value kind, service, and observable failure behavior must work in the
LLVM runtime.

Maintain these invariants throughout the work:

- Do not use Rust VM execution as a fallback. LLVM runtime helpers may use
  Rust implementation code, but they must implement behavior directly and
  must not invoke, embed, or re-enter `mah-vm` or the Python VM.
- Preserve the behavior of the Python and Rust reference runtimes. Fix a
  reference implementation only as a separate, justified compatibility
  change with its own tests.
- Validate malformed bytecode before execution. Preserve supported MAHC
  versions, debug positions, argument evaluation order, exceptions,
  identity, aliases, and exit status.
- Work in small, reviewable slices. Each completed runtime slice gets its
  own tests, roadmap update, validation, and commit authored as Sina
  Salahshour (`snslhshr@gmail.com`). Never include unrelated website work in
  an LLVM commit.
- Keep partial coverage labeled partial. A working smoke example or opcode
  dispatch arm alone does not close an inventory row.

## Current baseline

The executable has an LLVM JIT path, a separate AOT runner, a local
continuation/driver for selected operations, a managed heap, and a fallback
path for unsupported work. Current smoke tests run selected cases with the
fallback executable unavailable. That proves only the covered cases; normal
CLI execution can still delegate to the reference VM.

Implemented slices include selected scalar instructions and arithmetic,
local calls for a subset of functions, debug/coverage output, managed
strings, structs and enums, vectors and maps, supported collection
indexing/mutation, selected equality and matching, and direct string and
collection methods. Recent direct method coverage includes string
replacement, number parsing, padding, search, splitting, line extraction,
and vector joining. Decimal local-call arguments and nested calls can still
run through the local continuation rather than compiled machine code. See
`docs/PERFORMANCE_ROADMAP.md` P13 for the maintained implementation notes.

## P13.1 — Runtime contract and coverage inventory

**Status: in progress (estimated 25%).** The initial catalog contains 23
MAHC version rows, 68 wire opcode rows, 115 native declarations, and 11
known bytecode sections. A scalar call-and-print fixture compares both
reference VMs with JIT and AOT across MAHC 1.0 through 1.22.
Version and opcode rows with direct execution remain partial pending
coverage of their semantic variants and failure behavior.

The current `mah-llvm coverage FILE` command classifies instruction kinds
found in an artifact. Its exhaustive instruction match is useful for
structural drift, but it does not yet account for all versions, operand
shapes, values, methods, natives, errors, services, schedulers, or CLI
behavior.

The [catalog](../runtime-llvm/inventory.tsv) records opcode encodings,
introduction minors, wire operand sequences, native arities, and section
IDs. For sections, the version range records when decoders accept the
section. META is optional on all supported headers and was introduced to
encoders in 1.14. A no-fallback fixture verifies that the JIT skips unknown
optional sections and rejects unknown, duplicate, or version-ineligible
sections before producing output. Section payload variants still need
separate evidence. The native rows use the Python runtime registry and
the Rust linker's names and arities. Scalar output has direct LLVM native
parity evidence. Run
`make check-llvm-inventory` to check it against the Python format tables
and Rust decoder. `python3 runtime-llvm/inventory.py --json` emits the
versioned report. The phase checkboxes below track coverage of the full
runtime contract.

### Work items

- [ ] Enumerate every supported MAHC minor version and version-gated opcode,
  native declaration, native method, type, and bytecode section from the
  decoder and format tables.
- [ ] Enumerate each opcode's operand shapes and semantic variants, not just
  its opcode number. Include branch targets, optional operands, variadic
  operands, register/address forms, and debug metadata.
- [ ] Enumerate built-in types, operators, dynamic and trait methods,
  reflection operations, decorators, and native method signatures from the
  resolver, runtime method tables, and bytecode format.
- [ ] Enumerate all standard-library extern declarations and their
  implementation paths. Include filesystem, process, socket, HTTP, time,
  random, regex, I/O, reflection, bytes, promises, threads, and channels.
- [ ] Enumerate observable error paths: malformed artifacts, type/arity
  errors, indexing and range errors, checked errors, thrown values,
  `defer`, cancellation, I/O failures, and source-location/backtrace output.
- [ ] Enumerate CLI commands and modes (`run`, `build`, `test`, `coverage`,
  profiling/statistics, bundle/self-contained modes, and argument/env
  handling) for both JIT and AOT executables.
- [ ] Add a checked-in, machine-readable coverage catalog. Every row must
  record: stable identifier, supported version range, operand/value shape,
  reference implementation, LLVM implementation/helper, parity fixture,
  dynamic coverage, and status (`missing`, `partial`, or `complete`).
- [ ] Separate structural classification from dynamic parity. Mark an
  operation complete only when all valid shapes and applicable failure
  behavior have direct LLVM implementation and tests.
- [ ] Make CI compare the inventory against decoder/runtime declarations so
  new operations cannot silently appear unclassified. Require a fixture for
  every complete row and a reason/owner for every partial row.
- [ ] Add a report mode that emits stable machine-readable output (for
  example JSON) as well as a readable terminal summary. Keep per-file
  artifact coverage separate from the complete runtime catalog.

### Exit gate

The catalog accounts for every supported format version, opcode and operand
shape, built-in/runtime operation, native, native method, service, error
surface, scheduler/thread operation, and CLI entry point. CI fails when
either reference declarations or the decoder add an unclassified row. Every
row has a named implementation owner and a parity fixture; no row is marked
complete based only on structural presence.

## P13.2 — Complete bytecode and value semantics

**Status: in progress (estimated 10%).**

### Decoder and instruction execution

- [ ] Execute every validated instruction and operand shape for all
  supported MAHC versions, including uncommon forms and older artifacts.
- [ ] Move every currently local-only continuation operation into LLVM
  machine code or a documented direct runtime ABI call. In particular,
  remove the current gap where Decimal arguments and nested local calls
  bypass compiled code.
- [ ] Implement complete call semantics: recursion, fresh activation frames,
  returns, argument evaluation order, optional and named arguments,
  variadics, dynamic dispatch, trait dispatch, method overrides, and
  callable values.
- [ ] Implement closures and captures with the language's reference and
  mutation semantics. Preserve captured variables across caller return and
  across nested/recursive calls.
- [ ] Implement `Defmethod`, decorators, reflection, and runtime type/value
  inspection. Respect override order and user-installed methods.
- [ ] Implement all control flow, iterators, pattern matching, ranges,
  type tests, and branches with exact target and evaluation semantics.

### Values, memory, and identity

- [ ] Inventory and represent every supported value: none/bool/number,
  Decimal, strings, vectors, maps, structs, enums, functions/closures,
  bytes, errors, promises, threads/channels, shared references, and any
  other value admitted by the reference runtime.
- [ ] Preserve equality and identity rules per value type, including
  aliases, cycles, nested containers, numeric key equivalence, and
  collection ordering.
- [ ] Ensure every mutable value is rooted through all allocation and
  runtime helper paths. Test tracing collection with deep graphs, cycles,
  aliases, live closures, and suspended tasks.
- [ ] Define and test stringification/printing for every printable value;
  unsupported printing must not silently route execution to the Rust VM.
- [ ] Implement copy/clone behavior exactly, including shallow/deep options,
  alias preservation, cycles, and unsupported/cyclic edge cases.

### Errors and debug behavior

- [ ] Implement checked-error propagation, `try`/handler matching,
  rethrowing, `defer` ordering, and cleanup during normal and exceptional
  returns.
- [ ] Preserve error values, error kinds, messages, source file/line/column,
  and normalized backtraces across JIT and AOT execution.
- [ ] Match reference behavior for invalid operands and malformed runtime
  operations. Invalid bytecode must remain a decoder error before any user
  code or side effect runs.
- [ ] Verify evaluation order when an error, native call, handler, or
  deferred action is involved.

### Parity fixtures

- [ ] Build direct bytecode fixtures for every instruction/operand shape
  that cannot be reached reliably from source.
- [ ] Differentially compare Python, Rust, JIT, and AOT stdout, stderr,
  exit status, return values, and normalized errors.
- [ ] Add generated valid programs and boundary-value cases for numbers,
  indexes, lengths, nested calls, and aggregate graphs.
- [ ] Keep no-fallback execution in all direct coverage tests; tests must
  fail if the LLVM process attempts to launch a missing fallback.

### Exit gate

Every valid supported bytecode shape and value kind runs directly on LLVM.
Differential fixtures match Python and Rust for output, errors, status,
evaluation order, identity, aliasing, and debug locations. No function or
instruction path relies on an interpreter continuation as its execution
engine, and no unsupported valid input reaches a VM subprocess.

## P13.3 — Complete runtime services

**Status: not started as a phase (estimated 5% direct support inherited from
shared scalar/string helpers).**

Implement the complete native and standard-library contract from P13.1.
Keep operating-system and network behavior behind documented direct helpers;
helpers may not invoke either reference VM.

### Native and standard-library surfaces

- [ ] I/O: print/write/input/read-line, stream behavior, EOF, encoding, and
  applicable failure paths.
- [ ] Numbers and math: all native math functions, Decimal conversions,
  domain/overflow behavior, and parity with reference rounding.
- [ ] Strings and bytes: all string methods, Unicode/code-point behavior,
  byte indexing and mutation, conversion/encoding, hex/base64, and malformed
  text handling.
- [ ] Random and time: seeding, reproducibility, fresh generators,
  monotonic/wall clocks, sleeps, cancellation, and deadlines.
- [ ] Regex: compilation and matching semantics, captures, global matches,
  invalid patterns, and engine-specific compatibility.
- [ ] Reflection and formatting: type names/fields/variants, dynamically
  called methods, display formatting, and error cases.
- [ ] Filesystem: path handling, metadata, traversal/globs, read/write,
  permissions, missing paths, and platform-specific failure mapping.
- [ ] Process: spawn, arguments, environment, stdin/stdout/stderr,
  termination, exit codes, and launch errors.
- [ ] Sockets and HTTP: request/response behavior, headers, body streams,
  redirects/timeouts, DNS and connection errors, server lifecycle, and
  deterministic local network tests.

### Async, promises, and concurrency

- [ ] Cooperative async scheduling, timers, task wakeups, cancellation,
  and deterministic ordering.
- [ ] Promise construction, resolution, failure, chaining, and observable
  pending/settled/failed states.
- [ ] Threads, thread pools, join behavior, panic/failure reporting,
  channels, shared references, atomic transactions, and cross-thread value
  transfer/identity semantics.
- [ ] GC roots for active, queued, sleeping, blocked, and completed tasks;
  test collection while each state is live.
- [ ] Verify scheduler fairness and ordering against the Rust and Python
  references using deterministic clocks and local fixtures.

### Exit gate

The full existing runtime and standard-library test suites pass on LLVM.
Each native has success and applicable failure tests. Network tests use
local deterministic endpoints. Scheduler, timer, thread, channel, and atomic
tests assert both result and ordering. No native dispatch re-enters a
reference VM.

## P13.4 — Remove interpreter fallback

**Status: not started (0%).** This begins only after the runtime coverage
gates make unsupported behavior a test failure rather than a delegation.

- [ ] Delete `MAH_VM_FALLBACK` lookup and the `mah-vm` subprocess path from
  execution.
- [ ] Remove embedded Rust VM payloads, fallback-only bundle startup, and
  CLI `test` delegation. Implement test execution in LLVM before removing
  delegation.
- [ ] Remove fallback-specific profiling labels and counters. Replace them
  with explicit coverage diagnostics that identify the exact catalog row
  and fail tests on unsupported valid behavior.
- [ ] Make JIT/AOT build, package, and startup depend only on the documented
  LLVM toolchain and platform runtime libraries.
- [ ] Audit build scripts, packaging, README instructions, and tests for
  hidden Rust VM binaries, embedded bytecode, environment variables, or
  subprocess execution.
- [ ] Run with `mah-vm` absent from `PATH` and set `MAH_VM_FALLBACK` to a
  sentinel executable that fails if launched. Cover run, build, bundle,
  tests, errors, and CLI argument forwarding.
- [ ] Inspect executable contents and link dependencies to verify that no
  interpreter payload or fallback library remains.

### Exit gate

No fallback variable, subprocess, embedded VM, fallback-only bundle path,
or test delegation remains. All commands work with `mah-vm` absent and a
sentinel fallback configured. Unsupported valid programs fail with a
coverage diagnostic and a nonzero status; they never execute elsewhere.

## P13.5 — Release conformance gate

**Status: not started (0%).**

- [ ] Run the complete Python, Rust, JIT, and AOT compatibility corpus,
  including the project examples and all standard-library tests.
- [ ] Include every supported old MAHC version and archived artifact
  fixture, not only artifacts built by the current compiler.
- [ ] Add randomized valid-bytecode generation, shrinking, and persisted
  regression fixtures. Keep malformed-bytecode tests separate and verify
  they fail before side effects.
- [ ] Normalize only intentionally unstable diagnostics (such as temporary
  paths or clock values); compare all other output byte-for-byte.
- [ ] Assert zero fallback attempts in CI and publish the static inventory
  plus dynamic coverage report with release artifacts.
- [ ] Inspect JIT/AOT linking and bundle contents on every supported build
  platform.
- [ ] Document supported platform/runtime prerequisites and the exact
  validation commands in `runtime-llvm/README.md`.

### Exit gate

Every inventory row is complete and has passing parity coverage. All
differential, native, standard-library, malformed-input, randomized, JIT,
and AOT gates pass. CI proves zero fallback attempts. Any incomplete or
unclassified row blocks the LLVM runtime release.

## Recommended implementation order

1. Finish P13.1's declaration-derived catalog and drift check. This makes
   the large remaining surface visible and gives every slice a closure
   criterion.
2. Finish P13.2 by value family and instruction family, prioritizing
   closures/calls, errors/unwinding, and complete bytecode semantics.
3. Implement P13.3 services from deterministic primitives outward: I/O and
   bytes, math/random/time, filesystem/process, sockets/HTTP, then
   promises/scheduler/threads/channels.
4. Close cross-cutting identity, GC, diagnostics, old-artifact, JIT/AOT,
   and randomized parity gaps.
5. Remove fallback only after no-fallback tests cover every complete row;
   then run P13.5 as the release gate.

Update the progress sheet and the P13 section in
`docs/PERFORMANCE_ROADMAP.md` whenever a phase estimate changes. A phase
percentage should be based on completed inventory rows and exit checks,
not commits, lines of code, or the number of smoke tests.
