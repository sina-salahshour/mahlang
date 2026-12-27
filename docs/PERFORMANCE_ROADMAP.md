# Mah performance roadmap

Start with reproducible measurements, indexed source locations, and linear-time string iteration. Then specialize hot Rust VM paths and use their results to decide how much optimizer infrastructure to build. Use the Python VM as the semantic reference and benchmark it separately because it remains the CLI default for single-file runs.

## Initial performance findings

- **Compilation latency.** `run`, `build`, and `check` preprocess in the CLI and then again in the driver. Source-location lookups scan the segment list linearly. Debug lowering repeats the lookup for nearly every emitted instruction. In one profile of `examples/http_server.mh`, source mapping accounted for 0.74 s of 1.70 s of profiled compilation. [CLI](../mah/cli/main.py#L488) · [Driver](../mah/compiler/driver.py#L136) · [Source map](../mah/preprocessor.py#L345) · [Debug lowering](../mah/bytecode/lower.py#L677)
- **Iteration.** Each generic `for` step dispatches `Iterator.next`, reads its return value, checks for `Option.some`, and extracts its payload. The built-in range iterator currently executes a Mah method on every step. The string iterator additionally calls `len()` and `char_at()` each time. The Rust implementation rescans UTF-8 for those calls, making a complete string traversal quadratic in string length. [Loop emission](../mah/compiler/codegen.py#L1019) · [Prelude iterators](../mah/std/prelude.mh#L120) · [Rust character lookup](../runtime/src/vm/methods.rs#L105)
- **Calls and dispatch.** Positional Rust calls build an argument vector, format a label for arity errors, and allocate a heap frame. Method calls also look up the target in a hash table. The inner VM loop repeatedly borrows the task and clones its frame reference. [Frame creation](../runtime/src/vm/exec.rs#L1387) · [Dispatch loop](../runtime/src/vm/exec.rs#L1512) · [Calls](../runtime/src/vm/exec.rs#L1738)
- **Decimal arithmetic.** Rust already has inline small-coefficient paths for some arithmetic. Addition and comparison of small coefficients with different exponents can fall back to bigint alignment. Remainder computes a quotient and remainder, then reconstructs the remainder. These are candidates for targeted profiling and exact fast paths. [Decimal operations](../runtime/src/decimal.rs#L455) · [Comparison](../runtime/src/decimal.rs#L665)
- **Compiler IR.** The compiler emits flat three-address instructions with `(lexical depth, slot)` operands and lowers them one-for-one to bytecode. The resolver allocates slots monotonically, and codegen uses the same allocator for temporaries. A function-level control-flow graph would let us reason about liveness and effects before committing to slots and instruction offsets. [Codegen](../mah/compiler/codegen.py#L1) · [Slot allocator](../mah/compiler/resolve.py#L275) · [Bytecode lowering](../mah/bytecode/lower.py#L1)

## Preliminary measurements

Local smoke measurements at `b0c5364`, Linux x86-64 on an i7-13620H, Python 3.14.10 and release `mah-vm` 0.4.0. Times are medians after one warm-up, with seven measured process runs per cell. Both VMs ran the same prebuilt debug bytecode. Times include process startup, decoding, linking, execution, and one final print. Outputs were checked for each run. These figures help choose workloads for P0. They are single-machine results.

| Workload | Rust | Python |
|---|---:|---:|
| Startup and one print | 1.37 ms | 92.23 ms |
| Sum 0 through 99,999 with `while` | 34.50 ms | 565.23 ms |
| Same sum with range `for` | 97.37 ms | 2,192.09 ms |
| 100,000 calls to a one-argument increment function | 44.09 ms | 762.07 ms |
| 100,000 iterations accumulating `i % 7` | 53.00 ms | 708.59 ms |

On Rust, walking a string and accumulating the length of each character took 16.49 ms for 4,000 repeated `é` code points, 84.37 ms for 16,000, and 962.11 ms for 64,000. The unprofiled debug compile of `examples/http_server.mh` took 1,015 ms, including one preprocessing pass that took about 41 ms on its own. The compile API measurement used 11 runs after warm-up and excluded CLI startup.

An in-memory prototype replaced only the linear source-map lookup with binary search. In a separate five-run comparison on the HTTP example, debug compilation went from 1,017 ms to 288 ms, and release went from 204 ms to 212 ms. Both profiles produced byte-for-byte identical output with and without the prototype.

## Running the benchmarks

```sh
make bench
make bench BENCH_ARGS='--case compile --runs 3 --profile'
```

The runner reports the Git revision, Python version, platform, Rust VM version and binary hash, followed by median, minimum, and maximum timings. Compilation measures the compiler API and the CLI separately for debug and release builds. Startup measures a fresh process running prebuilt bytecode that prints one value. Execution measures the fixture body with Mah's millisecond monotonic clock after program load and setup. Each workload checks its output and reports the measured function's frame slots.

### P1 results

Local medians on the same machine as the preliminary measurements, using `8526998` as the baseline. The HTTP comparison uses three runs after warm-up. The data-format comparison uses five baseline runs and three optimized runs.

| Workload | Before | After |
|---|---:|---:|
| HTTP server debug compile | 1,011 ms | 224 ms |
| HTTP server debug CLI build | 1,160 ms | 326 ms |
| HTTP server release compile | 207 ms | 206 ms |
| HTTP server release CLI build | 357 ms | 307 ms |
| Data formats debug compile | 188 ms | 80 ms |

P1 indexes generated source spans and debug line starts with binary search. Each `run`, `build`, and `check` invocation reuses the same preprocessed source. The HTTP server, data formats, threads, and prime number examples produced identical bytecode in both profiles.

### P2 results

Rust medians from five measured runs after warm-up, alternating the `eb97096` baseline VM and the optimized VM on the same bytecode. Each workload checks that the loop yields the expected number of characters.

| Code points | ASCII before | ASCII after | Multibyte before | Multibyte after |
|---:|---:|---:|---:|---:|
| 4,000 | 16 ms | 12 ms | 14 ms | 13 ms |
| 16,000 | 56 ms | 29 ms | 80 ms | 24 ms |
| 64,000 | 532 ms | 90 ms | 965 ms | 92 ms |

Rust caches the character count of long strings and grows an index of UTF-8 byte offsets every 32 code points on demand. ASCII uses direct byte indexing. Iterators retain their visible `text` and `index` fields and share the index through their immutable string. The implementation uses the existing bytecode. Python already traverses strings in linear time through its native code-point length and indexing.

Use the `ascii-4k`, `ascii`, `ascii-64k`, `unicode-4k`, `unicode`, and `unicode-64k` benchmark cases to measure scaling.

### P3 range results

These are local medians from five measured runs after warm-up, alternating
bytecode compiled at `0551b44` with bytecode from the new compiler on the
same VMs. The sum in each range and `while` workload uses 100,000 values.

| Workload | Rust before | Rust after | Python before | Python after |
|---|---:|---:|---:|---:|
| Bounded range | 95 ms | 33 ms | 2,100 ms | 447 ms |
| Bounded range with a computed endpoint | 92 ms | 30 ms | 2,092 ms | 446 ms |
| Equivalent `while` | 33 ms | 32 ms | 474 ms | 470 ms |

Direct bounded ranges still call the prelude's `Iterable.iter` once. The
compiler guards the numeric bounds before using a private cursor, one
comparison and an increment in the loop. The fallback retains the
existing iterator protocol. The range fixtures each gained 102 bytes
and six frame slots. The `while` and custom iterator fixtures produced
identical bytecode, and the bytecode format version stayed the same.

## Priority and effort

Rank reflects expected payoff on the listed workloads, strength of the evidence, and implementation cost. Effort is one contributor's working time, including focused tests and benchmark verification. Estimates for later milestones depend on P0 results and the scope selected.

| Rank | Milestone | Expected effect | Difficulty | Effort |
|---:|---|---|---|---:|
| 1 | P1 Source mapping and CLI preprocessing | High compile-latency impact for import-heavy debug builds | Low–medium | 1–3 days |
| 2 | P2 Linear-time string iteration | Very high on long strings, improving full traversal from quadratic to linear | Medium | 2–5 days |
| 3 | P3 Built-in iterator specialization | High on tight range and collection loops | Medium–high | 4–8 days |
| 4 | P4 Rust calls and dispatch | Medium–high on small functions and method-heavy code | Medium–high | 5–10 days |
| 5 | P5 Exact decimal fast paths | Medium–high on arithmetic dominated by bigint fallback | Medium | 3–7 days |
| 6 | P6 CFG optimization and temporary slot reuse | Medium potential for runtime and frame size, with a larger payoff on expression-heavy code | High | 1–2 weeks |
| 7 | P7 SSA promotion and guarded specialization | Medium–high potential for hot scalar code where P6 exposes redundant work | High | 2–4 weeks |
| 8 | P8 Closure and thread snapshot work | Potentially high for capture-heavy or job-heavy workloads | High | 2–4 weeks for one selected slice |
| 9 | P9 LLVM backend | Potentially high for long-running numerical kernels with proven hot scalar paths | Very high | 4–8 weeks for a prototype |

P0 is the prerequisite, with low–medium difficulty and an estimated 1–2 days.

## Milestones

### P0 Reproducible benchmarks

Implemented in [benchmarks/run.py](../benchmarks/run.py).

Add a small opt-in benchmark runner and checked fixtures. Start with the workloads above, then cover import-heavy debug and release builds, vector and custom iterators, positional and keyword calls, JSON parsing, and one async or thread workload. Report medians and dispersion, commit and build identity, and output checks. Measure compile time, startup, and steady-state execution separately. Record peak memory or frame slots where relevant. Collect opcode, allocation, or CPU profiles for whichever workload the next milestone targets.

Done when one documented command reproduces the baseline on both VMs and the report shows timing variation across repeated runs.

### P1 Source mapping and CLI preprocessing

Implemented and measured in [P1 results](#p1-results).

Index the sorted generated-source segments so mapping can use binary search. Preserve the current behavior at segment boundaries and synthetic spans. Measure whether indexing line starts also pays off. Reuse the preprocessed source within each CLI invocation and preserve existing diagnostics for imports, packages, and the prelude.

Done when debug compilation is measurably faster on import-heavy workloads, source labels and columns agree with the baseline, and project targets and `mah check` still work. Compare bytecode output for representative debug and release builds.

### P2 Linear-time string iteration

Implemented and measured in [P2 results](#p2-results). Direct iterator calls, `for`, and adapters retain code-point semantics, including combining marks and non-BMP characters.

### P3 Built-in iterator specialization

The [bounded range step](#p3-range-results) is implemented. It applies to
direct `a..b` and `a..=b` loops, including computed endpoints. Open ranges,
range values stored in variables, decorators, and bounds outside the
numeric guard use the iterator protocol. Vector and Bytes specialization
needs separate profiling and must preserve live traversal.

### P4 Rust calls and dispatch

First streamline exact-arity positional calls. Cache immutable parameter information, format error labels lazily, and measure direct argument placement into callee frames. Then choose between a per-VM guarded method inline cache and linked-instruction fusion based on profiles. A method cache must account for method-table changes, trait qualification, function-item identity, and mutable callable-field fallback. Fusion candidates include a comparison followed by a conditional jump where control-flow targets and error locations permit. Reduce redundant task and frame borrow work if the dispatch loop remains hot.

Done when small-call or method-heavy workloads improve outside baseline noise and the differential tests cover defaults, keyword/rest arguments, callable fields, decorators, errors, and suspension. Internal changes to linked instructions can use the existing file format. New serialized instructions require versioning and updates to both decoders and VMs.

Implemented direct argument placement for exact-arity positional closure
calls, including methods and callable fields. The binder formats labels only
on errors, scans the parameter names for a single keyword, and lazily caches
ordinary parameter indices for multi-keyword closure calls. It allocates a
keyword rest map only for functions that declare one.

The Rust linker fuses a comparison with an immediately following conditional
jump that reads its result. It still stores the comparison result and keeps
the jump at its original address for other control-flow entries. This keeps
handler and debug addresses valid and uses the existing bytecode format.

Paired Rust release measurements used identical bytecode and alternated the
two binaries on one CPU for 11 pairs per workload. The table shows median
time and the median paired reduction. Each call workload makes 100,000 calls.

| Workload | Before | After | Paired reduction |
|---|---:|---:|---:|
| Positional | 38 ms | 29 ms | 26% |
| One keyword | 54 ms | 42 ms | 23% |
| Two keywords | 55 ms | 42 ms | 24% |
| Method | 45 ms | 37 ms | 20% |
| While loop | 29 ms | 27 ms | 7% |
| Bounded range | 28 ms | 26 ms | 7% |
| Custom iterator | 14 ms | 13 ms | 0% |

### P5 Exact decimal fast paths

Profile `%`, `//`, mixed-exponent small-coefficient addition, and comparison. Start with the costliest case. Consider reusing the division remainder and adding checked fixed-width paths with the existing bigint fallback. Preserve 28-digit decimal semantics, round-half-even, canonical equality and hashing, and the existing errors.

Done when a decimal microbenchmark and a Mah workload improve, and the Rust decimal differential oracle agrees across signed operands, exponent differences, rounding boundaries, overflow, and division by zero.

The Rust release microbenchmark identified remainder as the most expensive
operation in this sample. Before the change, small mixed-exponent operands
took about 175 ns for remainder, 119 ns for integer division, 120 ns for
addition, and 73 ns for comparison. Each sample repeated 64 operand pairs
on one CPU. The small sample used magnitudes from 10 to about 1,200 with one
fractional digit and a divisor of 7. The bigint sample used dividends with
24 digits before the decimal point and three after it, and a divisor with
20 digits before the point and one after it.

Remainder and integer division now use checked `u64` scaling when the
aligned coefficients fit. The bigint remainder path uses the remainder
already returned by division and still checks the quotient precision limit.
Both paths use the existing decimal rounding and canonicalization.

| Decimal microbenchmark | Before | After |
|---|---:|---:|
| Small mixed-exponent remainder | 175 ns | 10 ns |
| Small mixed-exponent integer division | 119 ns | 11 ns |
| Bigint remainder | 300 ns | 255 ns |

Paired Rust release runs used identical bytecode and alternated the
binaries for 11 pairs on one CPU. Each workload used 100,000 iterations.

| Mah workload | Before | After | Paired reduction |
|---|---:|---:|---:|
| Modulo | 43 ms | 32 ms | 26% |
| Integer division | 42 ms | 34 ms | 17% |
| While loop | 28 ms | 29 ms | 0% |
| Bounded range | 28 ms | 29 ms | 0% |

### P6 CFG optimization and temporary slot reuse

Introduce per-function basic blocks before bytecode lowering, with symbolic labels and source positions. Re-emit instructions with relocated jumps, function entries, ordered handler ranges and targets, and debug positions. Begin with provably pure constant folding, temporary copy propagation, unreachable-block elimination, dead temporary removal, and liveness-based reuse of compiler-generated slots. Preserve operations that can throw, suspend, run hooks, or access shared state. Expose a way to compare optimized and baseline compilation independently of whether debug metadata is emitted.

Done when the compiler emits verifiable bytecode that runs on both VMs, with measured reductions in executed instructions or frame slots and a recorded compile-time cost. Compare error output and locations as well as successful results.

The compiler now builds per-function basic blocks from normalized
instructions, folds exact constant operations, forwards temporary copies,
removes unreachable blocks and dead pure writes, and reuses slots with
disjoint local live ranges. Source bindings keep their original slots.
Temporaries used across blocks and exception-handler slots keep dedicated
slots. The graph includes protected-block edges to handlers, and the slot
pass splits blocks at await and transaction boundaries. The emitter
relocates branches, entries, ordered handler ranges and source positions
in the existing bytecode format.

Use `mah build --no-optimize` with either debug or release output to build
the baseline. The Python compiler API accepts `optimize=False`, and the
benchmark harness accepts `--no-optimize`.

Debug compilation medians from 12 alternating pairs on one CPU:

| Program | Instructions | Total frame slots | File size | Compile time |
|---|---:|---:|---:|---:|
| `traits.mh` | 857 → 815 | 527 → 277 | 8,762 → 8,527 B | 16.3 → 19.1 ms |
| `http_server.mh` | 14,695 → 13,204 | 9,522 → 3,019 | 170,914 → 161,260 B | 243.6 → 313.5 ms |

The `constant-loop` benchmark runs 100,000 iterations with a literal
expression and an unreachable branch. Its work frame went from 19 to
4 slots. In seven alternating pairs on one CPU, its median runtime
went from 45 to 30 ms on Rust and 913 to 571 ms on Python. The plain
`while`, bounded range, and positional call timings varied by about
2% or less even though their work frames also shrank.

### P7 SSA promotion and guarded specialization

Promote eligible noncaptured locals and temporaries into SSA values with phi nodes or block parameters, and lower back to the current frame-slot bytecode. Keep mutable captured bindings, globals, shared variables, and heap accesses in memory. Model exception edges, suspension, and transaction restart before optimizing across them. Start with sparse conditional constant propagation or local value numbering. Add guarded type specialization, limited inlining, or loop-invariant code motion only for cases justified by the P6 measurements and legal under both loose and checked execution.

Done when measured gains beyond P6 justify construction and lowering costs, including on loop joins, error paths, and code that mixes dynamic and known types.

P7 builds a pruned SSA graph for eligible frame slots and uses sparse
conditional constant propagation. A live-in receives values from its
executable predecessors, including loop backedges. Each phi's inputs
share the slot that held the original variable, so lowering uses the
existing frame-slot bytecode. The P6 emitter relocates branches after
constant branches and dead writes are removed.

Globals and captured bindings stay in memory. P6 handles functions with
local exception handlers, awaits, or transaction operations. SSA folds
only operations whose values the compiler can prove under both loose and
checked execution. Dynamic operations continue to use normal VM dispatch.
Use `mah build --no-ssa`, `optimize_ssa=False` in the compiler API, or
`benchmarks/run.py --no-ssa` to compare with P6 alone.

Paired debug builds on one CPU used 12 measured pairs. The HTTP example's
median compile time went from 284 to 302 ms, and the traits example from
17.4 to 18.8 ms. Both emitted one fewer instruction.

The `ssa-loop` benchmark uses named constants and a branch inside a
100,000-iteration loop. Its work frame went from seven to six slots.
In seven paired runs on one CPU, its median runtime went from 40 to
27 ms on Rust and 884 to 521 ms on Python. The adjacent while, range,
and positional-call benchmarks varied by about 1% or less.

### P8 Closure and thread snapshot costs

Measure frame retention, bytes copied, and submit-to-start latency. Use capture analysis to choose one of two initial slices. Compact closure environments can retain shared cells for bindings captured by reference. Thread job snapshot slicing can copy only proven reachable state, with a conservative fallback for dynamic dispatch, reflection, and hooks. This follows the existing [thread roadmap](_archive/NEXT_PHASES.md#optional-multithreading-for-detached-expressions).

Done when the selected slice improves a memory or job benchmark and preserves closure mutation, alias identity, isolation, sendability, and transaction behavior.

P8 implements selective snapshots for scalar jobs in the Rust VM. On
first submission, the VM caches a control-flow analysis that collects
nonlocal reads and writes. A job qualifies when its reachable instructions
operate on Numbers, Bools, `none`, and the default-argument sentinel, or
read the monotonic clock. The VM checks arguments and captured values at
each submission. It copies the referenced slots at their original depths
and indices. Jobs that can call other functions, dispatch methods, access
hooks or reflection, or enter local handlers use the full snapshot.

The paired Rust release run used identical bytecode, alternated binaries
on two CPUs, and measured seven pairs. Each batch did 80 arithmetic jobs
and 80 clock-only jobs. The clock read in the worker measured the time
from immediately before submission through snapshot creation, queueing,
and worker setup. The table shows medians.

| Unused global | Batch runtime | Sum of 80 submit-to-start samples | Peak RSS |
|---|---:|---:|---:|
| 1 byte | 18 → 3 ms | 6 → 1 ms | 26 → 26 MiB |
| 1 MiB | 83 → 2 ms | 38 → 1 ms | 170 → 28 MiB |

Across the large batch, the full snapshot cloned 160 MiB of padding
payload. The selective snapshot copied zero padding bytes. Use
`thread-jobs-small` and `thread-jobs-large` in the benchmark harness
to measure arithmetic-job throughput with the same heap sizes.

### P13 LLVM runtime completeness

See [the P13 milestone checklist](MILESTONE_P13_LLVM_RUNTIME_COMPLETENESS.md)
for the current progress sheet, inventory totals, development workflow,
and exit-gate status.

**Goal:** make the standalone LLVM backend execute every valid, currently
supported Mah program without delegating execution or tests to the Rust VM.
Keep the Python and Rust VMs as independent conformance references. LLVM
coverage means the LLVM runtime implements the observable semantics of the
complete supported bytecode and runtime contract, not just every opcode
number. An opcode is not complete when it only dispatches to `mah-vm`.

The deliverable is a standalone LLVM-backed executable and runtime that
has no dependency on `mah-vm`, no embedded Rust VM, and no fallback path
for unsupported programs, functions, instructions, values, or test files.
LLVM-generated code may call a documented native runtime ABI for memory
management, operating-system I/O, and other primitives. Those helpers must
implement the operation directly and may not re-enter either reference VM.
Unsupported valid input is a release blocker, not a reason to delegate.

Preserve compatibility with every supported MAHC version, debug positions,
error values and unwinding, evaluation and handler order, aliases and
identity, async scheduling, threads and atomic transactions, standard
library behavior, CLI arguments and exit status. Invalid bytecode must
continue to fail validation before execution. Maintain Python and Rust as
independent reference backends and keep their behavior unchanged.

| Step | Work | Exit check |
|---|---|---|
| P13.1 Runtime contract and coverage inventory | Derive a machine-checkable inventory from the decoder, VM opcode handlers, builtins, native declarations, standard library and CLI. For each item, record its LLVM implementation, direct runtime helper, parity fixture and status. Separate structural inventory from dynamic execution coverage. | The inventory accounts for every supported MAHC version, opcode, native, builtin operation, error path, scheduler operation, thread operation, and CLI entry point. Every row has an owner and a parity test. CI fails when the decoder or reference runtime adds an unclassified operation. |
| P13.2 Complete bytecode and value semantics | Implement every validated instruction and operand shape in the LLVM runtime, including closures and captures, dynamic and trait dispatch, decorators and reflection, mutable aggregate values, checked errors and `defer`, decimal semantics, debug locations, and old artifact compatibility. Add managed representations for all runtime values and preserve identity, aliasing and cycle behavior. | Differential tests run all supported examples and generated instruction/operand fixtures on Python, Rust and LLVM with identical stdout, stderr, exit status, and normalized errors. LLVM reports no unsupported instruction or value and never invokes a reference VM. |
| P13.3 Complete runtime services | Implement the supported standard-library native surface, filesystem, process, socket and HTTP behavior, timers and cooperative async, Promise scheduling, threads, channels, shared references and atomic transactions. System calls may use direct ABI helpers with parity coverage for failure paths and scheduling. | The complete existing standard-library and runtime test suites pass on LLVM as well as both reference VMs. Network-dependent tests use local deterministic fixtures. Every native declaration has a passing success and applicable failure-path test. |
| P13.4 Remove interpreter fallback | Delete the `MAH_VM_FALLBACK` execution path, `mah-vm` subprocess invocation, embedded Rust VM payload, fallback-only bundle startup and `test` delegation. Replace fallback profiling with coverage diagnostics that make unsupported behavior a test failure. AOT build and launch depend only on the documented LLVM toolchain and platform runtime libraries. | Build and run with `mah-vm` absent from PATH and with `MAH_VM_FALLBACK` set to a program that fails if executed. Run, build, self-contained launch, tests and error cases all succeed without invoking it. Inspect the executable and link dependencies to confirm it contains no VM fallback. |
| P13.5 Release conformance gate | Run the full compatibility corpus against all reference VMs, include old supported artifacts, randomized bytecode-valid programs and standard-library integration coverage, then publish the inventory with release artifacts. | Every inventory row is complete, the full differential and native suites pass, and CI asserts zero fallback attempts. Any coverage gap blocks the LLVM runtime release. |

P13.1 is complete. The [runtime inventory](../runtime-llvm/README.md#coverage-inventory)
has 1,374 rows covering the wire format, built-ins and dispatch, native and
standard-library declarations, services, scheduler and thread operations,
errors, and CLI and bundle modes. Each row identifies a reference fixture
or suite and records any existing LLVM evidence. At the P13.1 gate,
372 rows were partial and 1,002 were missing. P13.2 and P13.3 use those rows to
track direct implementation and parity. `make check-llvm-inventory` runs
the CI gate and `python3 runtime-llvm/inventory.py --json` emits the report.

P13.2 is in progress. LLVM lowers signed negation, integer arithmetic and
comparisons, logical not, jumps, and optional-parameter checks. Exact
Decimal arithmetic, general comparisons, eager Boolean operators, and
supported string binary operations use runtime helpers. ABI version 6
also handles field access, mutation, and struct and enum pattern checks
while the compiled function stays active. ABI version 7 allocates structs,
user enums, and implicit `Option` values directly from frame-local slots.
ABI version 8 adds vector and map construction from frame-local slots.
ABI version 9 executes built-in indexing and assignment from compiled
functions, with registered methods using the normal call path.
ABI version 10 keeps range and type pattern checks in compiled functions.
Unmatched patterns report a direct `MatchFailed` diagnostic.
ABI version 11 keeps conditional branches and logical negation in
compiled functions when the operand is a managed value.
ABI version 12 supports captured operands for moves, returns, and aggregate
construction. The compiled function follows the defining frame's lexical
links and keeps the environment rooted while allocating.
ABI version 13 adds captured operands for arithmetic, field access,
pattern checks, and built-in indexing.
ABI version 14 keeps callers compiled across supported nested function
calls. Caller slots and the lexical parent stay rooted during the callee.
ABI version 15 applies the same path to supported native methods,
registered methods, and callable fields.
ABI version 16 creates closures in compiled functions and synchronizes
captured caller slots around nested calls and function return.
ABI version 17 resolves `value.type_name` from compiled functions,
including captured values.
ABI version 18 adds `string.chars` through the same native call path.
That path also covers `string.code_point`.
ABI version 19 adds Type values and struct hook registration and lookup.
The top-level driver handles scalar binary operations, string methods, bounded loops,
Unicode string indexing, structs, enums, vectors, and maps. The versioned
native ABI carries exact Decimal arguments, constants, and results in
managed handles. A fractional argument enters compiled code even in a
nested call. A counted loop that overflows a compact integer can carry
on in compiled code with exact Decimal results. Arithmetic diagnostics
use the original bytecode source location. Division by zero, Decimal
traps, and invalid arithmetic operands terminate directly in programs
without handlers.
Smoke tests compare behavior with the reference VM while setting
`MAH_VM_FALLBACK` to an unavailable executable. This does not establish full
instruction, value, or error-path parity.

The JIT driver and local continuation share a function argument binder
for positional and named arguments, omitted defaults, positional and
keyword rest parameters, and spread calls. Compiled functions use the
same binder for nested positional, keyword, and prepared spread calls.
The no-fallback fixtures cover recursion, defaults, and live caller roots
in both build profiles. Argument errors still require direct parity.

Closures hold heap-managed lexical frames with static links. Captured
slots are shared across nested activation frames and remain live after
the defining function returns. Unsupported captured operand forms enter
the local continuation. JIT and AOT fixtures cover escaping closures,
shared mutation, recursive calls, and tracing of live captures while
unreachable frame cycles are reclaimed.

LLVM executes `defmethod` registrations and dispatches inherent,
trait-qualified, and function-item methods. Callable fields use the same
function binder. Debug and release fixtures include the compiler's
prelude registrations and exercise keyword and spread calls on both
LLVM runners. Custom `Printable` formatting and direct dispatch
diagnostics still need parity.

Vector and Map construction allocates managed containers in both compiled
functions and the local continuation. The collector traces their elements.
The LLVM runtime supports vector reads and
assignment by signed integer Number indexes (including whole-valued Decimals
and negative indexes, with `none` for out-of-range reads), plus Map reads and
assignment for String, Bool, and numeric keys. Collection elements preserve
full local continuation values, including Decimal values and managed
references. Numeric Map keys compare by numeric value; duplicate Map literal
keys retain their first position and final assigned value. Equality preserves
managed container identity and compares supported scalar values by value.
Vector `join` formats supported local scalar values with an optional separator.
The direct String method subset is `len`, `char_at`, `split`, `lines`, `starts_with`,
`ends_with`, `contains`, `repeat`, case conversion, and trimming.
Single and global string replacement, `parse_number`, `pad_start`, and
`pad_end` are also supported. `index_of` returns the implicit `Option` enum,
whose variants can also be constructed and matched directly.
Invalid map keys in literals and indexing, incorrect sequence index types,
and out-of-range Vector assignments report direct terminal diagnostics.
Compiled substring and Vector slice reads support open and inclusive
bounds, negative offsets, and clamping of exact integer bounds. Vector
slices allocate a new container and preserve the identities of its elements.
Direct collection methods include `len`, `push`, `push_start`, `pop`,
`pop_start`, `has`, `remove`, `keys`, `values`, and shallow `copy`.
Deep copy remains open. Struct and enum fields preserve exact Decimal values and
callable handles through reads, writes, and aliases. The default formatter
prints records, options, closures, vectors, and maps, including when a
string is concatenated with a supported value. Missing fields and invalid
field receivers report a direct runtime error with the original source
location when debug information is available. The runtime preserves stdout
produced before the failure. Checked errors, cyclic formatting, and custom
`Printable` methods remain open.
Enum and struct field operations, variant matching, type checks,
numeric and string range checks, String multiplication/repetition,
concatenation and comparison have
focused parity fixtures. Every instruction status remains partial unless all
of its operand and value shapes have complete native semantics.

A partial conversion may keep working behind an explicit experimental
command while P13 is underway. It must not be presented as complete, and
its fallback behavior cannot satisfy any P13 exit check. The completion
criterion is semantic coverage of the supported runtime contract. Counting
opcode kinds alone is insufficient because one opcode may have multiple
operand shapes or value-specific behavior.

Use [Mahtab and Night Shelf](MILESTONE_P13_LLVM_RUNTIME_COMPLETENESS.md#application-benchmark--mahtab-and-night-shelf)
as the application benchmark while P13 coverage grows. The first target
is offline rendering and OpenAPI generation directly on LLVM. The
benchmark baseline also feeds the bundle-size work in P14.

### P14 Tree shaking and lean AOT bundles

See the [web milestone checklist](MILESTONE_WEB.md#p14--reachability-and-selective-linking)
for the implementation steps, size gates, and browser-specific acceptance checks.

**Status:** planned. Prioritize steady-state performance, cold startup,
and shipped bundle size. Use the complete executable as the unit of
analysis. Mah has no dynamic `eval` or `exec`, so the compiler can
analyze a finite set of declarations. Package initialization, closures,
dynamic dispatch, reflection, decorators, and hooks can still make
code reachable.

| Step | Work | Exit check |
|---|---|---|
| P14.0 Singleton modules | Replace source concatenation with independently parsed modules, explicit dependency edges and live export bindings. Link one module instance per execution context before whole-program pruning. | A diamond import initializes once and both branches observe shared state. Verify cycles, failed initialization and instance isolation using the [module checklist](MILESTONE_WEB.md#p140--replace-source-concatenation-with-singleton-modules). |
| P14.1 Whole-program tree shaking | Build on the existing per-function optimizer. Trace declarations from the executable entry point and observable module initialization before final bytecode emission. Follow function values and captures, dynamically dispatched method candidates, reflection and decorator metadata, hooks, and handler edges. Keep candidates conservatively when the analysis cannot narrow them. Remove unreachable declarations and compact the affected code and metadata tables. | Fixtures prove an unused installed package, an unused export in a used package, and a dead transitive dependency leave no code or native references in the artifact. Other fixtures preserve observable initialization, dynamic calls, reflection, and errors. The Mahtab outputs match the unpruned build. |
| P14.2 Selective native linking | Derive the AOT feature set from native references retained after pruning. Link only the selected runtime components and their transitive Rust dependencies, using shared direct helpers for services such as regex, files, and sockets. Keep LLVM as a build-time dependency for the AOT target. | Inspect the linked image and shipped archive to verify that an executable with no TLS use omits TLS support. Verify a separate TLS-using build still works. Record bundle size and cold launch against the P13 benchmark baseline. |
| P14.3 Profile-guided follow-ups | After native Mahtab runs are available, evaluate an explicit LLVM optimization pipeline, hot-path helper crossings and value boxing, and using a bytecode digest to identify the AOT image instead of embedding a full duplicate. Keep the existing artifact validation guarantees. | Compare one change at a time on Mahtab and the scalar and collection benchmarks. Check semantic parity and record the speed, startup, and shipped-size tradeoffs. |

Build-time linking is the initial design for packaged native support.
A versioned extension ABI for separately distributed third-party native
packages remains a follow-up. Package tree shaking and selective linking
can be measured independently of the P13 completeness estimate.

### P15 Browser WebAssembly

The [browser target checklist](MILESTONE_WEB.md#p15--browser-targets) covers
the Wasm and JS outputs, browser libraries, cooperative threads, and Workers.
The [research notes](WEB_RESEARCH.md) explain the proposed approach.

**Status:** planned after native LLVM work. Add a browser AOT target that
reuses the Mah compiler, LLVM lowering, and portable runtime code. Ship a
WebAssembly module with a small JavaScript loader, and apply P14 tree
shaking and selective linking to the browser entry points.

The first application milestone is to render Night Shelf's home page in
a browser, compare its output with native LLVM, and record compressed
Wasm and JavaScript size, time to first render, and warm render time.
The HTTP listener stays on the native server. The browser interface and
implementation details remain proposals until their checklist steps are reviewed.

### P9 LLVM backend

Build a separate LLVM runtime in [`runtime-llvm/`](../runtime-llvm/README.md)
that consumes existing `.mahc` files through the shared decoder. P9.1
compiles eligible scalar functions in the standalone `mah-llvm` process.
Unsupported programs use the existing VM as an external fallback during
the transition. Keep the current bytecode version, frame-slot semantics,
handler ordering, and debug positions. Start with Linux x86-64 and LLVM
23.1 ORC LLJIT. Function entry is the first native entry point.
Profile-guided tiering, entering a loop already in progress, and
persistent caches are follow-up decisions.
[LLVM ORC documentation](https://llvm.org/docs/ORCv2.html)

#### P9.1 bytecode coverage snapshot

Coverage below counts distinct opcode kinds in the current decoder
(68 assigned opcodes), not bytecode instruction frequency or whole-program
coverage. P9.1 lowered six kinds in function bodies. A function is
eligible only when its reachable region also passes the slot, control-flow,
constant, handler, and size checks described below. Everything outside that
slice falls back to the existing VM.

| Coverage measure | P9.1 status |
|---|---|
| Opcode kinds recognized by the shared decoder | 68 |
| Opcode kinds lowered into native function IR | 6: `loadk`, `move`, `not`, `jmp`, `jmpf`, `ret` |
| Native function opcode-kind coverage | 6 / 68 (8.8%) |
| Additional opcode kinds dispatched by the standalone top-level driver | 5: `halt`, `closure`, `call`, `retval`, `native` |
| Opcode kinds with no P9.1 native/driver implementation | 57 |

The driver also dispatches five of the six function IR opcodes at top level. The
11-kind union above is an implementation inventory only; the five driver
opcodes are not general native lowering. In particular, `native` currently
means the small output path, and `call` enters an eligible compiled function.
The table does not claim that 11/68 opcode kinds execute natively in arbitrary
programs. A runtime-frequency coverage percentage needs representative opcode
profiles and will be measured with P9.4 benchmarks.

| Step | Work | Exit check |
|---|---|---|
| P9.1 Toolchain and bytecode entry point | Build the standalone runtime against LLVM 23.1. Use original bytecode PCs to build a CFG from a decoded function entry. JIT a forward-only scalar subset and buffer its observable output for safe whole-program fallback. | Both runtimes load the same existing debug and release files. LLVM verifies a tiny function emitted from current bytecode, and the standalone runtime executes it with the external fallback unavailable. Unsupported programs run through the external fallback during the transition. |
| P9.2 Guarded scalar functions (complete) | Lower scalar loops in the JIT and AOT bundles, with exact signed integer operations and a decimal continuation. | Debug and release fixtures match the reference VM. An overflow after completed iterations resumes at the original bytecode PC with external fallback unavailable. |
| P9.3 Runtime ABI and GC readiness (complete) | Version the native entry ABI. Pass managed strings through runtime-owned handles and publish tagged frame slots and the bytecode PC at allocation helpers and enabled loop polls. | A root visitor relocates a string at a native backedge, updates both aliases, and the resumed function returns the relocated handle. JIT and AOT smoke checks cover crossing the driver boundary and loading a string in native code. |
| P9.4 Benchmarks and coverage decision (complete) | Compare Rust, JIT, and AOT on identical release bytecode. Measure startup, native code generation, run time, bundle size, and executable memory. | Scalar kernels justify expanding coverage. Mixed and fallback runs show the cost of startup and delegation. |

#### Bytecode compatibility and native exits

Use the decoded program's original PCs for control flow and its
function and constant tables for execution. Check candidate
control flow, frame slots and operand types before generating LLVM IR.
Use LLVM verification as a separate check on the generated IR. Keep
closures, dynamic dispatch, exception handlers, suspension, thread
operations and transactions on the external interpreter path in the
first prototype. Test existing artifacts built before P9, including debug
and release files, older supported versions, invalid inputs, and
functions that fall back on the first or a later loop iteration once
the scalar continuation exists.

P9.1 ran a scalar function natively from both current debug and release
artifacts, and ran a separate bytecode 1.0 fixture. The executable also
passed the full VM differential suite with its external fallback. On the
tiny three-call fixture, fresh-process median wall time over 15 alternating
pairs was 1.8 ms for the existing VM and 11.2 ms for the LLVM executable,
including dynamic loading and JIT compilation.

#### P9.2 results

The JIT and AOT paths share one lowering for backward branches and seven
additional opcode kinds: `add`, `sub`, `mul`, `lt`, `le`, `gt`,
and `ge`. This brings native function coverage to **13 of 68 opcode
kinds (19.1%)**. These operations require numeric operands and native
arithmetic uses signed overflow checks.

A guard returns the original bytecode PC before the current instruction
writes its destination. The local continuation starts at that PC with the
frame left by native code and uses Mah's decimal operations. Unsupported
values or errors in the continuation delegate to the reference VM, which
reports the original diagnostics. The standalone driver buffers its output
until completion, so this fallback prints each line once.

A release fixture ran a million iterations of `total = total + 3 * i` and
produced the same checksum in all modes. On an i7-13620H, nine alternating
samples after warmup measured median wall times of 338.04 ms for the Rust
VM, 17.27 ms for the LLVM JIT, and 12.05 ms for the LLVM AOT executable
with its extraction cache populated. These times include process startup.
The fixture measures one scalar kernel. P9.4 compares it with other cases.

#### Garbage collector compatibility

P9.3 introduces a versioned JIT and AOT ABI for native slots, runtime
helpers, and loop polls. Native frame slots contain Numbers, Bools,
`none`, or handles scoped to a call. A handle indexes storage owned by
the runtime. A helper receives the bytecode PC and initialized slots
before allocating, and a registered visitor can rewrite handle slots in
place. A loop poll publishes its branch target as the resume PC. Polling
is enabled when a visitor is registered.

The milestone uses strings to exercise interpreted driver calls into
native code, native allocation, and returns across that boundary.
Managed truth tests exit to the local continuation, which resolves the
handle. A collector, nested native calls with managed values, and roots
for suspended tasks remain future work.

#### P9.4 benchmark and coverage decision

Run `python3 benchmarks/llvm.py` after `make vm llvm`. The harness
checks the exact release bytecode and compares stdout and stderr with
Rust. Table values are median wall times across nine alternating process
runs on an i7-13620H, except the cold column, which is one first launch
with an empty extraction cache. Warm AOT runs use an extracted cache.

| Workload | Rust | LLVM JIT | LLVM AOT | Cold AOT | Native execution |
|---|---:|---:|---:|---:|---|
| Startup and print | 2.28 ms | 11.16 ms | 10.03 ms | 34.18 ms | Driver only |
| Million-iteration scalar loop | 316.92 ms | 17.35 ms | 13.02 ms | 35.29 ms | One native call |
| Mixed strings and scalars | 2.10 ms | 20.55 ms | 11.20 ms | 37.49 ms | Four native calls with local exits for string truth tests |
| Structs example | 2.93 ms | 15.62 ms | 14.91 ms | 51.48 ms | External interpreter fallback |

| Metric | Observed |
|---|---:|
| LLVM end-to-end bundle build | 323–343 ms |
| AOT object emission, including compiler process startup | 13.65–16.72 ms |
| In-process JIT lowering and compilation | 5.33 ms scalar, 6.45 ms mixed |
| Extra anonymous executable pages while the JIT is live | 4 KiB scalar, 8 KiB mixed |
| AOT image on disk | 9.0–13.4 KiB |
| LLVM bundle on disk | about 2.00 MiB |

JIT executable pages are a sampled proxy, separate from compiler heap
use and file-backed code. Native coverage is 13 of 68 opcode kinds.
The scalar loop clears the proposed 20% gain by a wide margin. The
application example still runs in the reference VM and starts more slowly
through LLVM. This supports targeted expansion into an application path.
Expand local bytecode continuations for calls and method dispatch, then
profile a workload that reaches the new path before changing the default
backend.

#### P10.1 nested positional calls (complete)

The local continuation handles frame-local `closure`, `call`, and
`retval`. A compiled caller exits at the first such instruction, the
continuation calls an eligible compiled callee, and the caller resumes
with its prior frame updates and the callee's return value. The same
path works in JIT and AOT bundles. The native opcode count remains 13.

The slice supports positional calls to locally declared functions whose
reachable instructions use no captured bindings. Captures, keyword calls,
method dispatch, and unsupported argument values still use the external
fallback. Registering a root visitor disables nested local calls until
suspended frames can be registered as roots.

#### P10.2 direct launch for fallback-only bundles (complete)

The AOT build skips native object emission when the runtime's program
check rules out native execution or when no function can be lowered.
These LLVM targets embed and start the Rust VM directly. Native bundles
still include both launch paths. The LLVM shell launcher now checks the
platform in one subprocess and skips directory creation on warm launches.

On the same machine and nine-run harness, the Structs bundle went from
about 2.00 MiB to 1.73 MiB and its warm median went from 14.91 to 8.97 ms.
Plain Rust ran the same case in 2.82 ms in the new batch. Startup remains
a cost for small programs. The native scalar bundle ran in 10.13 ms in
that batch, and the harness checked output and error parity in all modes.

#### P10.3 guarded String methods in the local continuation (complete)

The local continuation handles positional String `len`, `starts_with`,
`ends_with`, and `contains`. It validates receiver and argument types
and uses the reference path when the program defines a method of the
same name. Trait-qualified and keyword dispatch remain with the reference
VM. Unicode length and type error diagnostics have explicit parity checks.

On the nine-run string workload, Rust took 10.72 ms, JIT took 21.37 ms,
and warm AOT took 18.54 ms. The function enters native code once and
continues locally at the first method call. Moving these method calls
behind guarded runtime helpers is the next optimization to measure.

#### P10.4 keep String method loops native (complete)

The JIT and AOT lowering now call guarded runtime helpers for the same
four String methods. Native code keeps running after a successful method
call. A private frame slot carries the method result through `retval`
and across a guard exit. Incorrect argument types and potentially
overridden methods still take the reference path when the local
continuation cannot handle them.

This adds native lowering for the guarded subset of `callmethod` and
`retval`, bringing the native count to **15 of 68 opcode kinds (22.1%)**.
In the updated nine-run String batch, Rust took 13.33 ms, JIT took
19.34 ms, and warm AOT took 5.77 ms. Cold AOT was 42.35 ms. The result
supports using AOT for this kernel when the extraction cache is warm.
The directory-cached AOT launcher, JIT compilation latency, and wider
application coverage remain separate performance questions.

#### P10.5 report application fallback sites (complete)

`mah-llvm run --profile` reports the first program-level blocker,
driver instruction, or local call that required fallback. It also
reports compiler timing for runs that complete locally. The benchmark
harness prints the fallback reason with the timing.

The Structs example reaches `make_point` from bytecode PC 18 before
delegating. The function constructs a `Point`. The next coverage
target is a managed struct representation with construction and
field reads. Mutable fields and aliasing also need the heap write and
root protocols before that example can execute entirely in LLVM.

#### P10.6 cache Unicode string lengths (complete)

Managed strings compute their code-point length on first use and reuse it
through both the native helper and local continuation. On 100,000 length
calls over the same 32,000-code-point string, median JIT wall time dropped
from 331.55 ms to 13.34 ms across nine alternating release runs. Both
binaries executed the same bytecode and produced the same checksum.

#### P11 nonmoving garbage collector (complete for the LLVM heap)

The standalone LLVM runtime now owns one tracing heap per program for
strings and structs. It uses stop-the-world mark-and-sweep. During an
allocation it traces tagged handles in the active frame, the return
register, and suspended caller frames, then reuses unmarked slots.
Tracing follows struct fields transitively, so cycles can be reclaimed.
Strings use weak deduplication: the literal pool does not keep a heap
object alive.

Struct construction, field reads, and field writes run in the standalone
driver or the local continuation. Handles preserve alias identity across
calls. The cycle stress fixture triggers repeated collection while the
outer frame is suspended, retains its live struct chain, and reclaims
unreachable cycles in both JIT and AOT. The collector does not move
objects or run concurrently with the mutator. Other heap types,
asynchronous task roots, and reference VM fallback use their existing
runtimes.

#### P12.1 compact bytecode pools (complete)

After optimizing instructions, the compiler removes unreferenced
constants and strings and remaps all remaining references. The pass
accounts for default arguments, reflection metadata, debug file names,
and test declarations. The MAHC format is unchanged.

Across 38 examples, release artifacts fell from 559,658 to 559,574
bytes and debug artifacts from 778,745 to 778,661 bytes. The corpus
effect is small because most pool entries are live. A dead branch that
contains a large literal can save the entire literal.

#### P12.2 remove jumps that become fallthrough (complete)

After dead code removal the compiler drops forward jumps whose target
is the next emitted instruction. PC relocation still updates branches,
function entries, exception ranges, and debug positions. On the same
38 examples this removed 2,064 more bytes from release builds and
5,189 more bytes from debug builds. Debug builds save more because a
removed jump can also remove a source position run.

The runtime owns allocation, object identity, and reference updates.
Keep Rust `Value`, `Rc`, and heap layouts private to the runtime. In
the first backend, keep heap references in registered frame slots
or an explicit root stack owned by each VM. Lower scalar values directly
to LLVM registers and reload managed values through their runtime handles
after a safepoint. Define safepoint sites for calls that can allocate or
re-enter the runtime and a loop poll when native execution needs bounded
time to reach a safepoint.

A future collector needs to trace globals, frames and closure captures,
suspended tasks and promises, and native helper roots. Route heap writes
through runtime helpers that can later apply a write barrier. Keep the
existing thread snapshot boundary so each VM owns its references. The
collector algorithm and object layout can be chosen separately. If
native code later holds managed pointers in registers across safepoints,
evaluate LLVM statepoints, stack maps, and relocation support.
[LLVM garbage collection](https://llvm.org/docs/GarbageCollection.html)
· [LLVM safepoints and relocation](https://llvm.org/docs/Statepoints.html)

## Verification for each change

Run `make test` and `make test-rust` for changes that touch compiler or VM behavior. Use `python3 runtime/tests/vm_diff.py` for VM equivalence and add `python3 runtime/tests/decimal_diff.py` for arithmetic changes. Record the before-and-after result for the target workload and recheck adjacent workloads. Runtime changes should keep accepting existing supported bytecode, and optimized code should preserve observable results, error behavior, and relevant source locations.
