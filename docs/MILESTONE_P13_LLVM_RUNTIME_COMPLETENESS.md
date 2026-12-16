# P13: LLVM runtime completeness

| Overall progress sheet | Estimate |
|---|---:|
| **Weighted P13 estimate** | **21%** |
| Current phase | P13.2 semantics in progress |
| Completed phase gates | 1 of 5 |
| Catalog status | 449 partial, 925 missing, 0 complete |
| Rows with LLVM fixture evidence | 288 of 1,374 |
| Reference VM fallback allowed at release | No |
| Last reviewed | 2026-12-16 |

The weighted estimate uses phase weights of 15%, 45%, 25%, 10%, and 5%
for P13.1 through P13.5. P13.1 has passed its inventory gate. The remaining
phase estimates are 10%, 5%, 0%, and 0%. The weighted total is 20.75%,
rounded to 21%. The review verified the additional P13.2 coverage below.
The weighted estimate remains provisional while those rows are partial
and the phase gate is open. The inventory counts record the current
implementation evidence separately.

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
and vector joining. Decimal arguments and constants cross the native ABI
as runtime-owned handles. Exact arithmetic returns through ABI helpers to
the compiled instruction stream. See
`docs/PERFORMANCE_ROADMAP.md` P13 for the maintained implementation notes.

## P13.1 — Runtime contract and coverage inventory

**Status: complete.** The catalog has 1,374 rows across 20 categories.
It covers all 23 supported MAHC minors, 68 wire opcodes, 11 known sections,
115 native declarations, 63 native methods, and 122 standard-library extern
declarations, including aliases. The remaining rows cover operand and
payload variants, decoder diagnostics, built-in types and traits,
operators, dispatch, reflection, decorators, standard-library exports,
services, scheduler transitions, concurrency, error behavior, and CLI
entry points.

At the P13.1 gate, the catalog had 372 partial rows and 1,002 missing
rows. It recorded scoped LLVM fixture evidence for 217 rows. The JIT and AOT runners execute the
scalar version fixture across MAHC 1.0 through 1.22. The cross-decoder
fixture inspects every wire opcode, checks all 27 opcode version gates,
and compares 11 malformed inputs. The shared decoder checks do not promote
a runtime operation to complete.

Run `make check-llvm-inventory` for the same drift checks used by the
[LLVM inventory workflow](../.github/workflows/llvm-inventory.yml).
The checks use Python format tables, the compiler's standard-library
declarations, both native registries, both decoders, and the live Rust
method and built-in type tables. The catalog explicitly records the
pre-existing difference in `RuntimeError.Printable.to_string` registration.
Python registers the trait method and Rust supplies generic structural
formatting without that registration.

`python3 runtime-llvm/inventory.py --json` emits schema version 2. Each row
has an owner and a named reference fixture or suite to use for parity.
`llvm_fixture` and `dynamic_coverage` record existing LLVM evidence.
`decoder_fixtures` links structural cross-decoder checks. A row can use a
reference suite while its specific behavior still needs a direct parity
case. `mah-llvm coverage FILE` reports instruction counts for one artifact.

### Work items

- [x] Enumerate every supported MAHC minor version and version-gated opcode,
  native declaration, native method, type, and bytecode section from the
  decoder and format tables.
- [x] Enumerate each opcode's operand shapes and semantic variants, not just
  its opcode number. Include branch targets, optional operands, variadic
  operands, register/address forms, and debug metadata.
- [x] Enumerate built-in types, operators, dynamic and trait methods,
  reflection operations, decorators, and native method signatures from the
  resolver, runtime method tables, and bytecode format.
- [x] Enumerate all standard-library extern declarations and their
  implementation paths. Include filesystem, process, socket, HTTP, time,
  random, regex, I/O, reflection, bytes, promises, threads, and channels.
- [x] Enumerate observable error paths: malformed artifacts, type/arity
  errors, indexing and range errors, checked errors, thrown values,
  `defer`, cancellation, I/O failures, and source-location/backtrace output.
- [x] Enumerate CLI commands and modes (`run`, `build`, `test`, `coverage`,
  profiling/statistics, bundle/self-contained modes, and argument/env
  handling) for both JIT and AOT executables.
- [x] Add a checked-in, machine-readable coverage catalog. Every row must
  record: stable identifier, supported version range, operand/value shape,
  reference implementation, LLVM implementation/helper, parity fixture,
  dynamic coverage, and status (`missing`, `partial`, or `complete`).
- [x] Separate structural classification from dynamic parity. Mark an
  operation complete only when all valid shapes and applicable failure
  behavior have direct LLVM implementation and tests.
- [x] Make CI compare the inventory against decoder/runtime declarations so
  new operations cannot silently appear unclassified. Require a fixture for
  every complete row and a reason/owner for every partial row.
- [x] Add a report mode that emits stable machine-readable output (for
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

**Status: in progress (estimated 10%, exit gate open).**

The compiled paths now cover nested calls and method dispatch, closures
with shared captures, arithmetic, managed truth tests, aggregate construction
and access, String and Vector slices, selected pattern checks, and
same-frame catches for explicit throws. Terminal diagnostics have direct
coverage for the failures listed below. Catchable runtime faults,
cross-frame unwinding, active `defer` scopes, reflection, decorators,
and full operand and artifact-version parity still block the phase exit.

Direct function calls bind positional and named arguments, mark omitted
defaults for evaluation in the callee, and build managed positional and
keyword rest containers. Positional and keyword spreads work for the
supported call paths. Debug and release fixtures match Python and Rust
with JIT and AOT fallback unavailable. Direct call diagnostics remain open.

Closures carry a traced handle to their defining frame. Fresh activation
frames share live captured slots while the caller is suspended and
retain those slots when closures escape. JIT and AOT parity covers
multiple lexical depths, mutation through sibling closures, recursive
named calls, function identity, and collection of unreachable closure
cycles. Captured operands outside supported compiled instructions use the
local continuation.

The driver and local continuation register inherent, trait, and
function-item methods, and dispatch through the registered target or a
callable field. The regular compiler pipeline exercises prelude method
registration, method defaults, keywords, and spreads with fallback
unavailable. Native method variants, custom `Printable` formatting,
and dispatch errors remain partial.

The native ABI carries fractional and large Decimal arguments,
constants, and returns through JIT and AOT entries. The standalone
four-runner fixture verifies these paths without guard exits. Nested
callees also enter native code when passed a Decimal. ABI version 5
handles exact arithmetic, comparisons, and eager Boolean operations
without unwinding the compiled frame on success. A counted loop
that overflows a compact integer continues in native code with a Decimal.
Division by zero, Decimal traps, and operand type errors have direct
terminal diagnostics on both LLVM runners. Checked error handling
remains open.

Struct and enum fields preserve exact Decimals and callable values through
mutation and aliasing. Both LLVM runners have parity fixtures for default
structural formatting and for construction and matching of implicit
`Option` variants. ABI version 6 keeps field reads, field writes, and
struct and enum pattern checks in the compiled function. Debug and release
fixtures verify those paths without guard exits. Field-operation
failures report the reference diagnostic and bytecode source location,
preserve prior output, and exit directly in programs without handlers.
Checked errors, cyclic formatting, and custom `Printable` behavior still
need direct coverage.

ABI version 7 constructs structs, user enums, and implicit `Option` values
from frame-local operands in compiled functions. JIT and AOT fixtures cover
fresh identity and managed fields through allocation loops.

The same aggregate helpers now construct explicit `RuntimeError` values.
JIT and AOT fixtures cover the `DivisionByZero` and `Internal` variants,
the `message` field, identity, default formatting, and variant and type
matching.

An explicit `throw` of a `RuntimeError` or registered `Error` value
now transfers the original value to the first enclosing handler in the
same frame. The JIT and AOT success path through a `try` stays compiled.
A compiled throw resumes in the local bytecode continuation. Debug and
release fixtures cover type and variant catches, an unmatched inner arm
that rethrows to the outer handler, and an empty defer stack. The runner
still delegates runtime faults in programs with handlers, invalid and
uncaught throws, cross-frame propagation, and active defer scopes.

ABI version 8 adds vector and map construction from frame-local operands.
JIT and AOT fixtures cover empty and nested collections, fresh identity,
aliasing, and duplicate numeric keys with stable insertion order.
Invalid map keys in literals, reads, and writes report terminal errors
with source locations when DEBUG data is available. The same applies to
invalid index types, out-of-range Vector writes, and Vector slice
assignment. String and Vector slice reads stay in compiled functions.
Both runtimes use the same clamping rules for exact integer bounds,
including bounds beyond machine-sized indices. Vector slices preserve
nested aliases while allocating a new outer container.

ABI version 9 keeps positional built-in Index and IndexAssign calls in
compiled functions. The helper resolves the method against the current
registry.
Fixtures cover Unicode string indexing, Decimal keys and values, and
mutation through aliases in JIT and AOT.

ABI version 10 adds compiled range and type checks. Fixtures cover mixed
range operand types, exact Decimal bounds, String ordering, declared record
types, and implicit enum type checks. Unmatched patterns terminate with the
reference diagnostic in programs without handlers.

ABI version 11 evaluates managed truth values for branches and logical
negation without leaving compiled code. Fixtures cover empty Strings,
exact Decimals, collections, and implicit `Option` values in JIT and AOT.

ABI version 12 reads and writes captured variables for moves, returns, and
aggregate construction in compiled functions. Both LLVM runners verify
that sibling closures share live Decimal slots and preserve values in
records, options, vectors, and maps without guard exits.

ABI version 13 extends compiled capture access to arithmetic, field
reads and writes, pattern tests, and built-in indexing. JIT and AOT
fixtures verify that these operations observe the latest shared value
and preserve exact Decimal results.

ABI version 14 keeps callers compiled across supported nested function
calls and roots suspended caller values. Fixtures exercise keyword
recursion, default arguments, exact Decimal results, and caller roots
through garbage collection. An unsupported callee aborts the LLVM
invocation so it cannot replay a partially executed call.

ABI version 15 keeps callers compiled while invoking supported native
methods, registered methods, and callable fields. The direct String fast
path shares the normal method resolver when a specialization cannot apply.

ABI version 16 creates closures in compiled functions. Before a nested
call, the compiler's runtime helper publishes the caller's live slots to
the shared lexical frame. It reloads those slots after the callee returns
and preserves the frame when the defining function exits. Both LLVM
runners verify shared writes before and after the defining function returns.

ABI version 17 keeps the `value.type_name` native in compiled functions.
The driver and runtime helper share type lookup and display-name formatting.
Fixtures verify `None`, `Option`, names for the other supported values,
and results written to local slots, captured slots, and the return register.

ABI version 18 shares the native call path between `value.type_name` and
`string.chars`. The latter returns a fresh vector of Unicode code points
and reuses immutable one-character strings within each split. Fixtures
cover collection during the split, terminal type errors, and a Unicode
`std:csv` parse on both LLVM runners.

`string.code_point` uses the same helper and returns a compact integer
for one Unicode scalar. JIT and AOT fixtures cover supplementary values,
combining marks, and terminal diagnostics for non-String inputs and
incorrect lengths. The Unicode `std:url.parse` fixture runs directly on
JIT. The AOT image reached its 64-function limit before emitting
`url.parse`.

ABI version 19 stores Type values directly in frame slots, with identity
defined by the kind and index. `hooks.set_type` registers data by the
struct's internal name. `hooks.of` retrieves that data for struct
instances while the collector keeps registered values alive. The JIT
and AOT fixture covers captured Type writes, replacement, lookup after
collection, and exclusion of same-name enums. Full decorator execution
and the `std:reflect` wrappers still need direct parity.

### Decoder and instruction execution

- [ ] Execute every validated instruction and operand shape for all
  supported MAHC versions, including uncommon forms and older artifacts.
- [ ] Move every currently local-only continuation operation into LLVM
  machine code or a documented direct runtime ABI call. In particular,
  keep nested calls and captured operands in the compiled instruction stream.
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

Use the Mahtab application benchmark below to guide the first application
slice across P13.2 and P13.3. Extract reusable Rust-backed services behind
interfaces that take explicit inputs and can be called from either runtime.
Keep interpreter frames, values, and task state behind each runtime's own
adapter. Start with the operations required for offline rendering and
OpenAPI generation. Use live HTTP, sockets, and TLS as later integration
checks. [Selective AOT linking](PERFORMANCE_ROADMAP.md#p14-tree-shaking-and-lean-aot-bundles)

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

1. P13.1's declaration-derived catalog and drift check are complete.
2. Finish P13.2 by value family and instruction family, prioritizing
   closures/calls, errors/unwinding, and complete bytecode semantics.
3. Implement P13.3 services from deterministic primitives outward: I/O and
   bytes, math/random/time, filesystem/process, sockets/HTTP, then
   promises/scheduler/threads/channels.
4. Close cross-cutting identity, GC, diagnostics, old-artifact, JIT/AOT,
   and randomized parity gaps.
5. Remove fallback only after no-fallback tests cover every complete row;
   then run P13.5 as the release gate.

## Development workflow

1. Pick one observable blocker from the Mahtab benchmark or the next
   unchecked phase item. Record the workload, the failure or parity gap,
   and what the slice needs to prove. Group changes that share a runtime
   invariant, such as rooting caller values across a nested call.
2. Select the smallest fixture that reproduces the gap. Run
   `make -j3 test-llvm-parity LLVM_TESTS=<test_method>` after changes.
   The build precedes execution, so the fixture uses JIT and AOT runners
   from the same source. Read the focused diagnostic first and consult the
   full log when it adds evidence.
3. Check observable behavior with fallback disabled. Assert exact guard
   counts when they prove the path stays compiled. For a test of resuming
   a continuation, check that it resumed and produced the expected result.
4. At the end of the slice, run `make -j3 test-llvm`. Update the affected
   inventory rows with the fixture and remaining coverage gaps. Record
   the milestone change here, including the next Mahtab blocker when the
   slice moves that benchmark forward.

To find the current application blocker, compile fresh release bytecode
from the demo source and profile the offline render with a missing fallback.

```sh
scratch=$(mktemp -d)
make -j3 llvm
python3 -m mah build ../demo-mahtab/src/main.mh --target release -o "$scratch/night-shelf.mahc"
MAH_VM_FALLBACK="$scratch/missing" runtime-llvm/target/release/mah-llvm \
  run --profile "$scratch/night-shelf.mahc" --render /
```

## Application benchmark — Mahtab and Night Shelf

Use the real Night Shelf source at `../demo-mahtab/src/main.mh`, with its
embedded templates and installed `pkg:mahtab` dependency. Record the
Mahlang, demo, and locked dependency revisions for each run. Benchmark
`--render /` and `--openapi` first. They exercise the framework and its
standard-library dependencies without opening a network listener.

- [ ] Run both commands directly on LLVM with a fallback executable that
  fails if launched. Compare exit status and output with Python and Rust.
  Compare OpenAPI output byte-for-byte. Normalize only the elapsed time in
  the rendered page.
- [ ] Record compile time, bytecode bytes by section, instruction and
  native declaration counts, AOT code and launcher sizes, compressed
  bundle size, and packaged native features. Measure process startup plus
  workload time separately for an empty extraction cache and a populated
  one. Label fallback runs explicitly and publish the sample count and
  variation with the median.
- [ ] Add a live loopback HTTP request benchmark after socket support lands.
  Keep server startup and steady-state request timings separate.

Baseline from December 16, 2026 on Linux x86-64, Intel i7-13620H.
Mahlang `2f98fb3`, demo `4b3e07c`, and Mahtab dependency `26b6545`.

| Build | Bytecode bytes | Instructions |
|---|---:|---:|
| Debug | 268,841 | 21,789 |
| Release | 197,048 | 21,789 |
| Release with SSA disabled | 197,053 | 21,790 |
| Release with optimization disabled | 210,510 | 24,472 |

The optimized release artifact declares 619 functions, 125 exception
handlers, and 68 native declarations. At the baseline revision, the LLVM
driver rejected the program at the handler check. Its 2,012,378-byte
bundle contains the compressed Rust fallback, and the standalone Rust bundle is
4,197,671 bytes. The LLVM-packaged fallback took about 28 ms warm and
58 ms cold to render the home page, and 41 ms warm and 75 ms cold for
OpenAPI. These are whole-process fallback timings. Direct Rust execution
of the same release bytecode took about 15 ms and 36 ms respectively.

After adding `hooks.of` and `hooks.set_type`, both `--render /` and
`--openapi` on a fresh release artifact stop at `socket.connect` with
fallback disabled. The preflight check sees the socket declaration
before either offline command executes.

Keep the current phase estimates and exit-gate status in the progress
sheet at the top of this checklist. Use completed inventory rows and exit
checks as the basis for estimates.
